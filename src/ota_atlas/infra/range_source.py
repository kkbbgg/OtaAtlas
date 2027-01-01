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


_REFRESH_COOLDOWN_SECONDS = 5.0
_MAX_REFRESH_STALLS = 5
_MAX_PROBE_REJECT_HOPS = 3


class HttpRangeSource(RangeSource):
    """HTTP Range reader with retry and automatic link re-resolution.

    Mirrors the downloader's resilience policy:
    - Probe retries transient transport errors and falls back to a 1-byte Range GET
      when HEAD is rejected or times out.
    - Re-resolution is single-flight with cooldown and a stall-based budget instead
      of a lifetime cap on refreshes: as long as bytes keep flowing between link
      refreshes, long transfers can outlive many URL expirations.
    - Read failures count consecutive zero-progress attempts only; an attempt that
      transferred bytes resets the failure counter.
    """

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
        self._state_lock = threading.Lock()
        self._refresh_mutex = threading.Lock()
        self._refreshes = 0
        self._stalls = 0
        self._generation = 0
        self._bytes_total = 0
        self._last_progress_snapshot: int | None = None
        self._last_refresh_at = 0.0
        self._base_headers = dict(headers or {})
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

    def _snapshot_request(self) -> tuple[str, dict[str, str], int]:
        with self._state_lock:
            return self._url, dict(self._headers), self._generation

    def _note_bytes(self, count: int) -> None:
        with self._state_lock:
            self._bytes_total += count

    def _perform_refresh(self, *, generation_seen: int | None = None) -> None:
        """Re-resolve and update URL/headers without recursing into ``_probe``."""
        if self._re_resolve is None:
            raise LinkExpiredError("远程直链不可用（HTTP 401/403/410），且没有可用的重新解析来源")
        with self._refresh_mutex:
            with self._state_lock:
                if generation_seen is not None and self._generation != generation_seen:
                    return  # another caller already refreshed the link
                if self._last_progress_snapshot is not None and self._bytes_total == self._last_progress_snapshot:
                    stalls = self._stalls + 1
                else:
                    stalls = 0
                if stalls >= _MAX_REFRESH_STALLS:
                    raise LinkExpiredError(
                        f"直链连续 {stalls} 次重新解析后仍未拉到任何数据，已停止远程读取",
                        hint="链接可能持续失效或目标服务异常，请稍后重试或改用 ota download 下载完整包。",
                    )
                now = time.monotonic()
                cooldown_wait = (
                    max(0.0, _REFRESH_COOLDOWN_SECONDS - (now - self._last_refresh_at))
                    if self._last_refresh_at > 0
                    else 0.0
                )
            if cooldown_wait > 0:
                self._sleep(cooldown_wait)
            refreshed = self._re_resolve()
            if not refreshed or not getattr(refreshed, "url", None):
                raise LinkExpiredError("重新解析未返回有效远程链接")
            with self._state_lock:
                self._url = refreshed.url
                self._headers = {**self._base_headers, **(refreshed.required_headers or {})}
                self._refreshes += 1
                self._stalls = stalls
                self._generation += 1
                self._last_refresh_at = time.monotonic()
                self._last_progress_snapshot = self._bytes_total

    def _refresh(self) -> None:
        """Refresh URL and immediately re-probe metadata (kept for callers/tests)."""
        old_url, old_headers, gen = self._snapshot_request()
        self._perform_refresh(generation_seen=gen)
        try:
            self._probe()
        except Exception:
            with self._state_lock:
                self._url, self._headers = old_url, old_headers
            raise

    def _probe(self) -> tuple[int | None, str | None, str | None]:
        """Return (total_size, etag, last_modified) with retries and HEAD->Range fallback."""
        probe_tries = max(3, self._max_retries)
        last_err: Exception | None = None
        for hop in range(_MAX_PROBE_REJECT_HOPS + 1):
            url, base_headers, gen = self._snapshot_request()
            resp: httpx.Response | None = None
            head_transport_err: httpx.TransportError | None = None
            for attempt in range(probe_tries):
                try:
                    resp = self._client.head(url, headers=base_headers, follow_redirects=True)
                    break
                except httpx.TransportError as exc:
                    head_transport_err = exc
                    last_err = exc
                    if attempt < probe_tries - 1:
                        self._sleep(0.5 * (attempt + 1))

            if resp is not None:
                if resp.status_code in (401, 403, 410):
                    if hop >= _MAX_PROBE_REJECT_HOPS:
                        raise LinkExpiredError(f"远程直链多次重新解析后仍被拒绝（HTTP {resp.status_code}）")
                    self._perform_refresh(generation_seen=gen)
                    continue
                if resp.status_code < 400 and (resp.headers.get("content-length") or "").isdigit():
                    self._total_size = int(resp.headers["content-length"])
                    self._etag = resp.headers.get("etag")
                    self._last_modified = resp.headers.get("last-modified")
                    return self._total_size, self._etag, self._last_modified

            # HEAD failed (network timeouts or missing/rejected HEAD) -> 1-byte Range GET fallback.
            get_resp_status: int | None = None
            got_total: int | None = None
            got_etag: str | None = None
            got_last_modified: str | None = None
            denied_status: int | None = None
            for attempt in range(probe_tries):
                get_resp_status = None
                try:
                    with self._client.stream(
                        "GET",
                        url,
                        headers={**base_headers, "Range": "bytes=0-0", "Accept-Encoding": "identity"},
                        follow_redirects=True,
                    ) as probe:
                        get_resp_status = probe.status_code
                        if probe.status_code in (401, 403, 410):
                            denied_status = probe.status_code
                            break
                        if probe.status_code == 200:
                            raise RangeNotSupportedError("服务器不支持 Range 请求，无法远程读取")
                        if probe.status_code != 206:
                            if probe.status_code in (429, 500, 502, 503, 504) and attempt < probe_tries - 1:
                                self._sleep(0.5 * (attempt + 1))
                                continue
                            break
                        match = re.search(r"/(\d+)\s*$", probe.headers.get("content-range") or "")
                        if not match:
                            raise DownloadError("服务器未返回 Content-Range 总长度")
                        got_total = int(match.group(1))
                        got_etag = probe.headers.get("etag")
                        got_last_modified = probe.headers.get("last-modified")
                        break
                except httpx.TransportError as exc:
                    last_err = exc
                    if attempt < probe_tries - 1:
                        self._sleep(0.5 * (attempt + 1))
                        continue
                    break

            if denied_status is not None:
                if hop >= _MAX_PROBE_REJECT_HOPS:
                    raise LinkExpiredError(f"远程直链多次重新解析后仍被拒绝（HTTP {denied_status}）")
                self._perform_refresh(generation_seen=gen)
                continue
            if got_total is not None:
                self._total_size = got_total
                self._etag = got_etag
                self._last_modified = got_last_modified
                return self._total_size, self._etag, self._last_modified
            if get_resp_status is not None and get_resp_status not in (429, 500, 502, 503, 504) and head_transport_err is None:
                raise DownloadError(f"探测远程文件失败（HTTP {get_resp_status}）")
            break

        exc_type = type(last_err).__name__ if last_err is not None else "TransportError"
        raise DownloadError(f"探测远程文件失败（{exc_type}）") from last_err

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
            pos_at_start = pos
            url, base_headers, gen = self._snapshot_request()
            headers = {**base_headers, "Range": f"bytes={pos}-{end}", "Accept-Encoding": "identity"}
            retry_status: int | None = None
            refreshed = False
            try:
                with self._client.stream("GET", url, headers=headers, follow_redirects=True) as resp:
                    status = resp.status_code
                    if status in (401, 403, 410):
                        self._perform_refresh(generation_seen=gen)
                        refreshed = True
                    elif status in (429, 500, 502, 503, 504):
                        retry_status = status
                    elif status == 200:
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
                    if retry_status is None and not refreshed:
                        # iter_bytes() without chunk_size disables ByteChunker's fixed-size buffering
                        # so bytes received before a mid-stream drop advance `pos` instead of being lost.
                        for chunk in resp.iter_bytes():
                            if not chunk:
                                continue
                            remaining = end - pos + 1
                            if len(chunk) > remaining:
                                chunk = chunk[:remaining]
                            if chunk:
                                self._note_bytes(len(chunk))
                                pos += len(chunk)
                                yield chunk
                            if pos > end:
                                break
            except httpx.TransportError as exc:
                made_progress = pos > pos_at_start
                failures = 0 if made_progress else failures + 1
                if failures > self._max_retries:
                    raise DownloadError(f"远程 Range 读取失败（{type(exc).__name__}）") from exc
                self._sleep_backoff(max(1, failures))
                continue

            if refreshed and pos == pos_at_start:
                # Link changed without bytes yet; retry immediately with the new URL.
                continue
            if retry_status is not None:
                failures = 0 if pos > pos_at_start else failures + 1
                if failures > self._max_retries:
                    raise DownloadError(f"远程读取连续返回 HTTP {retry_status}")
                self._sleep_backoff(max(1, failures))
                continue
            if pos <= end:
                made_progress = pos > pos_at_start
                failures = 0 if made_progress else failures + 1
                if failures > self._max_retries:
                    raise DownloadError("Range 响应提前结束，重试后仍未读完")
                self._sleep_backoff(max(1, failures))
            else:
                failures = 0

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
