"""Segmented HTTP downloader with resume, automatic link re-resolution and verification."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from collections import deque
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable

import httpx
from loguru import logger

from ..core.errors import (
    ChecksumMismatchError,
    ConcurrentDownloadError,
    DownloadError,
    InsufficientSpaceError,
    LinkExpiredError,
    NetworkError,
    OtaError,
    RangeNotSupportedError,
    RateLimitedError,
    UpstreamError,
)
from ..core.models import DownloadResult, ResolvedLink, VerifyResult, utcnow
from ..core.naming import (
    NamingPlan,
    plan_original,
    sanitize_filename,
    with_suffix,
)
from ..infra.config import AppSettings
from ..infra.redact import redact_url, url_for_log
from .verify import verify_file

ProgressCallback = Callable[[int, int, float], None]
ReResolveCallback = Callable[[], ResolvedLink]
StatusCallback = Callable[[str], None]
VerifyProgressCallback = Callable[[int, int], None]

__all__ = [
    "Downloader",
    "filename_from_url",
    "normalize_proxy_url",
    "sanitize_filename",
    "MIN_CHUNK_SIZE",
    "MAX_CHUNK_SIZE",
]

_IO_CHUNK = 256 * 1024
MIN_CHUNK_SIZE = 64 * 1024
MAX_CHUNK_SIZE = 256 * 1024 * 1024

# Re-resolution policy: unlimited refreshes as long as data keeps flowing, but
# abort after this many consecutive refreshes that delivered zero new bytes.
_REFRESH_COOLDOWN_SECONDS = 5.0
_MAX_REFRESH_STALLS = 5


def filename_from_url(url: str) -> str | None:
    path = httpx.URL(url).path
    name = path.rsplit("/", 1)[-1]
    return name or None


def _safe_proxy_label(proxy_url: str) -> str:
    """Render a proxy URL without credentials (user/password stripped)."""
    try:
        u = httpx.URL(proxy_url)
        port = f":{u.port}" if u.port else ""
        return f"{u.scheme}://{u.host}{port}"
    except Exception:  # pragma: no cover - defensive formatting
        return proxy_url.split("@")[-1]


def normalize_proxy_url(proxy: str | None) -> str | None:
    value = (proxy or "").strip()
    if not value:
        return None
    if "://" not in value:
        value = f"http://{value}"
    try:
        u = httpx.URL(value)
    except Exception as exc:
        raise ValueError(f"非法代理地址：{proxy!r}") from exc
    if u.scheme not in ("http", "https", "socks5", "socks5h") or not u.host:
        raise ValueError(f"非法代理地址：{proxy!r}（请使用 http://主机:端口 形式）")
    return value


class _RefreshController:
    """Coordinate link re-resolution across probe, parallel workers and single stream.

    - Single-flight: concurrent 401/403/410 responses share one ``re_resolve()``
      call via a mutex and a generation counter.
    - Cooldown: consecutive refreshes are spaced out to protect vendor endpoints.
    - Stall-based budget: ``re_resolve`` can run any number of times during a long
      download as long as bytes keep flowing. Only refreshes that yield zero new
      bytes since the previous refresh increment ``stalls``; after
      ``_MAX_REFRESH_STALLS`` consecutive stalls, raise ``LinkExpiredError``.
    """

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        sleep: Callable[[float], None],
        retries: int = 3,
    ) -> None:
        self._sleep = sleep
        self._retries = max(1, int(retries or 3))
        self._mutex = threading.Lock()  # single-flight re_resolve execution
        self._lock = threading.Lock()  # protects fields below (lock order: mutex -> lock)
        self.base_headers = dict(headers)
        self.url = url
        self.headers = dict(headers)
        self.generation = 0
        self.bytes_read = 0
        self.stalls = 0
        self.last_refresh_at = 0.0
        self.last_progress_snapshot: int | None = None

    def note_bytes(self, count: int) -> None:
        with self._lock:
            self.bytes_read += count

    def current(self) -> tuple[str, dict[str, str], int]:
        with self._lock:
            return self.url, dict(self.headers), self.generation

    def _call_re_resolve(self, re_resolve: ReResolveCallback) -> ResolvedLink:
        last_exc: Exception | None = None
        transient_types = (httpx.TransportError, NetworkError, RateLimitedError, UpstreamError)
        for attempt in range(1, self._retries + 1):
            try:
                refreshed = re_resolve()
                if not refreshed or not getattr(refreshed, "url", None):
                    raise LinkExpiredError("重新解析未返回有效下载链接")
                return refreshed
            except transient_types as exc:
                last_exc = exc
                if attempt >= self._retries:
                    raise
                self._sleep(min(15.0, 1.5 ** attempt + random.uniform(0.0, 0.5)))
            except OtaError:
                raise
            except Exception as exc:  # pragma: no cover - unexpected callback error
                last_exc = exc
                raise
        raise last_exc or LinkExpiredError("重新解析下载直链失败")

    def refresh(
        self,
        *,
        re_resolve: ReResolveCallback | None,
        generation_seen: int | None = None,
        reason: str = "",
    ) -> tuple[str, dict[str, str], int]:
        if re_resolve is None:
            raise LinkExpiredError(
                "下载直链已过期或不可用，且当前任务没有可用的重新解析来源",
                hint="如使用动态入口链接（如 downloadCheck）可自动重解析；也可重新获取直链后重试。",
            )
        with self._mutex:
            with self._lock:
                if generation_seen is not None and self.generation != generation_seen:
                    # Another worker already refreshed the link; reuse it.
                    return self.url, dict(self.headers), self.generation
                if self.last_progress_snapshot is not None and self.bytes_read == self.last_progress_snapshot:
                    self.stalls += 1
                else:
                    self.stalls = 0
                if self.stalls >= _MAX_REFRESH_STALLS:
                    raise LinkExpiredError(
                        f"直链连续 {self.stalls} 次重新解析后仍未拉到任何数据，已停止下载",
                        hint="进度已保留在 .part 文件中；可稍后重跑同一命令续传，或检查来源链接是否仍然有效。",
                        details={"consecutive_stalls": self.stalls},
                    )
                now = time.monotonic()
                cooldown_wait = (
                    max(0.0, _REFRESH_COOLDOWN_SECONDS - (now - self.last_refresh_at))
                    if self.last_refresh_at > 0
                    else 0.0
                )
                logger.info(
                    "re-resolving download URL (reason={}, consecutive stalls {}/{})",
                    reason or "rejected",
                    self.stalls,
                    _MAX_REFRESH_STALLS,
                )
            if cooldown_wait > 0:
                self._sleep(cooldown_wait)
            refreshed = self._call_re_resolve(re_resolve)
            with self._lock:
                self.url = refreshed.url
                self.headers = {**self.base_headers, **(refreshed.required_headers or {})}
                self.generation += 1
                self.last_refresh_at = time.monotonic()
                self.last_progress_snapshot = self.bytes_read
                return self.url, dict(self.headers), self.generation


@dataclass
class _Probe:
    status: int
    url: str
    total_size: int | None
    accept_ranges: bool
    etag: str | None
    last_modified: str | None


@dataclass
class _Segment:
    start: int
    end: int  # inclusive
    done: int = 0
    write_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def length(self) -> int:
        return self.end - self.start + 1

    def to_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "done": self.done}


def _write_all(fh: BinaryIO, data: bytes) -> None:
    """Write all bytes to an unbuffered binary file handle."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = fh.write(view[written:])
        if not n:
            raise OSError("disk write returned zero bytes")
        written += n


@contextmanager
def _part_file_lock(part_path: Path):
    """Cross-process exclusive lock guarding one ``.part`` file and its state JSON.

    Uses an advisory byte-range lock (``msvcrt.locking`` on Windows, ``flock`` elsewhere)
    on a lock file kept under the system temp directory keyed by the resolved target path
    hash. Keeping lock files out of the download folder avoids leaving ``*.part*`` clutter
    behind after completion, and keying by resolved target path makes separate processes
    (even with different ``OTA_ATLAS_HOME`` settings) contend on the exact same lock.
    Lock files are intentionally never unlinked: removing a lock file while another
    process is opening it would let two processes lock different inodes.
    """
    import hashlib

    resolved_key = str(part_path.resolve())
    digest = hashlib.sha256(resolved_key.encode("utf-8", errors="replace")).hexdigest()[:24]
    lock_dir = Path(tempfile.gettempdir()) / "OtaAtlas" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"part-{digest}.lock"
    fh = open(lock_path, "a+b")
    acquired = False
    try:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as exc:
            raise ConcurrentDownloadError(
                f"目标文件正在被另一个下载任务写入：{part_path.name}",
                details={"part_file": str(part_path), "lock_file": str(lock_path)},
            ) from exc
        yield
    finally:
        if acquired:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def _cleanup_orphan_state_tmps(state_path: Path) -> None:
    """Remove temporary state files left behind by interrupted processes.

    Only called while holding the exclusive ``.part`` lock, so no active local
    download for this target can be writing these temp files.
    """
    candidates = list(state_path.parent.glob(state_path.name + ".*.tmp"))
    candidates.append(state_path.with_name(state_path.name + ".tmp"))
    for tmp in candidates:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class Downloader:
    def __init__(
        self,
        settings: AppSettings,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        trust_env: bool = True,
        proxy: str | None = None,
        max_workers: int | None = None,
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        self._owns_client = client is None
        self._trust_env = bool(trust_env)
        self._proxy = normalize_proxy_url(proxy)
        self._max_workers = max_workers
        self._client = client or self._build_client()

    def _build_client(self) -> httpx.Client:
        pool_size = max(128, int(self.settings.download.segments or 4), int(self._max_workers or 0))
        timeout = httpx.Timeout(
            self.settings.http.timeout_read,
            connect=self.settings.http.timeout_connect,
            pool=max(60.0, self.settings.http.timeout_read),
        )
        kwargs: dict[str, Any] = {
            "follow_redirects": True,
            "timeout": timeout,
            "headers": {"User-Agent": self.settings.http.user_agent},
            "limits": httpx.Limits(
                max_connections=pool_size,
                max_keepalive_connections=pool_size,
                keepalive_expiry=15.0,
            ),
        }
        if self._proxy:
            kwargs["proxy"] = self._proxy
            kwargs["trust_env"] = False
        else:
            kwargs["trust_env"] = self._trust_env
        return httpx.Client(**kwargs)

    def configure_proxy(
        self,
        *,
        trust_env: bool = True,
        proxy: str | None = None,
        max_workers: int | None = None,
    ) -> None:
        """Configure proxy routing and connection pool sizing (rebuilds owned client if changed)."""
        new_proxy = normalize_proxy_url(proxy)
        new_trust = bool(trust_env)
        changed = (
            new_proxy != self._proxy
            or new_trust != self._trust_env
            or max_workers != self._max_workers
        )
        self._proxy = new_proxy
        self._trust_env = new_trust
        self._max_workers = max_workers
        if self._owns_client and changed:
            old_client = self._client
            self._client = self._build_client()
            old_client.close()

    def describe_proxy_path(self, url: str | None = None) -> str:
        """Human-readable summary of how requests to ``url`` are routed."""
        if self._proxy:
            return f"指定代理 {_safe_proxy_label(self._proxy)}（本次 --proxy 生效）"
        if not self._trust_env:
            return "直连（已忽略系统代理与环境变量代理；对 TUN 虚拟网卡模式不保证生效）"
        try:
            parsed = httpx.URL(url) if url else None
            scheme = (parsed.scheme if parsed else "https").lower()
            host = (parsed.host if parsed else "") or ""
        except Exception:  # pragma: no cover
            scheme, host = "https", ""
        try:
            if host and urllib.request.proxy_bypass(host):
                return "直连（目标主机命中系统代理绕过规则 NO_PROXY / ProxyOverride）"
        except Exception:  # pragma: no cover
            pass
        try:
            proxies = urllib.request.getproxies()
        except Exception:  # pragma: no cover
            proxies = {}
        proxy = (
            proxies.get(scheme)
            or proxies.get("all")
            or proxies.get("http")
            or proxies.get("https")
        )
        if proxy:
            return (
                f"经系统/环境代理 {_safe_proxy_label(proxy)}"
                "（若代理软件处于全局模式，国内包也会经代理节点转发；可加 --no-proxy 强制直连）"
            )
        return "直连（未检测到系统代理）"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "Downloader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----------------------------------------------------------------- public
    def probe(
        self,
        *,
        url: str,
        headers: dict[str, str] | None = None,
        re_resolve: ReResolveCallback | None = None,
    ) -> dict:
        """Resolve/probe a download URL without downloading (HEAD + range support)."""
        probe, final_url, _ = self._probe_with_refresh(url, dict(headers or {}), re_resolve)
        return {
            "status": probe.status,
            "host": url_for_log(final_url),
            "total_size": probe.total_size,
            "accept_ranges": probe.accept_ranges,
            "etag": probe.etag,
            "last_modified": probe.last_modified,
        }

    def download(
        self,
        *,
        url: str,
        filename: str | None = None,
        mirror_urls: list[str] | None = None,
        expected_md5: str | None = None,
        expected_sha256: str | None = None,
        headers: dict[str, str] | None = None,
        dest_dir: Path | None = None,
        re_resolve: ReResolveCallback | None = None,
        progress: ProgressCallback | None = None,
        segments: int | None = None,
        chunk_size: int | None = None,
        max_attempts: int = 2,
        naming_plan: NamingPlan | None = None,
        compute_hash: bool = False,
        verify_progress: VerifyProgressCallback | None = None,
        status_cb: StatusCallback | None = None,
    ) -> DownloadResult:
        dl = self.settings.download
        dest_dir = Path(dest_dir) if dest_dir else self.settings.downloads_path
        dest_dir.mkdir(parents=True, exist_ok=True)
        expected_md5 = expected_md5.strip().lower() if expected_md5 else None
        expected_sha256 = expected_sha256.strip().lower() if expected_sha256 else None

        legacy_mode = naming_plan is None
        plan = naming_plan if naming_plan is not None else plan_original(filename or filename_from_url(url) or "download.bin")
        existing = self._prepare_target(plan, dest_dir, expected_md5, expected_sha256, url=url, legacy=legacy_mode)
        if existing is not None:
            existing.downloaded_from_host = httpx.URL(url).host
            return existing

        candidates: list[str] = []
        for item in [url, *(mirror_urls or [])]:
            if item and item not in candidates:
                candidates.append(item)

        last_error: OtaError | None = None
        for index, candidate_url in enumerate(candidates):
            try:
                return self._download_one_url(
                    url=candidate_url,
                    headers=dict(headers or {}),
                    expected_md5=expected_md5,
                    expected_sha256=expected_sha256,
                    dest_dir=dest_dir,
                    re_resolve=re_resolve,
                    progress=progress,
                    segment_count=max(1, min(256, int(segments or dl.segments))),
                    chunk_size=max(MIN_CHUNK_SIZE, min(MAX_CHUNK_SIZE, int(chunk_size or dl.chunk_size))),
                    max_attempts=max_attempts,
                    plan=plan,
                    compute_hash=compute_hash,
                    verify_progress=verify_progress,
                    status_cb=status_cb,
                )
            except (DownloadError, ChecksumMismatchError, LinkExpiredError) as exc:
                last_error = exc
                if index < len(candidates) - 1:
                    msg = f"主源或当前镜像失败（{exc.message}），切换到备用镜像（{index + 2}/{len(candidates)}）"
                    if status_cb:
                        status_cb(msg)
                    logger.warning(
                        "source {} failed ({}); falling back to next mirror ({}/{})",
                        url_for_log(candidate_url),
                        exc.message,
                        index + 2,
                        len(candidates),
                    )
                    continue
                raise
        raise last_error or DownloadError("下载失败")

    def _download_one_url(
        self,
        *,
        url: str,
        headers: dict[str, str],
        expected_md5: str | None,
        expected_sha256: str | None,
        dest_dir: Path,
        re_resolve: ReResolveCallback | None,
        progress: ProgressCallback | None,
        segment_count: int,
        chunk_size: int,
        max_attempts: int,
        plan: NamingPlan,
        compute_hash: bool = False,
        verify_progress: VerifyProgressCallback | None = None,
        status_cb: StatusCallback | None = None,
    ) -> DownloadResult:
        part_path = dest_dir / f"{plan.filename}.part"
        state_path = dest_dir / f"{plan.filename}.part.json"
        started = time.monotonic()
        last_checksum_error: ChecksumMismatchError | None = None

        with _part_file_lock(part_path):
            _cleanup_orphan_state_tmps(state_path)
            for attempt in range(1, max(1, max_attempts) + 1):
                part_path, resumed, total = self._download_once(
                    url=url,
                    headers=headers,
                    part_path=part_path,
                    state_path=state_path,
                    segment_count=segment_count,
                    chunk_size=chunk_size,
                    re_resolve=re_resolve,
                    progress=progress,
                    status_cb=status_cb,
                )
                verification = verify_file(
                    part_path,
                    md5=expected_md5,
                    sha256=expected_sha256,
                    on_demand=True,
                    compute_all=compute_hash,
                    progress=verify_progress,
                )
                if verification.ok is False:
                    bad = (dest_dir / plan.filename).with_suffix((dest_dir / plan.filename).suffix + ".bad")
                    try:
                        os.replace(part_path, bad)
                    except OSError:
                        pass
                    self._remove(state_path)
                    last_checksum_error = ChecksumMismatchError(
                        "整包哈希校验失败",
                        hint="文件可能下载损坏或上游内容已变化；已隔离为 .bad 文件。",
                        details={
                            "expected_md5": expected_md5,
                            "expected_sha256": expected_sha256,
                            "actual_md5": verification.md5,
                            "actual_sha256": verification.sha256,
                            "mismatches": verification.mismatches,
                            "quarantined": str(bad),
                        },
                    )
                    logger.warning("checksum mismatch ({}), attempt {}/{}", ",".join(verification.mismatches), attempt, max_attempts)
                    if attempt < max_attempts:
                        if status_cb:
                            status_cb("整包哈希校验未通过，正在重新下载以重试…")
                        continue
                    raise last_checksum_error

                dest = self._finalize_target(plan, dest_dir, part_path, expected_md5, expected_sha256)
                self._remove(state_path)
                elapsed = round(time.monotonic() - started, 2)
                return DownloadResult(
                    path=str(dest),
                    filename=plan.filename,
                    bytes_downloaded=verification.size_bytes,
                    total_bytes=total or verification.size_bytes,
                    md5=verification.md5,
                    sha256=verification.sha256,
                    verified=verification.ok,
                    resumed=resumed,
                    attempts=attempt,
                    elapsed_seconds=elapsed,
                    url=redact_url(url),
                    original_filename=plan.original_filename,
                    requested_filename=plan.requested_filename,
                    naming_mode=plan.mode,
                    naming_fallback=plan.fallback,
                    naming_fallback_reason=plan.reason,
                    downloaded_from_host=httpx.URL(url).host,
                )

        raise last_checksum_error or DownloadError("下载失败")

    # ---------------------------------------------------------- naming helpers
    def _existing_result(self, path: Path, verification: VerifyResult, plan: NamingPlan, url: str) -> DownloadResult:
        logger.info("file already exists and matches: {}", path.name)
        return DownloadResult(
            path=str(path),
            filename=path.name,
            bytes_downloaded=verification.size_bytes,
            total_bytes=verification.size_bytes,
            md5=verification.md5,
            sha256=verification.sha256,
            verified=verification.ok,
            resumed=False,
            attempts=0,
            elapsed_seconds=0.0,
            url=redact_url(url),
            original_filename=plan.original_filename,
            requested_filename=plan.requested_filename,
            naming_mode=plan.mode,
            naming_fallback=plan.fallback,
            naming_fallback_reason=plan.reason,
            downloaded_from_host=httpx.URL(url).host,
        )

    def _unique_suffix_name(self, dest_dir: Path, base: str) -> str:
        for index in range(2, 1000):
            name = with_suffix(base, index)
            candidate = dest_dir / name
            if not candidate.exists() or candidate.stat().st_size == 0:
                return name
        raise DownloadError("无法为文件找到可用的名称（同名文件过多）")

    def _prepare_target(
        self,
        plan: NamingPlan,
        dest_dir: Path,
        expected_md5: str | None,
        expected_sha256: str | None,
        *,
        url: str,
        legacy: bool,
    ) -> DownloadResult | None:
        """Check existing target; apply naming fallback/suffix rules. Returns a result if reusable."""
        candidate = dest_dir / plan.filename
        has_expected = bool(expected_md5 or expected_sha256)

        if candidate.exists() and candidate.stat().st_size > 0:
            if legacy:
                existing = verify_file(candidate, md5=expected_md5, sha256=expected_sha256, on_demand=True)
                if existing.ok is not False:
                    return self._existing_result(candidate, existing, plan, url)
                bad = candidate.with_suffix(candidate.suffix + ".bad")
                os.replace(candidate, bad)
                logger.warning("existing file failed checksum, moved to {}", bad.name)
                return None

            if has_expected:
                existing = verify_file(candidate, md5=expected_md5, sha256=expected_sha256, on_demand=True)
                if existing.ok is True:
                    return self._existing_result(candidate, existing, plan, url)

            # Friendly target exists with different (or unprovable) content -> fallback to original name.
            if plan.filename != plan.original_filename:
                plan.requested_filename = plan.requested_filename or plan.filename
                plan.filename = plan.original_filename
                plan.mode = "fallback_original"
                plan.fallback = True
                plan.reason = "conflict"
                logger.warning("friendly target exists with different content; falling back to original name {}", plan.filename)

            original_path = dest_dir / plan.filename
            if not original_path.exists() or original_path.stat().st_size == 0:
                return None
            if has_expected:
                existing = verify_file(original_path, md5=expected_md5, sha256=expected_sha256, on_demand=True)
                if existing.ok is True:
                    return self._existing_result(original_path, existing, plan, url)

            # Original filename also conflicts -> append numeric suffix and tell the user.
            plan.filename = self._unique_suffix_name(dest_dir, plan.original_filename)
            plan.original_collision = True
            plan.fallback = True
            if plan.mode == "friendly":
                plan.mode = "fallback_original"
            if not plan.reason:
                plan.reason = "original_collision"
            elif "original_collision" not in plan.reason:
                plan.reason = f"{plan.reason}; original_collision"
            logger.warning("original filename also exists; using {}", plan.filename)
        return None

    def _finalize_target(
        self,
        plan: NamingPlan,
        dest_dir: Path,
        part_path: Path,
        expected_md5: str | None,
        expected_sha256: str | None,
    ) -> Path:
        """Move the verified .part file to its final name; fall back to the original name on conflicts/errors."""
        has_expected = bool(expected_md5 or expected_sha256)
        target = dest_dir / plan.filename
        if target.exists() and target.stat().st_size > 0:
            if has_expected:
                existing = verify_file(target, md5=expected_md5, sha256=expected_sha256, on_demand=True)
                if existing.ok is True:
                    self._remove(part_path)
                    return target
            if plan.filename != plan.original_filename:
                plan.requested_filename = plan.requested_filename or plan.filename
                plan.filename = plan.original_filename
                plan.mode = "fallback_original"
                plan.fallback = True
                plan.reason = "conflict"
                target = dest_dir / plan.filename
            if target.exists() and target.stat().st_size > 0:
                plan.filename = self._unique_suffix_name(dest_dir, plan.original_filename)
                plan.original_collision = True
                plan.fallback = True
                if plan.mode == "friendly":
                    plan.mode = "fallback_original"
                if not plan.reason:
                    plan.reason = "original_collision"
                elif "original_collision" not in plan.reason:
                    plan.reason = f"{plan.reason}; original_collision"
                target = dest_dir / plan.filename

        try:
            os.replace(part_path, target)
            return target
        except OSError as exc:
            if plan.filename == plan.original_filename:
                raise DownloadError(
                    f"保存下载文件失败：{type(exc).__name__}: {exc}",
                    hint="文件可能被其他程序占用，或目标路径不可写；请关闭占用程序后重试。",
                ) from exc
            requested = plan.requested_filename or plan.filename
            logger.warning("rename to {} failed ({}); falling back to original filename", plan.filename, type(exc).__name__)
            plan.requested_filename = requested
            plan.filename = plan.original_filename
            plan.mode = "fallback_original"
            plan.fallback = True
            plan.reason = f"rename_failed:{type(exc).__name__}"
            target = dest_dir / plan.filename
            if target.exists() and target.stat().st_size > 0:
                plan.filename = self._unique_suffix_name(dest_dir, plan.original_filename)
                plan.original_collision = True
                target = dest_dir / plan.filename
            try:
                os.replace(part_path, target)
                return target
            except OSError as exc2:
                raise DownloadError(
                    f"保存下载文件失败（友好名与原文件名均不可用）：{type(exc2).__name__}: {exc2}",
                    hint="请检查下载目录权限与文件占用情况。",
                ) from exc2

    # ------------------------------------------------------------- one attempt
    def _download_once(
        self,
        *,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        state_path: Path,
        segment_count: int,
        chunk_size: int,
        re_resolve: ReResolveCallback | None,
        progress: ProgressCallback | None,
        status_cb: StatusCallback | None = None,
    ) -> tuple[Path, bool, int | None]:
        controller = _RefreshController(url, headers, self._sleep, self.settings.download.retries)
        probe, url, headers = self._probe_with_refresh(url, headers, re_resolve, controller)
        total = probe.total_size
        if total is not None and total <= 0:
            raise DownloadError("下载地址返回了空文件", details={"host": url_for_log(url)})

        use_parallel = bool(probe.accept_ranges and total and total > chunk_size and segment_count > 1)
        if not use_parallel:
            # Never delete single-stream resume state here; _download_single validates it.
            # Only discard stale parallel state so it cannot confuse later runs.
            if state_path.exists() and not self._is_single_state(state_path):
                self._remove(state_path)
            if (
                not probe.accept_ranges
                and segment_count > 1
                and total
                and total > 0
            ):
                msg = "服务端不支持 Range 分段，已使用单连接下载（单流内部支持断点续传）"
                logger.info(msg)
                if status_cb:
                    status_cb(msg)
            downloaded, resumed_single = self._download_single(
                url=url,
                headers=headers,
                part_path=part_path,
                state_path=state_path,
                total=total,
                etag=probe.etag,
                re_resolve=re_resolve,
                controller=controller,
                progress=progress,
            )
            return part_path, resumed_single, total or downloaded

        seg_list = self._load_state(state_path, probe, chunk_size)
        resumed = False
        if seg_list is None:
            if state_path.exists() and self._state_chunk_size_mismatch(state_path, chunk_size):
                msg = "分块大小（--chunk-size）已变更，旧的续传进度无法沿用，已作废并将重新下载"
                logger.warning(msg)
                if status_cb:
                    status_cb(msg)
            self._remove(part_path)
            self._remove(state_path)
            seg_list = self._make_segments(total, chunk_size)
        else:
            resumed = any(seg.done > 0 for seg in seg_list)
            logger.info("resuming {} ({} / {} bytes)", part_path.name, sum(s.done for s in seg_list), total)

        self._check_space(part_path.parent, total, sum(s.done for s in seg_list))
        # Keep existing bytes when resuming: "wb" would truncate the .part file.
        mode = "r+b" if part_path.exists() else "wb"
        with open(part_path, mode) as fh:
            fh.truncate(total)

        try:
            self._download_parallel(
                url=url,
                headers=headers,
                part_path=part_path,
                state_path=state_path,
                seg_list=seg_list,
                total=total,
                chunk_size=chunk_size,
                probe=probe,
                segment_count=segment_count,
                re_resolve=re_resolve,
                progress=progress,
                controller=controller,
            )
        except RangeNotSupportedError:
            msg = "服务端忽略 Range 分段请求，已回退为单连接下载"
            logger.warning(msg)
            if status_cb:
                status_cb(msg)
            # Parallel .part may contain preallocated holes; reset before single flow.
            self._remove(state_path)
            downloaded, _ = self._download_single(
                url=url,
                headers=headers,
                part_path=part_path,
                state_path=state_path,
                total=total,
                etag=probe.etag,
                re_resolve=re_resolve,
                controller=controller,
                progress=progress,
            )
            return part_path, False, total or downloaded
        return part_path, resumed, total

    @staticmethod
    def _is_single_state(state_path: Path) -> bool:
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return isinstance(data, dict) and data.get("mode") == "single"

    @staticmethod
    def _state_chunk_size_mismatch(state_path: Path, chunk_size: int) -> bool:
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return (
            isinstance(data, dict)
            and isinstance(data.get("segments"), list)
            and "chunk_size" in data
            and data.get("chunk_size") != chunk_size
        )

    @staticmethod
    def _make_segments(total: int, chunk_size: int) -> list[_Segment]:
        segments: list[_Segment] = []
        start = 0
        while start < total:
            end = min(total - 1, start + chunk_size - 1)
            segments.append(_Segment(start=start, end=end))
            start = end + 1
        return segments

    @staticmethod
    def _load_state(state_path: Path, probe: _Probe, chunk_size: int) -> list[_Segment] | None:
        if not state_path.exists() or probe.total_size is None:
            return None
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or data.get("mode") == "single":
            return None
        if data.get("version") != 1 or data.get("total_size") != probe.total_size:
            return None
        if data.get("chunk_size") != chunk_size:
            return None
        if probe.etag and data.get("etag") != probe.etag:
            return None
        try:
            segments = [_Segment(int(s["start"]), int(s["end"]), int(s["done"])) for s in data["segments"]]
        except (KeyError, TypeError, ValueError):
            return None
        if not segments:
            return None
        expected_start = 0
        for seg in segments:
            if seg.start != expected_start or seg.end < seg.start or not (0 <= seg.done <= seg.length):
                return None
            expected_start = seg.end + 1
        if expected_start != probe.total_size:
            return None
        return segments

    def _check_space(self, directory: Path, total: int, already: int) -> None:
        try:
            free = shutil.disk_usage(directory).free
        except OSError:
            return
        need = max(0, total - already) + 64 * 1024 * 1024
        if free < need:
            raise InsufficientSpaceError(
                f"磁盘空间不足：需要约 {need / 1024**3:.2f} GiB，可用 {free / 1024**3:.2f} GiB",
                hint="更换下载目录（--output-dir）或清理磁盘空间后重试。",
                details={"directory": str(directory), "free_bytes": free, "need_bytes": need},
            )

    @staticmethod
    def _remove(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------ probe
    def _range_probe_get(self, url: str, headers: dict[str, str]) -> _Probe:
        """Probe with a streaming 1-byte GET (Range: bytes=0-0)."""
        max_tries = 3
        last_exc: httpx.TransportError | None = None
        for attempt in range(max_tries):
            try:
                with self._client.stream(
                    "GET", url, headers={**headers, "Range": "bytes=0-0"}, follow_redirects=True
                ) as probe_resp:
                    status = probe_resp.status_code
                    total: int | None = None
                    content_range = probe_resp.headers.get("content-range") or ""
                    match = re.search(r"/(\d+)\s*$", content_range)
                    if match:
                        total = int(match.group(1))
                    elif (probe_resp.headers.get("content-length") or "").isdigit() and status != 206:
                        total = int(probe_resp.headers["content-length"])
                    accept = status == 206
                    return _Probe(
                        status=status,
                        url=str(probe_resp.url),
                        total_size=total,
                        accept_ranges=accept,
                        etag=probe_resp.headers.get("etag"),
                        last_modified=probe_resp.headers.get("last-modified"),
                    )
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < max_tries - 1:
                    self._sleep(0.5 * (attempt + 1))
        raise DownloadError(f"探测下载地址失败（{type(last_exc).__name__ if last_exc else 'TransportError'}）") from last_exc

    def _probe(self, url: str, headers: dict[str, str]) -> _Probe:
        max_tries = 3
        resp: httpx.Response | None = None
        last_exc: httpx.TransportError | None = None
        for attempt in range(max_tries):
            try:
                resp = self._client.head(url, headers=headers, follow_redirects=True)
                break
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < max_tries - 1:
                    self._sleep(0.5 * (attempt + 1))
        if resp is None:
            raise DownloadError(f"探测下载地址失败（{type(last_exc).__name__ if last_exc else 'TransportError'}）") from last_exc

        length = resp.headers.get("content-length")
        if resp.status_code < 400 and length and length.isdigit():
            total_size = int(length)
            accept_ranges = "bytes" in (resp.headers.get("accept-ranges") or "").lower()
            etag = resp.headers.get("etag")
            last_modified = resp.headers.get("last-modified")
            if not accept_ranges:
                # Some CDNs omit Accept-Ranges on HEAD even though GET honors Range.
                # Verify with a tiny 1-byte ranged GET before deciding single-stream.
                try:
                    gp = self._range_probe_get(url, headers)
                    if gp.status == 206 and gp.total_size is not None and gp.total_size == total_size:
                        accept_ranges = True
                        if not etag and gp.etag:
                            etag = gp.etag
                except DownloadError:
                    logger.debug("HEAD missing Accept-Ranges and range GET verification failed; use single stream")
            return _Probe(
                status=resp.status_code,
                url=str(resp.url),
                total_size=total_size,
                accept_ranges=accept_ranges,
                etag=etag,
                last_modified=last_modified,
            )
        if resp.status_code >= 400 and resp.status_code not in (405, 501):
            return _Probe(resp.status_code, str(resp.url), None, False, None, None)

        # HEAD unsupported or no Content-Length: probe with a 1-byte ranged GET.
        return self._range_probe_get(url, headers)

    def _probe_with_refresh(
        self,
        url: str,
        headers: dict[str, str],
        re_resolve: ReResolveCallback | None,
        controller: _RefreshController | None = None,
    ) -> tuple[_Probe, str, dict[str, str]]:
        ctrl = controller or _RefreshController(url, headers, self._sleep, self.settings.download.retries)
        while True:
            cur_url, cur_headers, _ = ctrl.current()
            probe = self._probe(cur_url, cur_headers)
            if probe.status in (401, 403, 410):
                if re_resolve is not None:
                    logger.info("download link rejected (HTTP {}), re-resolving", probe.status)
                    ctrl.refresh(re_resolve=re_resolve, reason=f"probe HTTP {probe.status}")
                    continue
                raise LinkExpiredError(
                    f"下载直链不可用（HTTP {probe.status}）",
                    hint="直链可能已过期；请重新执行解析，或使用 downloadCheck 原始链接以便自动重解析。",
                    details={"host": url_for_log(cur_url)},
                )
            if probe.status >= 400:
                raise DownloadError(
                    f"无法访问下载地址（HTTP {probe.status}）",
                    details={"host": url_for_log(cur_url)},
                )
            # Ensure controller holds the latest headers/url (incl. any redirects handled by httpx).
            return probe, cur_url, cur_headers

    # --------------------------------------------------------------- parallel
    def _download_parallel(
        self,
        *,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        state_path: Path,
        seg_list: list[_Segment],
        total: int,
        chunk_size: int,
        probe: _Probe,
        segment_count: int,
        re_resolve: ReResolveCallback | None,
        progress: ProgressCallback | None,
        controller: _RefreshController | None = None,
    ) -> None:
        ctrl = controller or _RefreshController(url, headers, self._sleep, self.settings.download.retries)
        cond = threading.Condition(threading.Lock())
        state_lock = threading.Lock()
        stop = threading.Event()
        errors: list[BaseException] = []
        pending: deque[int] = deque(i for i, s in enumerate(seg_list) if s.done < s.length)
        in_flight: set[int] = set()
        handles: dict[int, BinaryIO] = {}
        counters = {
            "done": sum(s.done for s in seg_list),
            "initial": sum(s.done for s in seg_list),
            "started": time.monotonic(),
            "last_cb": 0.0,
            "last_save": 0.0,
        }
        max_failures = max(1, self.settings.download.retries)
        # Global zero-byte failure budget: per-segment hiccups are requeued so one bad CDN edge IP
        # never kills other healthy workers; only sustained GLOBAL failure (nothing downloaded at all
        # across budget consecutive failure rounds) aborts the current URL to allow mirror failover.
        global_fail_guard = {"count": 0}
        global_failure_budget = max(12, max_failures * 6)

        def emit(force: bool = False) -> None:
            # Caller must hold cond.
            if progress is None:
                return
            now = time.monotonic()
            if not force and now - counters["last_cb"] < 0.2:
                return
            counters["last_cb"] = now
            elapsed = max(now - counters["started"], 1e-6)
            speed = max(0.0, (counters["done"] - counters["initial"]) / elapsed)
            done_now = counters["done"]
            try:
                progress(done_now, total, speed)
            except Exception:  # pragma: no cover - UI callbacks must never break downloads
                pass

        def save_state(force: bool = False) -> None:
            # Snapshot metadata under cond (brief, no disk I/O), then serialize writes via state_lock.
            # Never holds state_lock while acquiring cond or vice versa.
            with cond:
                snapshot = [seg.to_dict() for seg in seg_list]
            if force:
                state_lock.acquire()
            else:
                if not state_lock.acquire(blocking=False):
                    return
            try:
                now = time.monotonic()
                if not force and now - counters["last_save"] < 1.0:
                    return
                payload = {
                    "version": 1,
                    "mode": "parallel",
                    "total_size": total,
                    "etag": probe.etag,
                    "chunk_size": chunk_size,
                    "segments": snapshot,
                    "updated_at": utcnow().isoformat(timespec="seconds"),
                }
                tmp = state_path.with_name(state_path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
                try:
                    tmp.write_text(json.dumps(payload), encoding="utf-8")
                    os.replace(tmp, state_path)
                finally:
                    if tmp.exists():
                        try:
                            tmp.unlink(missing_ok=True)
                        except OSError:
                            pass
                counters["last_save"] = time.monotonic()
            except OSError as exc:  # pragma: no cover - disk errors surface later
                logger.warning("failed to persist resume state: {}", type(exc).__name__)
            finally:
                state_lock.release()

        def get_handle() -> BinaryIO:
            # Per-worker-thread dedicated unbuffered fd: independent OS file pointer and immediate WriteFile
            # calls (no Python 8KB userspace buffer lagging behind recorded `done` if process is killed).
            tid = threading.get_ident()
            fh = handles.get(tid)
            if fh is None or fh.closed:
                fh = open(part_path, "r+b", buffering=0)
                handles[tid] = fh
            return fh

        def abort_with(exc: BaseException) -> None:
            with cond:
                errors.append(exc)
                stop.set()
                cond.notify_all()

        def requeue_or_abort(index: int, reason: str) -> bool:
            """Return True if the segment was requeued (caller should stop working on it and return)."""
            should_requeue = False
            with cond:
                in_flight.discard(index)
                if not stop.is_set():
                    global_fail_guard["count"] += 1
                    if global_fail_guard["count"] <= global_failure_budget:
                        seg_ref = seg_list[index]
                        if seg_ref.done < seg_ref.length and index not in pending:
                            pending.append(index)
                        cond.notify_all()
                        should_requeue = True
                    else:
                        errors.append(DownloadError(reason))
                        stop.set()
                        cond.notify_all()
            return should_requeue

        def process_segment(index: int) -> None:
            seg = seg_list[index]
            failures = 0
            while True:
                if stop.is_set():
                    return
                with seg.write_lock:
                    if seg.done >= seg.length:
                        return
                    offset = seg.start + seg.done
                    seg_start = seg.start
                    req_end = seg.end
                    done_at_start = seg.done
                with cond:
                    seg_count_now = len(seg_list)
                current_url, current_headers, generation = ctrl.current()
                request_headers = {**current_headers, "Range": f"bytes={offset}-{req_end}"}
                try:
                    with self._client.stream("GET", current_url, headers=request_headers, follow_redirects=True) as resp:
                        status = resp.status_code
                        if status in (401, 403, 410):
                            ctrl.refresh(re_resolve=re_resolve, generation_seen=generation, reason=f"segment HTTP {status}")
                            continue
                        if status == 416:
                            raise DownloadError("服务器返回 416（Range 不被接受）", details={"offset": offset})
                        if status in (429, 500, 502, 503, 504):
                            failures += 1
                            if failures > max_failures:
                                if requeue_or_abort(index, f"分段下载网络失败（HTTP {status}）"):
                                    return
                                return
                            self._sleep(min(20.0, 1.5 ** failures + random.uniform(0.0, 0.4)))
                            continue
                        if status >= 400:
                            raise DownloadError(f"CDN 返回 HTTP {status}")
                        if status == 200 and (offset > 0 or seg_start > 0 or seg_count_now > 1):
                            raise RangeNotSupportedError("CDN 未按 Range 返回分段内容")
                        if status not in (200, 206):
                            raise DownloadError(f"CDN 返回了意外的状态码 {status}")

                        fh = get_handle()
                        seg_finished = False
                        for chunk in resp.iter_bytes(_IO_CHUNK):
                            if not chunk:
                                continue
                            n = 0
                            with seg.write_lock:
                                if stop.is_set():
                                    return
                                # Re-evaluate end under per-segment lock: tail splitting may have shrunk it.
                                remaining = (seg.end - seg.start + 1) - seg.done
                                if remaining <= 0:
                                    seg_finished = True
                                    break
                                if len(chunk) > remaining:
                                    chunk = chunk[:remaining]
                                fh.seek(seg.start + seg.done)
                                _write_all(fh, chunk)
                                n = len(chunk)
                                seg.done += n
                                if seg.done >= seg.length:
                                    seg_finished = True
                            # Update shared counters outside write_lock to allow cross-segment parallel disk I/O.
                            ctrl.note_bytes(n)
                            with cond:
                                counters["done"] += n
                                global_fail_guard["count"] = 0
                                emit()
                            save_state()
                            if seg_finished:
                                break
                        if seg_finished:
                            failures = 0
                            return
                        # Stream ended before segment finished: treat as transient failure and resume.
                        raise httpx.ReadError("segment response ended before expected byte count")
                except RangeNotSupportedError as exc:
                    abort_with(exc)
                    return
                except httpx.TransportError as exc:
                    with seg.write_lock:
                        made_progress = seg.done > done_at_start
                    requeue_now = False
                    with cond:
                        # Reset consecutive failure counter whenever bytes were transferred
                        # on this attempt (range resume handles transient drops cleanly).
                        failures = 0 if made_progress else failures + 1
                        requeue_now = failures > max_failures
                    if requeue_now:
                        if requeue_or_abort(index, f"分段下载网络失败（{type(exc).__name__}）"):
                            return
                        return
                    self._sleep(min(20.0, 1.5 ** max(1, failures) + random.uniform(0.0, 0.4)))
                    continue
                except OtaError as exc:
                    abort_with(exc)
                    return
                except OSError as exc:
                    abort_with(DownloadError(f"写入下载文件失败：{type(exc).__name__}: {exc}"))
                    return
                except Exception as exc:  # pragma: no cover - defensive
                    abort_with(DownloadError(f"分段下载异常：{type(exc).__name__}: {exc}"))
                    return

        def worker() -> None:
            while not stop.is_set():
                with cond:
                    while not pending and not stop.is_set():
                        if not in_flight:
                            stop.set()
                            cond.notify_all()
                            return
                        cond.wait(timeout=0.2)
                    if stop.is_set():
                        return
                    index = pending.popleft()
                    in_flight.add(index)
                try:
                    process_segment(index)
                finally:
                    with cond:
                        in_flight.discard(index)
                        cond.notify_all()

        def split_tail_locked(idle_count: int) -> None:
            # Called with cond held. Never blocks on seg.write_lock (non-blocking acquire),
            # and workers never acquire cond while holding write_lock -> one-way lock order.
            piece = max(64 * 1024, min(2 * 1024 * 1024, chunk_size // 2))
            min_keep = max(32 * 1024, piece // 2)
            max_new = min(idle_count, 4)
            created = 0
            candidates = [i for i in list(in_flight) if seg_list[i].done < seg_list[i].length]
            candidates.sort(
                key=lambda i: seg_list[i].end - seg_list[i].start - seg_list[i].done,
                reverse=True,
            )
            for idx in candidates:
                if created >= max_new:
                    break
                seg = seg_list[idx]
                if not seg.write_lock.acquire(blocking=False):
                    continue
                try:
                    cur_offset = seg.start + seg.done
                    rem = seg.end - cur_offset + 1
                    if rem < piece + min_keep:
                        continue
                    cut_end = cur_offset + (rem // 2)
                    if cut_end - cur_offset < min_keep or (seg.end - cut_end + 1) < min_keep:
                        continue
                    old_end = seg.end
                    seg.end = cut_end - 1
                    seg_list.append(_Segment(start=cut_end, end=old_end, done=0))
                    pending.append(len(seg_list) - 1)
                    created += 1
                finally:
                    seg.write_lock.release()
            if created:
                logger.debug("tail split: added {} sub-segment(s)", created)
                cond.notify_all()

        workers = max(1, min(segment_count, len(pending) if pending else segment_count))
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ota-dl")
        try:
            for _ in range(workers):
                pool.submit(worker)
            while True:
                with cond:
                    done_all = all(s.done >= s.length for s in seg_list)
                    if errors or (done_all and not in_flight):
                        stop.set()
                        cond.notify_all()
                        break
                    if not pending and not in_flight:
                        remaining_bad = [i for i, s in enumerate(seg_list) if s.done < s.length]
                        if remaining_bad:
                            pending.extend(remaining_bad)
                            cond.notify_all()
                        else:
                            stop.set()
                            cond.notify_all()
                            break
                    elif not pending and len(in_flight) < workers:
                        split_tail_locked(workers - len(in_flight))
                time.sleep(0.05)
        finally:
            stop.set()
            with cond:
                cond.notify_all()
            pool.shutdown(wait=True)
            # Close handles only after all worker threads have exited.
            for fh in list(handles.values()):
                try:
                    fh.close()
                except OSError:
                    pass
            handles.clear()

        if errors:
            raise errors[0]
        missing = [seg for seg in seg_list if seg.done < seg.length]
        if missing:
            raise DownloadError("下载未完成：仍有未完成分段")
        save_state(force=True)
        with cond:
            emit(force=True)

    # ------------------------------------------------------------ single flow
    @staticmethod
    def _load_single_done(
        state_path: Path,
        part_path: Path,
        total: int | None,
        etag: str | None,
    ) -> int:
        # Cross-run single-stream resume is only enabled when total size is known.
        # Never infer progress from getsize(): parallel mode preallocates the full size.
        if total is None or total <= 0 or not state_path.exists() or not part_path.exists():
            return 0
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        if not isinstance(data, dict) or data.get("version") != 1 or data.get("mode") != "single":
            return 0
        if data.get("total_size") != total:
            return 0
        saved_etag = data.get("etag")
        if etag and saved_etag and saved_etag != etag:
            return 0
        done = data.get("done")
        if isinstance(done, bool) or not isinstance(done, int):
            return 0
        if done <= 0 or done >= total:
            return 0
        try:
            if part_path.stat().st_size < done:
                return 0
        except OSError:
            return 0
        return done

    @staticmethod
    def _save_single_state(state_path: Path, total: int | None, etag: str | None, done: int) -> None:
        payload = {
            "version": 1,
            "mode": "single",
            "total_size": total,
            "etag": etag,
            "done": done,
            "updated_at": utcnow().isoformat(timespec="seconds"),
        }
        tmp = state_path.with_name(state_path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, state_path)
        except OSError as exc:  # pragma: no cover - disk errors surface on write
            logger.warning("failed to persist single-stream state: {}", type(exc).__name__)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _download_single(
        self,
        *,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        total: int | None,
        re_resolve: ReResolveCallback | None,
        progress: ProgressCallback | None,
        state_path: Path | None = None,
        etag: str | None = None,
        controller: _RefreshController | None = None,
    ) -> tuple[int, bool]:
        """Single-connection download with contiguous byte tracking and resume.

        Returns ``(bytes_written, resumed_from_previous_offset)``.
        """
        state_path = state_path or part_path.with_name(part_path.name + ".json")
        ctrl = controller or _RefreshController(url, headers, self._sleep, self.settings.download.retries)
        max_failures = max(1, self.settings.download.retries)
        failures = 0

        offset = self._load_single_done(state_path, part_path, total, etag)
        resumed_from_previous = offset > 0
        if resumed_from_previous:
            self._check_space(part_path.parent, total or 0, offset)
            logger.info("resuming single stream {} at {} / {} bytes", part_path.name, offset, total)

        durable_done = offset
        while True:
            done = offset
            durable_done = offset
            done_at_start = offset
            current_url, current_headers, _ = ctrl.current()
            request_headers = dict(current_headers)
            if offset > 0:
                request_headers["Range"] = f"bytes={offset}-"
            try:
                with self._client.stream("GET", current_url, headers=request_headers, follow_redirects=True) as resp:
                    status = resp.status_code
                    if status in (401, 403, 410):
                        if re_resolve is None:
                            raise LinkExpiredError(
                                f"下载直链不可用（HTTP {status}）",
                                hint="进度已保留，重跑同一命令可继续断点续传。",
                            )
                        current_url, current_headers, _ = ctrl.refresh(
                            re_resolve=re_resolve,
                            reason=f"single-stream HTTP {status}",
                        )
                        continue
                    if status == 416:
                        if offset > 0:
                            logger.warning("single-stream offset {} rejected with 416; restarting from 0", offset)
                            offset = 0
                            self._remove(state_path)
                            continue
                        raise DownloadError("服务器返回 416（Range 不被接受）")
                    if status in (429, 500, 502, 503, 504):
                        failures += 1
                        if failures > max_failures:
                            raise DownloadError(f"CDN 连续返回 HTTP {status}，已放弃")
                        self._sleep(min(20.0, 1.5 ** failures + random.uniform(0.0, 0.4)))
                        continue
                    if status >= 400:
                        raise DownloadError(f"CDN 返回 HTTP {status}")

                    cr_start: int | None = None
                    cr_total: int | None = None
                    cr = resp.headers.get("content-range") or ""
                    m = re.match(r"\s*bytes\s+(\d+)-(\d+)/(\d+|\*)", cr, re.I)
                    if m:
                        cr_start = int(m.group(1))
                        if m.group(3).isdigit():
                            cr_total = int(m.group(3))

                    # Append ONLY when the server explicitly confirms our exact byte offset.
                    can_append = bool(
                        offset > 0
                        and status == 206
                        and cr_start == offset
                        and total is not None
                        and (cr_total is None or cr_total == total)
                    )
                    if can_append:
                        if cr_total is not None:
                            total = cr_total
                        write_mode = "r+b"
                    else:
                        if offset > 0 and status == 200:
                            logger.warning("server ignored single-stream Range (HTTP 200); restarting from byte 0")
                        offset = 0
                        write_mode = "wb"
                        cl = resp.headers.get("content-length")
                        if cl and cl.isdigit():
                            total = int(cl)
                        # Persist reset immediately so an interruption cannot resume from a stale offset.
                        self._save_single_state(state_path, total, etag, 0)
                        resumed_from_previous = False

                    started = time.monotonic()
                    initial_offset = offset
                    done_at_start = offset
                    done = offset
                    durable_done = 0 if write_mode == "wb" else offset
                    last_cb = 0.0
                    last_save = started
                    try:
                        with open(part_path, write_mode, buffering=0) as fh:
                            if write_mode == "r+b":
                                fh.seek(offset)
                                fh.truncate()  # drop any partial tail beyond recorded durable `done`
                                fh.flush()
                            for chunk in resp.iter_bytes(_IO_CHUNK):
                                if not chunk:
                                    continue
                                _write_all(fh, chunk)
                                done += len(chunk)
                                ctrl.note_bytes(len(chunk))
                                now = time.monotonic()
                                if now - last_save >= 1.0:
                                    # Flush file BEFORE recording `done` in JSON so JSON <= durable bytes.
                                    fh.flush()
                                    durable_done = done
                                    self._save_single_state(state_path, total, etag, done)
                                    last_save = now
                                if progress is not None and now - last_cb >= 0.2:
                                    last_cb = now
                                    try:
                                        speed = max(0.0, (done - initial_offset) / max(now - started, 1e-6))
                                        progress(done, total or max(done, 1), speed)
                                    except Exception:  # pragma: no cover
                                        pass
                            fh.flush()
                            durable_done = done
                    except BaseException:
                        # File handle is closed & flushed on scope exit; record actual written bytes.
                        durable_done = done
                        self._save_single_state(state_path, total, etag, done)
                        raise

                    self._save_single_state(state_path, total, etag, done)

                    if total is not None and done < total:
                        # Count only consecutive stalls with zero bytes transferred; partial
                        # progress on each connection must not accumulate into a fatal failure.
                        failures = 0 if done > done_at_start else failures + 1
                        if failures > max_failures:
                            raise DownloadError(f"下载数据流提前结束（已接收 {done} / {total} 字节）")
                        logger.warning("single stream ended early at {}/{} bytes; resuming remainder", done, total)
                        offset = done
                        self._sleep(min(20.0, 1.5 ** max(1, failures)))
                        continue

                    failures = 0
                    if progress is not None:
                        try:
                            progress(done, total or max(done, 1), 0.0)
                        except Exception:  # pragma: no cover
                            pass
                    return done, resumed_from_previous
            except httpx.TransportError as exc:
                made_progress = done > done_at_start
                failures = 0 if made_progress else failures + 1
                if failures > max_failures:
                    raise DownloadError(f"下载网络失败（{type(exc).__name__}）") from exc
                # File handle was flushed/closed by context manager on exception;
                # durable_done tracks exact bytes written to disk (never raw getsize of preallocated files).
                offset = durable_done if (total is not None and 0 < durable_done < total) else 0
                self._save_single_state(state_path, total, etag, offset)
                self._sleep(min(20.0, 1.5 ** max(1, failures) + random.uniform(0.0, 0.4)))
                continue
