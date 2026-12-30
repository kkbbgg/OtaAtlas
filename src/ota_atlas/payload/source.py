"""Open a CrAU payload from a local zip or a remote official zip (Range based)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ..core.errors import DownloadError, UnsupportedCapabilityError
from ..infra.range_source import HttpRangeSource, LocalFileSource, RangeSource, SubRangeSource
from ..infra.remote_zip import RemoteZipReader, ZipEntryInfo, parse_key_value_lines
from .extractor import PayloadExtractor


@dataclass
class OpenedPayload:
    extractor: PayloadExtractor
    source_mode: str  # remote | local
    close: Callable[[], None]
    meta: dict = field(default_factory=dict)


def _payload_window(reader: RemoteZipReader, entry: ZipEntryInfo) -> tuple[int, int, dict]:
    """Find the byte window of payload.bin inside the zip (metadata first, then zip directory)."""
    meta: dict = {"zip_size": reader.source.size}
    if entry.method != 0:
        raise UnsupportedCapabilityError(
            "payload.bin 在 zip 中不是明文存储（被压缩），无法远程随机读取",
            hint="请先用 `ota download` 下载完整 zip，再用本地文件执行 parts/extract。",
        )
    offset: int | None = None
    size = entry.compressed_size
    metadata_entry = reader.entry("META-INF/com/android/metadata")
    if metadata_entry is not None and metadata_entry.compressed_size <= 1024 * 1024:
        try:
            metadata = parse_key_value_lines(reader.read_text("META-INF/com/android/metadata"))
        except Exception:
            metadata = {}
        for token in (metadata.get("ota-property-files") or "").split(","):
            fields = token.strip().split(":")
            if len(fields) == 3 and fields[0] == "payload.bin" and fields[1].isdigit() and fields[2].isdigit():
                offset, size = int(fields[1]), int(fields[2])
                meta["payload_source"] = "ota-property-files"
                break
    if offset is None:
        offset = reader.data_offset("payload.bin")
        meta["payload_source"] = "zip-directory"
    if offset + size > reader.source.size:
        raise DownloadError("payload.bin 的偏移/大小超出 zip 文件范围")
    meta["payload_offset"] = offset
    meta["payload_size"] = size
    return offset, size, meta


def _open_from_reader(reader: RemoteZipReader, source_mode: str, progress=None) -> OpenedPayload:
    try:
        reader.open()
        entry = reader.entry("payload.bin")
        if entry is None:
            raise UnsupportedCapabilityError(
                "包内未找到 payload.bin（旧式块 OTA / .ozip 包暂不支持分区抽取）",
                hint="当前仅支持现代 A/B 全量包（zip 内含 payload.bin）；.ozip 需专有解密，不在支持范围。",
            )
        offset, size, meta = _payload_window(reader, entry)
        payload_source: RangeSource = SubRangeSource(reader.source, offset, size, close_parent=False)
        extractor = PayloadExtractor.open(payload_source, source_mode=source_mode, progress=progress)
        return OpenedPayload(extractor=extractor, source_mode=source_mode, close=reader.close, meta=meta)
    except Exception:
        reader.close()
        raise


def open_payload_from_local(path: str | Path, progress=None) -> OpenedPayload:
    zip_path = Path(path)
    if not zip_path.exists():
        raise DownloadError(f"本地文件不存在：{zip_path}")
    reader = RemoteZipReader(LocalFileSource(zip_path))
    return _open_from_reader(reader, "local", progress)


def open_payload_from_remote(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    re_resolve=None,
    progress=None,
) -> OpenedPayload:
    range_source = HttpRangeSource(client, url, headers=headers, re_resolve=re_resolve)
    reader = RemoteZipReader(range_source)
    opened = _open_from_reader(reader, "remote", progress)
    opened.meta["zip_etag"] = range_source._etag  # noqa: SLF001 - diagnostic only
    return opened
