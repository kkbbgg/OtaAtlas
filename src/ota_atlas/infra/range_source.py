"""Random-access byte sources: local files, HTTP Range, and sub-ranges.

Used by remote zip metadata reading (naming) and payload partition extraction.
"""

from __future__ import annotations

import random
import re
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx

from ..core.errors import DownloadError, LinkExpiredError, RangeNotSupportedError
from ..core.models import ResolvedLink

ReResolveCallback = Callable[[], ResolvedLink]


class RangeSource:
    @property
    def size(self) -> int:  # pragma: no cover - interface
        raise NotImplementedError

    def read(self, offset: int, length: int) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    def iter_range(self, offset: int, length: int, chunk_size: int = 256 * 1024) -> Iterator[bytes]:  # pragma: no cover
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - interface
        pass

    def __enter__(self) -> "RangeSource":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class BytesSource(RangeSource):
    """In-memory source (tests / small buffers)."""

    def __init__(self, data: bytes) -> None:
        self._data = bytes(data)

    @property
    def size(self) -> int:
        return len(self._data)

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > len(self._data):
            raise DownloadError("内存数据读取越界", details={"offset": offset, "length": length, "size": len(self._data)})
        return self._data[offset : offset + length]

    def iter_range(self, offset: int, length: int, chunk_size: int = 256 * 1024) -> Iterator[bytes]:
        pos = offset
        remaining = length
        while remaining > 0:
            chunk = self.read(pos, min(chunk_size, remaining))
            if not chunk:
                break
            pos += len(chunk)
            remaining -= len(chunk)
            yield chunk


class LocalFileSource(RangeSource):
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fh = open(self.path, "rb")
        self._size = self.path.stat().st_size
        self._lock = threading.Lock()

    @property
    def size(self) -> int:
        return self._size

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self._size:
            raise DownloadError("本地文件读取越界", details={"offset": offset, "length": length, "size": self._size})
        with self._lock:
            self._fh.seek(offset)
            return self._fh.read(length)

    def iter_range(self, offset: int, length: int, chunk_size: int = 256 * 1024) -> Iterator[bytes]:
        if offset < 0 or length < 0 or offset + length > self._size:
            raise DownloadError("本地文件读取越界", details={"offset": offset, "length": length, "size": self._size})
        pos = offset
        remaining = length
        while remaining > 0:
            chunk = self.read(pos, min(chunk_size, remaining))
            if not chunk:
                break
            pos += len(chunk)
            remaining -= len(chunk)
            yield chunk

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


class HttpRangeSource(RangeSource):
    """HTTP Range reader with retry and automatic link re-resolution."""

    def __init__(
        self,
        client: httpx.Client,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        re_resolve: ReResolveCallback | None = None,
        total_size: int | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._url = url
        self._headers = dict(headers or {})
        self._re_resolve = re_resolve
        self._total_size = total_size
        self._etag = etag
        self._last_modified = last_modified
        self._max_retries = max(1, max_retries)
        self._sleep = sleep
        self._refreshes = 0
        if self._total_size is None:
            self._probe()

    @property
    def size(self) -> int:
        assert self._total_size is not None
        return self._total_size

    @property
    def url(self) -> str:
        return self._url

    @property
    def last_modified(self) -> str | None:
        return self._last_modified

    @property
    def etag(self) -> str | None:
        return self._etag

    def _probe(self) -> tuple[int | None, str | None, str | None]:
        """Return (total_size, etag, last_modified) using HEAD then a 1-byte range."""
        try:
            resp = self._client.head(self._url, headers=self._headers, follow_redirects=True)
        except httpx.TransportError as exc:
            raise DownloadError(f"探测远程文件失败（{type(exc).__name__}）") from exc
        if resp.status_code in (401, 403, 410):
            self._refresh()
            return self._total_size, self._etag, self._last_modified
        if resp.status_code < 400 and (resp.headers.get("content-length") or "").isdigit():
            self._total_size = int(resp.headers["content-length"])
            self._etag = resp.headers.get("etag")
            self._last_modified = resp.headers.get("last-modified")
            return self._total_size, self._etag, self._last_modified

        try:
            with self._client.stream(
                "GET", self._url, headers={**self._headers, "Range": "bytes=0-0"}, follow_redirects=True
            ) as probe:
                if probe.status_code in (401, 403, 410):
                    self._refresh()
                    return self._total_size, self._etag, self._last_modified
                if probe.status_code == 200:
                    raise RangeNotSupportedError("服务器不支持 Range 请求，无法远程读取")
                if probe.status_code != 206:
                    raise DownloadError(f"探测远程文件失败（HTTP {probe.status_code}）")
                match = re.search(r"/(\d+)\s*$", probe.headers.get("content-range") or "")
                if not match:
                    raise DownloadError("服务器未返回 Content-Range 总长度")
                self._total_size = int(match.group(1))
                self._etag = probe.headers.get("etag")
                self._last_modified = probe.headers.get("last-modified")
                return self._total_size, self._etag, self._last_modified
        except httpx.TransportError as exc:
            raise DownloadError(f"探测远程文件失败（{type(exc).__name__}）") from exc

    def _refresh(self) -> None:
        if self._re_resolve is None:
            raise LinkExpiredError("远程直链不可用（HTTP 401/403/410），且没有可用的重新解析来源")
        if self._refreshes >= 2:
            raise LinkExpiredError("直链多次重新解析后仍被拒绝，已停止")
        refreshed = self._re_resolve()
        self._refreshes += 1
        old_url, old_headers = self._url, self._headers
        self._url = refreshed.url
        self._headers = {**old_headers, **(refreshed.required_headers or {})}
        try:
            self._probe()
        except Exception:
            self._url, self._headers = old_url, old_headers
            raise

    def _sleep_backoff(self, failures: int) -> None:
        self._sleep(min(20.0, 1.5 ** failures + random.uniform(0.0, 0.4)))

    def iter_range(self, offset: int, length: int, chunk_size: int = 256 * 1024) -> Iterator[bytes]:
        if offset < 0 or length < 0 or offset + length > self.size:
            raise DownloadError("远程 Range 读取越界", details={"offset": offset, "length": length, "size": self.size})
        if length == 0:
            return
        pos = offset
        end = offset + length - 1
        failures = 0
        while pos <= end:
            try:
                headers = {**self._headers, "Range": f"bytes={pos}-{end}"}
                with self._client.stream("GET", self._url, headers=headers, follow_redirects=True) as resp:
                    status = resp.status_code
                    if status in (401, 403, 410):
                        self._refresh()
                        continue
                    if status in (429, 500, 502, 503, 504):
                        failures += 1
                        if failures > self._max_retries:
                            raise DownloadError(f"远程读取连续返回 HTTP {status}")
                        self._sleep_backoff(failures)
                        continue
                    if status == 200:
                        if pos == 0 and length >= self.size:
                            pass
                        else:
                            raise RangeNotSupportedError("服务器未按 Range 返回内容")
                    elif status != 206:
                        raise DownloadError(f"远程读取返回 HTTP {status}")
                    else:
                        match = re.match(r"bytes (\d+)-(\d+)/(\d+|\*)", resp.headers.get("content-range") or "")
                        if match and int(match.group(1)) != pos:
                            raise DownloadError("服务器返回的 Content-Range 起始偏移不匹配")
                    for chunk in resp.iter_bytes(chunk_size):
                        if not chunk:
                            continue
                        remaining = end - pos + 1
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        if chunk:
                            yield chunk
                            pos += len(chunk)
                        if pos > end:
                            break
                if pos <= end:
                    failures += 1
                    if failures > self._max_retries:
                        raise DownloadError("Range 响应提前结束，重试后仍未读完")
                    self._sleep_backoff(failures)
                else:
                    failures = 0
            except httpx.TransportError as exc:
                failures += 1
                if failures > self._max_retries:
                    raise DownloadError(f"远程 Range 读取失败（{type(exc).__name__}）") from exc
                self._sleep_backoff(failures)

    def read(self, offset: int, length: int) -> bytes:
        return b"".join(self.iter_range(offset, length))


class SubRangeSource(RangeSource):
    """A window [offset, offset+size) inside another source."""

    def __init__(self, parent: RangeSource, offset: int, size: int, *, close_parent: bool = True) -> None:
        if offset < 0 or size < 0 or offset + size > parent.size:
            raise DownloadError("子区间超出源文件范围", details={"offset": offset, "size": size, "parent": parent.size})
        self._parent = parent
        self._offset = offset
        self._size = size
        self._close_parent = close_parent

    @property
    def size(self) -> int:
        return self._size

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self._size:
            raise DownloadError("子区间读取越界", details={"offset": offset, "length": length, "size": self._size})
        return self._parent.read(self._offset + offset, length)

    def iter_range(self, offset: int, length: int, chunk_size: int = 256 * 1024) -> Iterator[bytes]:
        if offset < 0 or length < 0 or offset + length > self._size:
            raise DownloadError("子区间读取越界", details={"offset": offset, "length": length, "size": self._size})
        if length == 0:
            return
        yield from self._parent.iter_range(self._offset + offset, length, chunk_size)

    def close(self) -> None:
        if self._close_parent:
            self._parent.close()
