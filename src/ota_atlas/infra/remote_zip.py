"""Read zip metadata / entries remotely through a RangeSource (ZIP + ZIP64)."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

from ..core.errors import DownloadError
from .range_source import RangeSource, SubRangeSource


@dataclass
class ZipEntryInfo:
    name: str
    method: int
    compressed_size: int
    uncompressed_size: int
    local_header_offset: int
    data_offset: int | None = None


class RemoteZipReader:
    """Minimal random-access zip reader; supports stored and deflated entries."""

    def __init__(self, source: RangeSource, *, close_source: bool = True) -> None:
        self.source = source
        self._close_source = close_source
        self.entries: dict[str, ZipEntryInfo] = {}
        self._parsed = False

    def open(self) -> "RemoteZipReader":
        if not self._parsed:
            self._parse_directory()
            self._parsed = True
        return self

    def close(self) -> None:
        if self._close_source:
            self.source.close()

    def __enter__(self) -> "RemoteZipReader":
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ parsing
    def _parse_directory(self) -> None:
        total = self.source.size
        if total < 22:
            raise DownloadError("zip 文件过小")
        tail_size = min(total, 131072 + 22)
        tail = self.source.read(total - tail_size, tail_size)
        eocd = tail.rfind(b"PK\x05\x06")
        if eocd < 0:
            raise DownloadError("不是有效的 zip 文件（未找到 EOCD）")
        entries_count, cd_size, cd_offset = struct.unpack_from("<HII", tail, eocd + 10)
        if cd_offset == 0xFFFFFFFF or cd_size == 0xFFFFFFFF or entries_count == 0xFFFF:
            locator = tail.rfind(b"PK\x06\x07", 0, eocd)
            if locator < 0:
                raise DownloadError("ZIP64 定位器缺失")
            z64_offset = struct.unpack_from("<Q", tail, locator + 8)[0]
            z64 = self.source.read(z64_offset, 56)
            if z64[:4] != b"PK\x06\x06":
                raise DownloadError("ZIP64 EOCD 损坏")
            entries_count, cd_size, cd_offset = struct.unpack_from("<QQQ", z64, 32)

        directory = self.source.read(cd_offset, cd_size)
        pos = 0
        for _ in range(entries_count):
            if directory[pos : pos + 4] != b"PK\x01\x02":
                raise DownloadError("zip 中央目录损坏")
            method = struct.unpack_from("<H", directory, pos + 10)[0]
            compressed_size, uncompressed_size = struct.unpack_from("<II", directory, pos + 20)
            name_len, extra_len, comment_len = struct.unpack_from("<HHH", directory, pos + 28)
            local_offset = struct.unpack_from("<I", directory, pos + 42)[0]
            name = directory[pos + 46 : pos + 46 + name_len].decode("utf-8", "replace")
            extra = directory[pos + 46 + name_len : pos + 46 + name_len + extra_len]
            compressed_size, uncompressed_size, local_offset = self._apply_zip64_extra(
                extra, uncompressed_size, compressed_size, local_offset
            )
            self.entries[name] = ZipEntryInfo(
                name=name,
                method=method,
                compressed_size=compressed_size,
                uncompressed_size=uncompressed_size,
                local_header_offset=local_offset,
            )
            pos += 46 + name_len + extra_len + comment_len

    @staticmethod
    def _apply_zip64_extra(extra: bytes, usize: int, csize: int, offset: int) -> tuple[int, int, int]:
        pos = 0
        while pos + 4 <= len(extra):
            header_id, size = struct.unpack_from("<HH", extra, pos)
            body = extra[pos + 4 : pos + 4 + size]
            if header_id == 0x0001:
                cursor = 0
                if usize == 0xFFFFFFFF and cursor + 8 <= len(body):
                    usize = struct.unpack_from("<Q", body, cursor)[0]
                    cursor += 8
                if csize == 0xFFFFFFFF and cursor + 8 <= len(body):
                    csize = struct.unpack_from("<Q", body, cursor)[0]
                    cursor += 8
                if offset == 0xFFFFFFFF and cursor + 8 <= len(body):
                    offset = struct.unpack_from("<Q", body, cursor)[0]
                    cursor += 8
            pos += 4 + size
        return usize, csize, offset

    # ------------------------------------------------------------------ access
    def entry(self, name: str) -> ZipEntryInfo | None:
        self.open()
        return self.entries.get(name)

    def data_offset(self, name: str) -> int:
        info = self.entry(name)
        if info is None:
            raise DownloadError(f"zip 中不存在条目：{name}")
        if info.data_offset is None:
            header = self.source.read(info.local_header_offset, 30)
            if header[:4] != b"PK\x03\x04":
                raise DownloadError(f"zip 本地文件头损坏：{name}")
            name_len, extra_len = struct.unpack_from("<HH", header, 26)
            info.data_offset = info.local_header_offset + 30 + name_len + extra_len
        return info.data_offset

    def read(self, name: str, *, max_compressed: int = 16 * 1024 * 1024) -> bytes:
        info = self.entry(name)
        if info is None:
            raise DownloadError(f"zip 中不存在条目：{name}")
        if info.compressed_size > max_compressed:
            raise DownloadError(f"zip 条目过大，拒绝整段读入内存：{name}", details={"size": info.compressed_size})
        start = self.data_offset(name)
        raw = self.source.read(start, info.compressed_size)
        if info.method == 0:
            return raw
        if info.method == 8:
            return zlib.decompress(raw, -15)
        raise DownloadError(f"不支持的 zip 压缩方式：{info.method}", details={"entry": name})

    def read_text(self, name: str) -> str:
        return self.read(name).decode("utf-8", "replace")

    def open_entry_source(self, name: str) -> SubRangeSource:
        """Return a random-access source for a stored (uncompressed) entry."""
        info = self.entry(name)
        if info is None:
            raise DownloadError(f"zip 中不存在条目：{name}")
        if info.method != 0:
            raise DownloadError(
                f"zip 条目未以明文存储（method={info.method}），无法随机读取：{name}",
                hint="请先下载完整 zip 后在本地解析。",
            )
        return SubRangeSource(self.source, self.data_offset(name), info.compressed_size, close_parent=False)


def parse_key_value_lines(text: str) -> dict[str, str]:
    """Parse Android OTA metadata (``key=value`` per line)."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()
    return result
