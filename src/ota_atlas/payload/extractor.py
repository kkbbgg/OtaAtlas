"""Streaming extraction of individual partitions from a CrAU payload (full OTA)."""

from __future__ import annotations

import bz2
import hashlib
import lzma
import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from ..core.errors import (
    ChecksumMismatchError,
    DownloadError,
    InsufficientSpaceError,
    NotFoundError,
    UnsupportedCapabilityError,
)
from ..core.models import ExtractResult, PartitionInfo
from ..download.verify import hash_file
from ..infra.range_source import RangeSource
from .manifest import (
    SUPPORTED_OPS,
    InstallOperation,
    PartitionUpdate,
    PayloadManifest,
    read_payload_manifest,
)

ProgressCallback = Callable[[int, int, float], None]
_IO = 1024 * 1024
_SPACE_MARGIN = 64 * 1024 * 1024


def _op_segments(op: InstallOperation, block_size: int, partition_size: int) -> list[tuple[int, int]]:
    """Map an operation's dst_extents to (offset, length) byte segments."""
    if op.legacy_dst_offset is not None:
        offset = op.legacy_dst_offset
        length = op.dst_length
        if offset >= partition_size:
            return []
        return [(offset, min(length, partition_size - offset))]
    segments: list[tuple[int, int]] = []
    for extent in op.dst_extents:
        offset = extent.start_block * block_size
        if offset >= partition_size:
            continue
        length = min(extent.num_blocks * block_size, partition_size - offset)
        if length > 0:
            segments.append((offset, length))
    return segments


class _SegmentWriter:
    """Write a sequential byte stream into non-contiguous destination extents."""

    def __init__(self, fh, segments: list[tuple[int, int]]) -> None:
        self._fh = fh
        self._segments = segments
        self._index = 0
        self._pos = 0
        self.written = 0
        self.capacity = sum(length for _, length in segments)

    def write(self, data: bytes) -> int:
        view = memoryview(data)
        total = len(view)
        offset = 0
        while offset < total:
            while self._index < len(self._segments) and self._pos >= self._segments[self._index][1]:
                self._index += 1
                self._pos = 0
            if self._index >= len(self._segments):
                raise DownloadError("写入超出操作声明的目标范围（dst_extents 容量不足）")
            seg_offset, seg_length = self._segments[self._index]
            take = min(total - offset, seg_length - self._pos)
            self._fh.seek(seg_offset + self._pos)
            self._fh.write(view[offset : offset + take])
            offset += take
            self._pos += take
            self.written += take
        return total


def _iter_op_data(
    source: RangeSource,
    start: int,
    length: int,
    op_type: int,
    expected_sha256: bytes | None,
) -> Iterator[bytes]:
    """Stream one operation's blob, decompress it and verify the blob hash."""
    hasher = hashlib.sha256() if expected_sha256 else None
    decompressor = None
    if op_type == 1:
        decompressor = bz2.BZ2Decompressor()
    elif op_type == 8:
        decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
    for chunk in source.iter_range(start, length, _IO):
        if hasher is not None:
            hasher.update(chunk)
        if decompressor is None:
            yield chunk
        elif not decompressor.eof:
            output = decompressor.decompress(chunk)
            if output:
                yield output
    if decompressor is not None and not decompressor.eof:
        raise DownloadError("payload 操作数据解压未正常结束（数据可能被截断）")
    if hasher is not None and hasher.digest() != expected_sha256:
        raise ChecksumMismatchError(
            "payload 操作数据哈希不匹配",
            details={"expected": expected_sha256.hex(), "actual": hasher.hexdigest()},
        )


class PayloadExtractor:
    def __init__(
        self,
        source: RangeSource,
        manifest: PayloadManifest,
        *,
        source_mode: str = "local",
        progress: ProgressCallback | None = None,
    ) -> None:
        self.source = source
        self.manifest = manifest
        self.source_mode = source_mode
        self.progress = progress
        self._last_emit = 0.0

    @classmethod
    def open(
        cls,
        source: RangeSource,
        *,
        source_mode: str = "local",
        progress: ProgressCallback | None = None,
    ) -> "PayloadExtractor":
        return cls(source, read_payload_manifest(source), source_mode=source_mode, progress=progress)

    # ----------------------------------------------------------------- listing
    def partitions(self) -> list[PartitionInfo]:
        result: list[PartitionInfo] = []
        for part in self.manifest.partitions:
            result.append(
                PartitionInfo(
                    name=part.name,
                    size=self._partition_size(part),
                    sha256=part.sha256.hex() if part.sha256 else None,
                    ops_count=len(part.operations),
                    op_types=part.op_types,
                    extractable=part.extractable,
                    reason=("unsupported_ops: " + ",".join(part.unsupported_ops)) if not part.extractable else None,
                )
            )
        return result

    def _partition_size(self, part: PartitionUpdate) -> int:
        if part.size > 0:
            return part.size
        end = 0
        for op in part.operations:
            for offset, length in _op_segments(op, self.manifest.block_size, 1 << 62):
                end = max(end, offset + length)
        return end

    # ----------------------------------------------------------------- extract
    def extract(self, name: str, dest_dir: str | Path, *, force: bool = False) -> ExtractResult:
        part = self.manifest.partition(name)
        if part is None:
            available = ", ".join(p.name for p in self.manifest.partitions[:20])
            raise NotFoundError(f"payload 中不存在分区 {name!r}", hint=f"可用分区（部分）：{available} ...；使用 `ota parts` 查看全部。")
        if not part.extractable:
            raise UnsupportedCapabilityError(
                f"分区 {part.name} 包含非全量操作：{', '.join(part.unsupported_ops)}",
                hint="仅支持全量包（REPLACE / REPLACE_BZ / REPLACE_XZ / ZERO）；增量 OTA 不在支持范围。",
            )

        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{part.name}.img"
        total = self._partition_size(part)
        if total <= 0:
            raise DownloadError(f"分区 {part.name} 的大小无效")

        if dest.exists():
            existing = hash_file(dest, algos=("sha256",))["sha256"]
            if part.sha256 is not None and existing == part.sha256.hex():
                return ExtractResult(
                    partition=part.name,
                    path=str(dest),
                    size_bytes=dest.stat().st_size,
                    sha256=existing,
                    verified=True,
                    skipped=True,
                    source_mode=self.source_mode,
                    elapsed_seconds=0.0,
                )
            if not force:
                raise DownloadError(
                    f"目标文件已存在且哈希不一致：{dest}",
                    hint="确认要覆盖时加 --force，或使用 -o 指定其他输出目录。",
                )

        self._check_space(dest_dir, total)
        tmp = dest_dir / f"{part.name}.img.part"
        started = time.monotonic()
        self._last_emit = 0.0
        written_total = 0
        try:
            with open(tmp, "wb") as fh:
                fh.truncate(total)  # zero-filled; partial last blocks stay zero
                for op in part.operations:
                    segments = _op_segments(op, self.manifest.block_size, total)
                    if not segments and op.op_type != 6:
                        continue
                    if op.op_type == 6:  # ZERO
                        writer = _SegmentWriter(fh, segments)
                        remaining = min(op.dst_length or writer.capacity, writer.capacity)
                        while remaining > 0:
                            step = min(_IO, remaining)
                            writer.write(b"\x00" * step)
                            remaining -= step
                            written_total += step
                            self._emit(written_total, total, started)
                        continue

                    if op.op_type not in SUPPORTED_OPS:
                        raise UnsupportedCapabilityError(f"不支持的 payload 操作：{op.type_name}")
                    if op.data_length == 0:
                        continue
                    writer = _SegmentWriter(fh, segments)
                    expected_length = op.dst_length or writer.capacity
                    start = self.manifest.data_offset + op.data_offset
                    if start + op.data_length > self.source.size:
                        raise DownloadError(
                            f"分区 {part.name} 的操作数据超出 payload 范围",
                            details={"offset": start, "length": op.data_length, "payload_size": self.source.size},
                        )
                    for chunk in _iter_op_data(self.source, start, op.data_length, op.op_type, op.data_sha256):
                        writer.write(chunk)
                        written_total += len(chunk)
                        self._emit(written_total, total, started)
                        if writer.written > expected_length:
                            raise DownloadError(f"分区 {part.name} 的解压数据超出操作声明长度")
                    if writer.written != expected_length:
                        raise DownloadError(
                            f"分区 {part.name} 的操作输出长度不符：期望 {expected_length}，实际 {writer.written}"
                        )
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        actual = hash_file(tmp, algos=("sha256",))["sha256"]
        expected_hex = part.sha256.hex() if part.sha256 else None
        if expected_hex and actual != expected_hex:
            bad = dest_dir / f"{part.name}.img.bad"
            try:
                os.replace(tmp, bad)
            except OSError:
                pass
            raise ChecksumMismatchError(
                f"分区 {part.name} 哈希校验失败",
                details={"expected": expected_hex, "actual": actual, "quarantined": str(bad)},
            )
        os.replace(tmp, dest)
        elapsed = round(time.monotonic() - started, 2)
        if self.progress is not None:
            try:
                self.progress(total, total, total / max(elapsed, 1e-6))
            except Exception:  # pragma: no cover
                pass
        return ExtractResult(
            partition=part.name,
            path=str(dest),
            size_bytes=total,
            sha256=actual,
            verified=True if expected_hex else None,
            skipped=False,
            source_mode=self.source_mode,
            elapsed_seconds=elapsed,
        )

    # ----------------------------------------------------------------- helpers
    def _emit(self, done: int, total: int, started: float) -> None:
        if self.progress is None:
            return
        now = time.monotonic()
        if now - self._last_emit < 0.2 and done < total:
            return
        self._last_emit = now
        try:
            self.progress(done, total, done / max(now - started, 1e-6))
        except Exception:  # pragma: no cover
            pass

    @staticmethod
    def _check_space(directory: Path, total: int) -> None:
        try:
            free = shutil.disk_usage(directory).free
        except OSError:
            return
        need = total + _SPACE_MARGIN
        if free < need:
            raise InsufficientSpaceError(
                f"磁盘空间不足：需要约 {need / 1024**3:.2f} GiB，可用 {free / 1024**3:.2f} GiB",
                hint="更换 --output-dir 或清理 D 盘空间后重试。",
                details={"directory": str(directory), "free_bytes": free, "need_bytes": need},
            )
