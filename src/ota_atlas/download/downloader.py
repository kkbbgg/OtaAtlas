"""Segmented HTTP downloader with resume, automatic link re-resolution and verification."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx
from loguru import logger

from ..core.errors import (
    ChecksumMismatchError,
    DownloadError,
    InsufficientSpaceError,
    LinkExpiredError,
    OtaError,
    RangeNotSupportedError,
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

_IO_CHUNK = 256 * 1024


def filename_from_url(url: str) -> str | None:
    path = httpx.URL(url).path
    name = path.rsplit("/", 1)[-1]
    return name or None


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

    @property
    def length(self) -> int:
        return self.end - self.start + 1

    def to_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "done": self.done}


class Downloader:
    def __init__(
        self,
        settings: AppSettings,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        self._owns_client = client is None
        self._client = client or httpx.Client(
            follow_redirects=True,
            timeout=httpx.Timeout(20.0, connect=10.0),
            headers={"User-Agent": settings.http.user_agent},
            trust_env=True,
        )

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
                    segment_count=max(1, int(segments or dl.segments)),
                    chunk_size=max(64 * 1024, int(chunk_size or dl.chunk_size)),
                    max_attempts=max_attempts,
                    plan=plan,
                )
            except (DownloadError, ChecksumMismatchError, LinkExpiredError) as exc:
                last_error = exc
                if index < len(candidates) - 1:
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
    ) -> DownloadResult:
        safe_name = plan.filename
        part_path = dest_dir / f"{safe_name}.part"
        state_path = dest_dir / f"{safe_name}.part.json"
        started = time.monotonic()
        last_checksum_error: ChecksumMismatchError | None = None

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
            )
            verification = verify_file(part_path, md5=expected_md5, sha256=expected_sha256)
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
                existing = verify_file(candidate, md5=expected_md5, sha256=expected_sha256)
                if existing.ok is not False:
                    return self._existing_result(candidate, existing, plan, url)
                bad = candidate.with_suffix(candidate.suffix + ".bad")
                os.replace(candidate, bad)
                logger.warning("existing file failed checksum, moved to {}", bad.name)
                return None

            if has_expected:
                existing = verify_file(candidate, md5=expected_md5, sha256=expected_sha256)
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
                existing = verify_file(original_path, md5=expected_md5, sha256=expected_sha256)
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
                existing = verify_file(target, md5=expected_md5, sha256=expected_sha256)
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
    ) -> tuple[Path, bool, int | None]:
        probe, url, headers = self._probe_with_refresh(url, headers, re_resolve)
        total = probe.total_size
        if total is not None and total <= 0:
            raise DownloadError("下载地址返回了空文件", details={"host": url_for_log(url)})

        use_parallel = bool(probe.accept_ranges and total and total > chunk_size and segment_count > 1)
        if not use_parallel:
            self._remove(state_path)
            downloaded = self._download_single(
                url=url, headers=headers, part_path=part_path, total=total, re_resolve=re_resolve, progress=progress
            )
            return part_path, False, total or downloaded

        seg_list = self._load_state(state_path, probe, chunk_size)
        resumed = False
        if seg_list is None:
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
            )
        except RangeNotSupportedError:
            logger.warning("server ignored Range requests, falling back to single stream")
            self._remove(state_path)
            downloaded = self._download_single(
                url=url, headers=headers, part_path=part_path, total=total, re_resolve=re_resolve, progress=progress
            )
            return part_path, False, total or downloaded
        return part_path, resumed, total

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
                hint="更换下载目录（--output-dir）或清理 D 盘空间后重试。",
                details={"directory": str(directory), "free_bytes": free, "need_bytes": need},
            )

    @staticmethod
    def _remove(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------ probe
    def _probe(self, url: str, headers: dict[str, str]) -> _Probe:
        try:
            resp = self._client.head(url, headers=headers, follow_redirects=True)
        except httpx.TransportError as exc:
            raise DownloadError(f"探测下载地址失败（{type(exc).__name__}）") from exc

        length = resp.headers.get("content-length")
        if resp.status_code < 400 and length and length.isdigit():
            return _Probe(
                status=resp.status_code,
                url=str(resp.url),
                total_size=int(length),
                accept_ranges="bytes" in (resp.headers.get("accept-ranges") or "").lower(),
                etag=resp.headers.get("etag"),
                last_modified=resp.headers.get("last-modified"),
            )
        if resp.status_code >= 400 and resp.status_code not in (405, 501):
            return _Probe(resp.status_code, str(resp.url), None, False, None, None)

        # HEAD unsupported or no Content-Length: probe with a 1-byte ranged GET.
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
                elif (probe_resp.headers.get("content-length") or "").isdigit():
                    total = int(probe_resp.headers["content-length"])
                accept = status == 206 or "bytes" in (probe_resp.headers.get("accept-ranges") or "").lower()
                return _Probe(
                    status=status,
                    url=str(probe_resp.url),
                    total_size=total,
                    accept_ranges=accept,
                    etag=probe_resp.headers.get("etag"),
                    last_modified=probe_resp.headers.get("last-modified"),
                )
        except httpx.TransportError as exc:
            raise DownloadError(f"探测下载地址失败（{type(exc).__name__}）") from exc

    def _probe_with_refresh(
        self, url: str, headers: dict[str, str], re_resolve: ReResolveCallback | None
    ) -> tuple[_Probe, str, dict[str, str]]:
        refreshes = 0
        while True:
            probe = self._probe(url, headers)
            if probe.status in (401, 403, 410):
                if re_resolve is not None and refreshes < 2:
                    refreshes += 1
                    logger.info("download link rejected (HTTP {}), re-resolving ({}/2)", probe.status, refreshes)
                    refreshed = re_resolve()
                    url = refreshed.url
                    headers = {**headers, **(refreshed.required_headers or {})}
                    continue
                raise LinkExpiredError(
                    f"下载直链不可用（HTTP {probe.status}）",
                    hint="直链可能已过期；请重新执行解析，或使用 downloadCheck 原始链接以便自动重解析。",
                    details={"host": url_for_log(url)},
                )
            if probe.status >= 400:
                raise DownloadError(
                    f"无法访问下载地址（HTTP {probe.status}）",
                    details={"host": url_for_log(url)},
                )
            return probe, url, headers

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
    ) -> None:
        lock = threading.Lock()
        refresh_lock = threading.Lock()
        stop = threading.Event()
        errors: list[BaseException] = []
        url_holder: dict = {"url": url, "headers": dict(headers), "generation": 0, "refreshes": 0}
        counters = {
            "done": sum(s.done for s in seg_list),
            "initial": sum(s.done for s in seg_list),
            "started": time.monotonic(),
            "last_cb": 0.0,
            "last_save": 0.0,
        }
        max_failures = max(1, self.settings.download.retries)

        def emit(force: bool = False) -> None:
            if progress is None:
                return
            now = time.monotonic()
            if not force and now - counters["last_cb"] < 0.2:
                return
            counters["last_cb"] = now
            elapsed = max(now - counters["started"], 1e-6)
            speed = max(0.0, (counters["done"] - counters["initial"]) / elapsed)
            try:
                progress(counters["done"], total, speed)
            except Exception:  # pragma: no cover - UI callbacks must never break downloads
                pass

        def save_state(force: bool = False) -> None:
            now = time.monotonic()
            if not force and now - counters["last_save"] < 1.0:
                return
            counters["last_save"] = now
            payload = {
                "version": 1,
                "total_size": total,
                "etag": probe.etag,
                "chunk_size": chunk_size,
                "segments": [seg.to_dict() for seg in seg_list],
                "updated_at": utcnow().isoformat(timespec="seconds"),
            }
            tmp = state_path.with_name(state_path.name + ".tmp")
            try:
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(tmp, state_path)
            except OSError as exc:  # pragma: no cover - disk errors surface later
                logger.warning("failed to persist resume state: {}", type(exc).__name__)

        def refresh_url(generation_seen: int) -> None:
            with refresh_lock:
                if url_holder["generation"] != generation_seen:
                    return
                if re_resolve is None:
                    raise LinkExpiredError("下载直链已过期，且当前任务没有可用的重新解析来源")
                if url_holder["refreshes"] >= 2:
                    raise LinkExpiredError("直链多次重新解析后仍被拒绝，已停止下载")
                logger.info("segment hit an expired link, re-resolving")
                refreshed = re_resolve()
                url_holder["url"] = refreshed.url
                url_holder["headers"] = {**headers, **(refreshed.required_headers or {})}
                url_holder["generation"] += 1
                url_holder["refreshes"] += 1

        def worker(index: int) -> None:
            seg = seg_list[index]
            failures = 0
            while seg.done < seg.length:
                if stop.is_set():
                    return
                with lock:
                    current_url = url_holder["url"]
                    current_headers = dict(url_holder["headers"])
                    generation = url_holder["generation"]
                offset = seg.start + seg.done
                request_headers = {**current_headers, "Range": f"bytes={offset}-{seg.end}"}
                try:
                    with self._client.stream("GET", current_url, headers=request_headers, follow_redirects=True) as resp:
                        status = resp.status_code
                        if status in (401, 403, 410):
                            refresh_url(generation)
                            continue
                        if status == 416:
                            raise DownloadError("服务器返回 416（Range 不被接受）", details={"offset": offset})
                        if status in (429, 500, 502, 503, 504):
                            failures += 1
                            if failures > max_failures:
                                raise DownloadError(f"CDN 连续返回 HTTP {status}，已放弃")
                            self._sleep(min(20.0, 1.5 ** failures + random.uniform(0.0, 0.4)))
                            continue
                        if status >= 400:
                            raise DownloadError(f"CDN 返回 HTTP {status}")
                        if status == 200 and (offset > 0 or seg.start > 0 or len(seg_list) > 1):
                            raise RangeNotSupportedError("CDN 未按 Range 返回分段内容")
                        if status not in (200, 206):
                            raise DownloadError(f"CDN 返回了意外的状态码 {status}")

                        with open(part_path, "r+b") as fh:
                            fh.seek(offset)
                            for chunk in resp.iter_bytes(_IO_CHUNK):
                                if stop.is_set():
                                    return
                                remaining = seg.length - seg.done
                                if remaining <= 0:
                                    break
                                if len(chunk) > remaining:
                                    chunk = chunk[:remaining]
                                if not chunk:
                                    continue
                                fh.write(chunk)
                                with lock:
                                    seg.done += len(chunk)
                                    counters["done"] += len(chunk)
                                    emit()
                                    save_state()
                                if seg.done >= seg.length:
                                    break
                            fh.flush()
                    failures = 0
                except RangeNotSupportedError as exc:
                    with lock:
                        errors.append(exc)
                    stop.set()
                    return
                except httpx.TransportError as exc:
                    failures += 1
                    if failures > max_failures:
                        with lock:
                            errors.append(DownloadError(f"分段下载网络失败（{type(exc).__name__}）"))
                        stop.set()
                        return
                    self._sleep(min(20.0, 1.5 ** failures + random.uniform(0.0, 0.4)))
                    continue
                except OtaError as exc:
                    with lock:
                        errors.append(exc)
                    stop.set()
                    return
                except OSError as exc:
                    with lock:
                        errors.append(DownloadError(f"写入下载文件失败：{type(exc).__name__}: {exc}"))
                    stop.set()
                    return
                except Exception as exc:  # pragma: no cover - defensive
                    with lock:
                        errors.append(DownloadError(f"分段下载异常：{type(exc).__name__}: {exc}"))
                    stop.set()
                    return

        workers = min(segment_count, len(seg_list))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ota-dl") as pool:
            futures = [pool.submit(worker, i) for i in range(len(seg_list))]
            for future in futures:
                future.result()

        if errors:
            raise errors[0]
        if stop.is_set():
            raise DownloadError("下载被中止")
        missing = [seg for seg in seg_list if seg.done < seg.length]
        if missing:
            raise DownloadError("下载未完成：仍有未完成分段")
        with lock:
            save_state(force=True)
            emit(force=True)

    # ------------------------------------------------------------ single flow
    def _download_single(
        self,
        *,
        url: str,
        headers: dict[str, str],
        part_path: Path,
        total: int | None,
        re_resolve: ReResolveCallback | None,
        progress: ProgressCallback | None,
    ) -> int:
        max_failures = max(1, self.settings.download.retries)
        failures = 0
        refreshes = 0
        current_url = url
        current_headers = dict(headers)
        while True:
            try:
                with self._client.stream("GET", current_url, headers=current_headers, follow_redirects=True) as resp:
                    status = resp.status_code
                    if status in (401, 403, 410) and re_resolve is not None and refreshes < 2:
                        refreshes += 1
                        refreshed = re_resolve()
                        current_url = refreshed.url
                        current_headers = {**headers, **(refreshed.required_headers or {})}
                        continue
                    if status in (401, 403, 410):
                        raise LinkExpiredError(f"下载直链不可用（HTTP {status}）")
                    if status in (429, 500, 502, 503, 504):
                        failures += 1
                        if failures > max_failures:
                            raise DownloadError(f"CDN 连续返回 HTTP {status}，已放弃")
                        self._sleep(min(20.0, 1.5 ** failures))
                        continue
                    if status >= 400:
                        raise DownloadError(f"CDN 返回 HTTP {status}")
                    length = resp.headers.get("content-length")
                    if length and length.isdigit():
                        total = int(length)
                    started = time.monotonic()
                    done = 0
                    last_cb = 0.0
                    with open(part_path, "wb") as fh:
                        for chunk in resp.iter_bytes(_IO_CHUNK):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            done += len(chunk)
                            if progress is not None:
                                now = time.monotonic()
                                if now - last_cb >= 0.2:
                                    last_cb = now
                                    try:
                                        progress(done, total or done, done / max(now - started, 1e-6))
                                    except Exception:  # pragma: no cover
                                        pass
                    if progress is not None:
                        try:
                            progress(done, total or done, 0.0)
                        except Exception:  # pragma: no cover
                            pass
                    return done
            except httpx.TransportError as exc:
                failures += 1
                if failures > max_failures:
                    raise DownloadError(f"下载网络失败（{type(exc).__name__}）") from exc
                self._sleep(min(20.0, 1.5 ** failures))
                continue
