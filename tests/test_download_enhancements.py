"""Tests for downloader performance, resume, proxy, and on-demand hash enhancements."""

from __future__ import annotations

import builtins
import hashlib
import json
import re
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ota_atlas.cli import main as cli_mod
from ota_atlas.core.errors import DownloadError, LinkExpiredError, UpstreamError
from ota_atlas.core.models import DownloadResult, ResolvedLink, utcnow
from ota_atlas.core.naming import plan_original
from ota_atlas.download import verify as verify_mod
from ota_atlas.download.downloader import (
    MAX_CHUNK_SIZE,
    MIN_CHUNK_SIZE,
    Downloader,
    normalize_proxy_url,
)
from ota_atlas.download.verify import hash_file, verify_file

runner = CliRunner()


def make_bytes(size: int) -> bytes:
    return bytes((i * 31 + 7) % 256 for i in range(size))


def parse_range(header: str | None) -> tuple[int, int | None] | None:
    if not header:
        return None
    h = header.strip()
    if not h.startswith("bytes="):
        return None
    spec = h[6:].split(",", 1)[0]
    if "-" not in spec:
        return None
    a, b = spec.split("-", 1)
    start = int(a)
    end = int(b) if b.strip() else None
    return start, end


def make_range_response(payload: bytes, rng: tuple[int, int | None] | None, etag: str = "etag-1") -> httpx.Response:
    total = len(payload)
    if rng is None:
        return httpx.Response(
            200,
            headers={"content-length": str(total), "etag": etag},
            content=payload,
        )
    start, end = rng
    end = total - 1 if end is None else min(end, total - 1)
    if start >= total or start > end:
        return httpx.Response(416, headers={"content-range": f"bytes */{total}"}, content=b"")
    chunk = payload[start : end + 1]
    return httpx.Response(
        206,
        headers={
            "content-range": f"bytes {start}-{end}/{total}",
            "content-length": str(len(chunk)),
            "etag": etag,
            "accept-ranges": "bytes",
        },
        content=chunk,
    )


# ---------------------------------------------------------------- re-resolution


def test_re_resolve_unlimited_while_data_flows(settings, tmp_path):
    payload = make_bytes(1024 * 1024)  # 1 MiB
    settings.download.retries = 3
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        token = int(host.split("-")[1].split(".")[0]) if host.startswith("cdn-") else 0
        rng = parse_range(request.headers.get("range"))
        start = rng[0] if rng else 0
        # Each link expires once it has served 64 KiB (forces frequent re-resolution).
        if request.method == "GET" and start >= (token + 1) * 64 * 1024:
            return httpx.Response(403, text="expired")
        if request.method == "HEAD":
            if token > 0:
                # Old tokens already marked used? Keep HEAD valid so flow reaches GET.
                pass
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        # GET: limit response to at most 64 KiB from current offset, after which next request hits 403.
        end = min(len(payload) - 1, start + 64 * 1024 - 1, (token + 1) * 64 * 1024 - 1)
        return make_range_response(payload, (start, end))

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport, follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)

    def re_resolve() -> ResolvedLink:
        calls.append("r")
        idx = len(calls)
        return ResolvedLink(
            url=f"https://cdn-{idx}.example.test/fw.zip",
            source_link="https://cdn-0.example.test/fw.zip",
            resolved_at=utcnow(),
        )

    result = dl.download(
        url="https://cdn-0.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=2,
        chunk_size=64 * 1024,
        re_resolve=re_resolve,
    )
    client.close()
    assert result.bytes_downloaded == len(payload)
    assert (tmp_path / "out" / "fw.zip").read_bytes() == payload
    assert len(calls) > 2  # well beyond the legacy 2-refresh hard cap


def test_re_resolve_aborts_after_consecutive_stalls(settings, tmp_path):
    payload = make_bytes(128 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "bad.example.test":
            return httpx.Response(403, text="always denied")
        return httpx.Response(200, headers={"content-length": str(len(payload))}, content=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    calls = []

    def re_resolve() -> ResolvedLink:
        calls.append(1)
        return ResolvedLink(url="https://bad.example.test/fw.zip", source_link="x", resolved_at=utcnow())

    with pytest.raises(LinkExpiredError):
        dl.download(
            url="https://bad.example.test/fw.zip",
            filename="fw.zip",
            dest_dir=tmp_path / "out",
            segments=1,
            re_resolve=re_resolve,
        )
    client.close()
    assert 1 <= len(calls) <= 6  # bounded: never loops forever


def test_parallel_single_flight_refresh(settings, tmp_path):
    payload = make_bytes(512 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "old.example.test" and request.method == "GET":
            time.sleep(0.03)  # widen the race window so all workers hit 403 concurrently
            return httpx.Response(403, text="expired")
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        return make_range_response(payload, parse_range(request.headers.get("range")))

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    calls = []
    calls_lock = threading.Lock()

    def re_resolve() -> ResolvedLink:
        with calls_lock:
            calls.append(1)
        time.sleep(0.05)
        return ResolvedLink(url="https://new.example.test/fw.zip", source_link="x", resolved_at=utcnow())

    result = dl.download(
        url="https://old.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=8,
        chunk_size=64 * 1024,
        re_resolve=re_resolve,
    )
    client.close()
    assert len(calls) == 1  # single-flight merged all concurrent 403s
    assert Path(result.path).read_bytes() == payload


# --------------------------------------------------------------------- probe / range


def test_head_without_accept_ranges_probes_get_range_and_uses_parallel(settings, tmp_path):
    payload = make_bytes(300 * 1024)
    requested_ranges: list[tuple[int, int | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            # Deliberately omit Accept-Ranges on HEAD!
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1"})
        rng = parse_range(request.headers.get("range"))
        if rng is not None:
            requested_ranges.append(rng)
        return make_range_response(payload, rng)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        dest_dir=tmp_path / "out",
        segments=4,
        chunk_size=64 * 1024,
    )
    client.close()
    assert result.verified is True
    assert Path(result.path).read_bytes() == payload
    non_probe_ranges = [r for r in requested_ranges if r != (0, 0)]
    assert len(non_probe_ranges) >= 4
    assert (0, None) not in requested_ranges  # never fell back to un-ranged full GET


def test_head_without_accept_ranges_and_get_200_uses_single(settings, tmp_path):
    payload = make_bytes(200 * 1024)
    statuses: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload))})
        return httpx.Response(200, headers={"content-length": str(len(payload))}, content=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=4,
        chunk_size=64 * 1024,
        status_cb=statuses.append,
    )
    client.close()
    assert Path(result.path).read_bytes() == payload
    assert any("不支持 Range" in s for s in statuses)


# ---------------------------------------------------------------- single-stream resume


class _DropStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes], exc_after: bool = True) -> None:
        self._chunks = chunks
        self._exc_after = exc_after

    def __iter__(self):
        for c in self._chunks:
            yield c
        if self._exc_after:
            raise httpx.ReadError("simulated connection reset mid-stream")


def test_single_stream_resumes_after_mid_stream_network_drop(settings, tmp_path):
    payload = make_bytes(1024 * 1024)
    requests_seen: list[str | None] = []
    first = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        rng_hdr = request.headers.get("range")
        requests_seen.append(rng_hdr)
        rng = parse_range(rng_hdr)
        if not first["done"] and rng is None:
            first["done"] = True
            # Deliver > 256 KiB so client writes a real prefix before connection drops.
            cut = 300 * 1024
            return httpx.Response(
                200,
                headers={"content-length": str(len(payload))},
                stream=_DropStream([payload[:cut]]),
            )
        return make_range_response(payload, rng)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    settings.download.retries = 3
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=tmp_path / "out",
        segments=1,
    )
    client.close()
    assert result.verified is True
    assert Path(result.path).read_bytes() == payload
    assert requests_seen[0] is None
    retried_offsets = []
    for r in requests_seen[1:]:
        if r and r.startswith("bytes="):
            retried_offsets.append(int(r[len("bytes=") :].split("-", 1)[0]))
    # Client resumes from the exact bytes it durably wrote (one or more 256 KiB chunks), not byte 0.
    assert any(0 < off <= 300 * 1024 for off in retried_offsets), f"seen requests: {requests_seen}"


def test_single_stream_resumes_when_stream_ends_early_without_exception(settings, tmp_path):
    payload = make_bytes(600 * 1024)
    seen_ranges: list[str | None] = []
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1"})
        rng_hdr = request.headers.get("range")
        seen_ranges.append(rng_hdr)
        rng = parse_range(rng_hdr)
        attempts["n"] += 1
        if attempts["n"] <= 2:
            start = rng[0] if rng else 0
            partial = payload[start : start + 300 * 1024]
            # Normal EOF (no exception) but shorter than Content-Range remainder!
            return httpx.Response(
                206,
                headers={
                    "content-range": f"bytes {start}-{len(payload) - 1}/{len(payload)}",
                    "content-length": str(len(payload) - start),
                },
                content=partial,
            )
        return make_range_response(payload, rng)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    settings.download.retries = 3
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=1,
    )
    client.close()
    assert Path(result.path).read_bytes() == payload
    assert attempts["n"] == 3
    dl_ranges = [r for r in seen_ranges if r != "bytes=0-0"]  # exclude the probe's 1-byte range GET
    assert dl_ranges == [None, f"bytes={300 * 1024}-"]


def test_re_resolve_callback_transient_errors_are_retried(settings, tmp_path):
    payload = make_bytes(128 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "old.example.test":
            return httpx.Response(403, text="expired")
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        return make_range_response(payload, parse_range(request.headers.get("range")))

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    calls = {"n": 0}

    def flaky_re_resolve() -> ResolvedLink:
        calls["n"] += 1
        if calls["n"] == 1:
            raise UpstreamError("community index 503 temporarily")
        return ResolvedLink(url="https://new.example.test/fw.zip", source_link="x", resolved_at=utcnow())

    result = dl.download(
        url="https://old.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=1,
        re_resolve=flaky_re_resolve,
    )
    client.close()
    assert calls["n"] == 2
    assert Path(result.path).read_bytes() == payload


def test_single_stream_cross_run_resume_truncates_stale_tail(settings, tmp_path):
    payload = make_bytes(512 * 1024)
    done_offset = 100 * 1024
    out = tmp_path / "out"
    out.mkdir()
    (out / "fw.zip.part").write_bytes(payload[:done_offset] + b"GARBAGE_TAIL_BYTES")
    (out / "fw.zip.part.json").write_text(
        json.dumps({"version": 1, "mode": "single", "total_size": len(payload), "etag": "e1", "done": done_offset}),
        encoding="utf-8",
    )
    ranges: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        rng_hdr = request.headers.get("range")
        ranges.append(rng_hdr)
        return make_range_response(payload, parse_range(rng_hdr))

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=out,
        segments=1,
    )
    client.close()
    assert ranges[0] == f"bytes={done_offset}-"
    assert result.resumed is True
    assert Path(result.path).read_bytes() == payload


def test_single_stream_ignores_parallel_preallocated_size(settings, tmp_path):
    # Regression guard: parallel mode truncates .part to full file size with holes.
    # Single flow must NEVER mistake that preallocated size for downloaded progress.
    payload = make_bytes(200 * 1024)
    out = tmp_path / "out"
    out.mkdir()
    (out / "fw.zip.part").write_bytes(b"\x00" * len(payload))  # full size, all zeros!
    (out / "fw.zip.part.json").write_text(
        json.dumps(
            {
                "version": 1,
                "total_size": len(payload),
                "etag": "e1",
                "chunk_size": 64 * 1024,
                "segments": [{"start": 0, "end": len(payload) - 1, "done": 50 * 1024}],
            }
        ),
        encoding="utf-8",
    )
    ranges: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1"})
        rng_hdr = request.headers.get("range")
        ranges.append(rng_hdr)
        # Server does NOT support Range (returns 200 full body).
        return httpx.Response(200, headers={"content-length": str(len(payload))}, content=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=out,
        segments=1,
    )
    client.close()
    assert Path(result.path).read_bytes() == payload
    assert result.bytes_downloaded == len(payload)


def test_single_stream_resume_server_returns_200_rewrites_cleanly(settings, tmp_path):
    payload = make_bytes(300 * 1024)
    done_offset = 60 * 1024
    out = tmp_path / "out"
    out.mkdir()
    (out / "fw.zip.part").write_bytes(payload[:done_offset])
    (out / "fw.zip.part.json").write_text(
        json.dumps({"version": 1, "mode": "single", "total_size": len(payload), "etag": "e1", "done": done_offset}),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1"})
        # Server ignores Range and sends 200 full body.
        return httpx.Response(200, headers={"content-length": str(len(payload))}, content=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=out,
        segments=1,
    )
    client.close()
    assert Path(result.path).stat().st_size == len(payload)
    assert Path(result.path).read_bytes() == payload


def test_parallel_to_single_fallback_does_not_treat_preallocation_as_done(settings, tmp_path):
    payload = make_bytes(256 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            # Claim Range support on HEAD, ignore it on real GET.
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        # Any GET returns 200 full payload (ignores Range).
        return httpx.Response(200, headers={"content-length": str(len(payload))}, content=payload)

    # Keep 1-byte probe working? probe sees accept_ranges on HEAD, but our new probe skips GET verify
    # when HEAD already says accept-ranges -> parallel starts and gets 200 on non-zero segments -> fallback.
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=4,
        chunk_size=64 * 1024,
    )
    client.close()
    assert Path(result.path).read_bytes() == payload
    assert result.bytes_downloaded == len(payload)


# ------------------------------------------------------------ parallel improvements


class _SlowChunksStream(httpx.SyncByteStream):
    def __init__(self, data: bytes, delay: float = 0.01, step: int = 8192) -> None:
        self._data = data
        self._delay = delay
        self._step = step

    def __iter__(self):
        for i in range(0, len(self._data), self._step):
            time.sleep(self._delay)
            yield self._data[i : i + self._step]


def test_tail_splitting_balances_slow_segment(settings, tmp_path):
    payload = make_bytes(1024 * 1024)  # 4 initial segments of 256 KiB with 4 workers
    all_ranges: list[tuple[int, int | None]] = []
    lock = threading.Lock()
    last_seg_start = 3 * 256 * 1024
    last_seg_end = len(payload) - 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        rng = parse_range(request.headers.get("range"))
        start, end = rng if rng else (0, last_seg_end)
        assert end is not None
        if (start, end) != (0, 0):
            with lock:
                all_ranges.append((start, end))
        # Only the original last segment (start == last_seg_start AND original end) is slow;
        # sub-segments created by tail splitting respond instantly!
        if start == last_seg_start and end == last_seg_end:
            return httpx.Response(
                206,
                headers={"content-range": f"bytes {start}-{end}/{len(payload)}"},
                stream=_SlowChunksStream(payload[start : end + 1], delay=0.01, step=8192),
            )
        return make_range_response(payload, (start, end))

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        dest_dir=tmp_path / "out",
        segments=4,
        chunk_size=256 * 1024,
    )
    client.close()
    assert Path(result.path).read_bytes() == payload
    assert result.verified is True
    # Tail splitting must have spawned new sub-range requests starting inside the last segment
    # (offset between last_seg_start and last_seg_end).
    sub_starts = {s for s, _ in all_ranges if last_seg_start < s < last_seg_end}
    assert sub_starts, f"expected dynamic tail splits into last segment, got ranges {all_ranges}"


def test_parallel_reuses_file_handles(settings, tmp_path, monkeypatch):
    payload = make_bytes(512 * 1024)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        if req.method == "HEAD"
        else make_range_response(payload, parse_range(req.headers.get("range")))
    )
    client = httpx.Client(transport=transport, follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)

    real_open = builtins.open
    part_open_count = {"n": 0}
    lock = threading.Lock()

    def counting_open(file, mode="r", *args, **kwargs):
        if str(file).endswith(".part") and mode == "r+b":
            with lock:
                part_open_count["n"] += 1
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=4,
        chunk_size=64 * 1024,  # 8 segments over 4 workers
    )
    client.close()
    assert Path(result.path).read_bytes() == payload
    # Pre-allocation open (1) + at most 1 handle per worker thread (4) = <= 5 opens (not 8+).
    assert part_open_count["n"] <= 5


def test_chunk_size_change_warns_and_restarts(settings, tmp_path):
    payload = make_bytes(512 * 1024)
    out = tmp_path / "out"
    out.mkdir()
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        if req.method == "HEAD"
        else make_range_response(payload, parse_range(req.headers.get("range")))
    )
    client = httpx.Client(transport=transport, follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)

    # First run with 128 KiB chunks; interrupt simulated by pre-seeding state for chunk_size 128K.
    (out / "fw.zip.part").write_bytes(payload)
    segs = []
    start = 0
    while start < len(payload):
        end = min(len(payload) - 1, start + 128 * 1024 - 1)
        segs.append({"start": start, "end": end, "done": end - start + 1})
        start = end + 1
    (out / "fw.zip.part.json").write_text(
        json.dumps({"version": 1, "total_size": len(payload), "etag": "e1", "chunk_size": 128 * 1024, "segments": segs}),
        encoding="utf-8",
    )
    warnings: list[str] = []
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=out,
        segments=4,
        chunk_size=64 * 1024,  # changed chunk size
        status_cb=warnings.append,
    )
    client.close()
    assert Path(result.path).read_bytes() == payload
    assert result.resumed is False
    assert any("分块大小" in w and "作废" in w for w in warnings)


def test_segments_change_keeps_resume_compatible(settings, tmp_path):
    payload = make_bytes(256 * 1024)
    chunk = 64 * 1024
    out = tmp_path / "out"
    out.mkdir()
    # Half of first segment already done.
    part = bytearray(len(payload))
    part[: 20 * 1024] = payload[: 20 * 1024]
    (out / "fw.zip.part").write_bytes(part)
    segs = [
        {"start": i * chunk, "end": min(len(payload) - 1, (i + 1) * chunk - 1), "done": (20 * 1024 if i == 0 else 0)}
        for i in range(len(payload) // chunk)
    ]
    (out / "fw.zip.part.json").write_text(
        json.dumps({"version": 1, "total_size": len(payload), "etag": "e1", "chunk_size": chunk, "segments": segs}),
        encoding="utf-8",
    )
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        if req.method == "HEAD"
        else make_range_response(payload, parse_range(req.headers.get("range")))
    )
    client = httpx.Client(transport=transport, follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    warnings: list[str] = []
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=out,
        segments=8,  # changed segments (not chunk_size)
        chunk_size=chunk,
        status_cb=warnings.append,
    )
    client.close()
    assert result.resumed is True
    assert Path(result.path).read_bytes() == payload
    assert not any("作废" in w for w in warnings)


# ------------------------------------------------------------------- on-demand hashing


def test_verify_on_demand_only_hashes_requested_algos(settings, tmp_path, monkeypatch):
    payload = make_bytes(200 * 1024)
    calls: list[tuple[str, ...]] = []
    real_hash_file = verify_mod.hash_file

    def spy_hash_file(path, algos=("md5", "sha256"), chunk_size=verify_mod.DEFAULT_CHUNK, progress=None):
        calls.append(tuple(algos))
        return real_hash_file(path, algos=algos, chunk_size=chunk_size, progress=progress)

    monkeypatch.setattr(verify_mod, "hash_file", spy_hash_file)

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        if req.method == "HEAD"
        else make_range_response(payload, parse_range(req.headers.get("range")))
    )
    client = httpx.Client(transport=transport, follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)

    # 1. Only MD5 expected -> only MD5 computed.
    r1 = dl.download(
        url="https://cdn.example.test/a.zip",
        filename="a.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=tmp_path / "out1",
        segments=2,
        chunk_size=64 * 1024,
    )
    assert r1.verified is True and r1.md5 == hashlib.md5(payload).hexdigest() and r1.sha256 is None
    assert calls == [("md5",)]

    # 2. No expected hash and compute_hash=False -> hash_file never called.
    calls.clear()
    r2 = dl.download(
        url="https://cdn.example.test/b.zip",
        filename="b.zip",
        dest_dir=tmp_path / "out2",
        segments=2,
        chunk_size=64 * 1024,
    )
    assert calls == []
    assert r2.md5 is None and r2.sha256 is None and r2.verified is None
    assert Path(r2.path).read_bytes() == payload

    # 3. compute_hash=True with no expected hash -> computes both, verified is None.
    calls.clear()
    r3 = dl.download(
        url="https://cdn.example.test/c.zip",
        filename="c.zip",
        dest_dir=tmp_path / "out3",
        segments=2,
        chunk_size=64 * 1024,
        compute_hash=True,
    )
    assert calls == [("md5", "sha256")]
    assert r3.md5 == hashlib.md5(payload).hexdigest()
    assert r3.sha256 == hashlib.sha256(payload).hexdigest()
    assert r3.verified is None

    # 4. Standalone verify_file default keeps computing both for `ota verify`.
    assert verify_file(r3.path).md5 and verify_file(r3.path).sha256
    client.close()


def test_hash_file_progress_callback(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(make_bytes(3 * 1024 * 1024))
    seen: list[tuple[int, int]] = []
    res = hash_file(p, algos=("sha256",), progress=lambda done, total: seen.append((done, total)))
    assert seen[-1] == (p.stat().st_size, p.stat().st_size)
    assert all(seen[i][0] <= seen[i + 1][0] for i in range(len(seen) - 1))
    assert list(res.keys()) == ["sha256"]


# -------------------------------------------------------------------- proxy / HTTP client


def test_downloader_client_uses_configured_timeouts_and_pool_limits(settings, monkeypatch):
    limits_seen: list[int | None] = []
    real_limits = httpx.Limits

    def spy_limits(*, max_connections=None, max_keepalive_connections=None, keepalive_expiry=None, **kw):
        limits_seen.append(max_connections)
        return real_limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
        )

    monkeypatch.setattr(httpx, "Limits", spy_limits)
    settings.http.timeout_connect = 7.5
    settings.http.timeout_read = 33.0
    settings.download.segments = 4
    dl = Downloader(settings)
    try:
        assert dl._client.timeout.connect == 7.5
        assert dl._client.timeout.read == 33.0
        assert limits_seen and limits_seen[0] >= 100
        dl.configure_proxy(trust_env=False, max_workers=150)
        assert limits_seen[-1] >= 150
        assert "直连" in dl.describe_proxy_path("https://example.test/a.zip")
    finally:
        dl.close()


def test_proxy_description_and_redaction(settings, monkeypatch):
    dl = Downloader(settings)
    try:
        dl.configure_proxy(trust_env=False)
        assert "直连" in dl.describe_proxy_path("https://example.test/a.zip")

        dl.configure_proxy(trust_env=True)
        monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": "http://user:secretpass@127.0.0.1:7890", "https": "http://user:secretpass@127.0.0.1:7890"})
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
        label = dl.describe_proxy_path("http://cdn.example.test/a.zip")
        assert "127.0.0.1:7890" in label and "全局模式" in label
        assert "secretpass" not in label and "user" not in label

        dl.configure_proxy(proxy="http://user:pass@127.0.0.1:7891")
        label2 = dl.describe_proxy_path("http://cdn.example.test/a.zip")
        assert "http://127.0.0.1:7891" in label2 and "pass" not in label2
    finally:
        dl.close()


def test_normalize_proxy_url_validation():
    assert normalize_proxy_url("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert normalize_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert normalize_proxy_url(None) is None
    with pytest.raises(ValueError):
        normalize_proxy_url("http://")
    with pytest.raises(ValueError):
        normalize_proxy_url("ftp://127.0.0.1:21")


# -------------------------------------------------------------------------- CLI layer


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("65536", 65536),
        ("64K", 64 * 1024),
        ("8M", 8 * 1024 * 1024),
        ("16MiB", 16 * 1024 * 1024),
        ("256M", 256 * 1024 * 1024),
    ],
)
def test_parse_chunk_size_valid(raw, expected):
    assert cli_mod._parse_chunk_size(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "32K", "512M", "1G", "1T", "-1M", "0"])
def test_parse_chunk_size_invalid(raw):
    with pytest.raises(ValueError):
        cli_mod._parse_chunk_size(raw)


def test_chunk_size_range_bounds():
    assert cli_mod._parse_chunk_size(str(MIN_CHUNK_SIZE)) == MIN_CHUNK_SIZE
    assert cli_mod._parse_chunk_size(str(MAX_CHUNK_SIZE)) == MAX_CHUNK_SIZE


def _build_fake_rt(tmp_path: Path, *, verify_cfg: bool = True, pkg_md5: str | None = None) -> SimpleNamespace:
    payload = make_bytes(64 * 1024)
    link = ResolvedLink(
        url="https://cdn.example.test/fw.zip",
        source_link="https://cdn.example.test/fw.zip",
        resolved_at=utcnow(),
        size_bytes=len(payload),
        required_headers={},
    )

    class _Resolver:
        def resolve_text(self, text: str):
            return SimpleNamespace(resolved=link, brand="oneplus")

        def resolve_package(self, pkg):
            return SimpleNamespace(resolved=link)

    pkg = SimpleNamespace(
        md5=pkg_md5,
        sha256=None,
        filename="pkg.zip",
        mirror_urls=[],
        brand="xiaomi",
        model_code="PJX110",
        region="CN",
        ota_version="1.0",
    )
    store = SimpleNamespace(add_history=lambda **kw: None)
    settings = SimpleNamespace(
        download=SimpleNamespace(verify=verify_cfg, chunk_size=8 * 1024 * 1024, retries=3, segments=4),
        downloads_path=tmp_path / "dl",
    )
    return SimpleNamespace(
        resolver=_Resolver(),
        query=SimpleNamespace(last_package=lambda pid: pkg),
        naming=SimpleNamespace(
            plan_original=lambda fn: plan_original(fn),
            plan_for_link=lambda resolved, source_link=None, re_resolve=None: plan_original("fw.zip"),
            plan_for_package=lambda p: plan_original("pkg.zip"),
        ),
        settings=settings,
        store=store,
        close=lambda: None,
    )


def test_cli_download_parameter_validation_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path / "home"))
    cases = [
        ["download", "https://example.test/a.zip", "--skip-verify", "--md5", "0" * 32],
        ["download", "https://example.test/a.zip", "--no-proxy", "--proxy", "http://127.0.0.1:7890"],
        ["download", "https://example.test/a.zip", "--chunk-size", "abc"],
        ["download", "https://example.test/a.zip", "--chunk-size", "512M"],
        ["download", "https://example.test/a.zip", "--proxy", "http://"],
        ["download", "https://example.test/a.zip", "--segments", "0"],
        ["download", "https://example.test/a.zip", "--segments", "-3"],
        ["download", "https://example.test/a.zip", "--segments", "9999"],
    ]
    for args in cases:
        res = runner.invoke(cli_mod.app, args)
        assert res.exit_code == 2, f"{args} -> {res.exit_code}: {res.output}"


def test_cli_skip_verify_with_hash_reports_no_compare_but_shows_hashes(tmp_path, monkeypatch):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path / "home"))
    expected_md5 = hashlib.md5(b"ota-atlas-hash-demo").hexdigest()

    class FakeDL:
        def __init__(self, settings):
            pass

        def configure_proxy(self, **kw):
            pass

        def describe_proxy_path(self, url=None):
            return "直连"

        def download(self, **kwargs):
            assert kwargs["expected_md5"] is None
            assert kwargs["compute_hash"] is True
            return DownloadResult(
                path=str(kwargs["dest_dir"] / "fw.zip"),
                filename="fw.zip",
                bytes_downloaded=123,
                total_bytes=123,
                md5=expected_md5,
                sha256="b" * 64,
                verified=None,
                url=kwargs["url"],
            )

        def close(self):
            pass

    monkeypatch.setattr(cli_mod, "Downloader", FakeDL)
    fake_rt = _build_fake_rt(tmp_path)
    monkeypatch.setattr(cli_mod, "_runtime", lambda: fake_rt)

    out_dir = tmp_path / "out"
    res = runner.invoke(
        cli_mod.app,
        ["download", "https://example.test/a.zip", "--skip-verify", "--hash", "-o", str(out_dir)],
    )
    assert res.exit_code == 0, res.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    compact = "".join(plain.split())
    assert "跳过哈希比对" in plain
    assert expected_md5 in compact
    assert "b" * 64 in compact


def test_cli_hash_priority_and_json_purity(tmp_path, monkeypatch):
    captured: list[dict[str, Any]] = []

    class FakeDL:
        def __init__(self, settings):
            pass

        def configure_proxy(self, **kw):
            pass

        def describe_proxy_path(self, url=None):
            return "直连"

        def download(self, **kwargs):
            captured.append(kwargs)
            # Emit callbacks if provided to verify they never pollute --json stdout.
            if kwargs.get("status_cb"):
                kwargs["status_cb"]("should not appear in json")
            if kwargs.get("verify_progress"):
                kwargs["verify_progress"](0, 100)
            return DownloadResult(
                path=str(kwargs["dest_dir"] / "fw.zip"),
                filename="fw.zip",
                bytes_downloaded=123,
                total_bytes=123,
                md5=kwargs.get("expected_md5"),
                sha256=None,
                verified=True if kwargs.get("expected_md5") else None,
                url=kwargs["url"],
            )

        def close(self):
            pass

    monkeypatch.setattr(cli_mod, "Downloader", FakeDL)

    # 1. Direct link without hashes skips hashing by default; pure --json.
    fake_rt = _build_fake_rt(tmp_path)
    monkeypatch.setattr(cli_mod, "_runtime", lambda: fake_rt)
    res = runner.invoke(cli_mod.app, ["download", "https://cdn.example.test/fw.zip", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert "path" in data and str(data["path"]).endswith("fw.zip")
    assert captured[-1]["expected_md5"] is None and captured[-1]["compute_hash"] is False
    assert captured[-1]["status_cb"] is None and captured[-1]["verify_progress"] is None

    # 2. --hash forces compute_hash=True.
    res = runner.invoke(cli_mod.app, ["download", "https://cdn.example.test/fw.zip", "--hash", "--json"])
    assert res.exit_code == 0, res.output
    json.loads(res.stdout)
    assert captured[-1]["compute_hash"] is True

    # 3. package_id with package md5 and config verify=true -> auto verify.
    fake_rt_pkg = _build_fake_rt(tmp_path, verify_cfg=True, pkg_md5="a" * 32)
    monkeypatch.setattr(cli_mod, "_runtime", lambda: fake_rt_pkg)
    res = runner.invoke(cli_mod.app, ["download", "--package-id", "pkg1", "--json"])
    assert res.exit_code == 0, res.output
    assert captured[-1]["expected_md5"] == "a" * 32

    # 4. config download.verify=false -> package hash not auto-verified.
    fake_rt_off = _build_fake_rt(tmp_path, verify_cfg=False, pkg_md5="a" * 32)
    monkeypatch.setattr(cli_mod, "_runtime", lambda: fake_rt_off)
    res = runner.invoke(cli_mod.app, ["download", "--package-id", "pkg1", "--json"])
    assert res.exit_code == 0, res.output
    assert captured[-1]["expected_md5"] is None

    # 5. explicit --md5 overrides config download.verify=false; --skip-verify drops it.
    res = runner.invoke(cli_mod.app, ["download", "--package-id", "pkg1", "--md5", "b" * 32, "--json"])
    assert res.exit_code == 0, res.output
    assert captured[-1]["expected_md5"] == "b" * 32

    res = runner.invoke(cli_mod.app, ["download", "--package-id", "pkg1", "--skip-verify", "--json"])
    assert res.exit_code == 0, res.output
    assert captured[-1]["expected_md5"] is None


def test_cli_non_json_download_and_probe_show_proxy_and_hash_progress(tmp_path, monkeypatch):
    payload = make_bytes(64 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        return make_range_response(payload, parse_range(request.headers.get("range")))

    class MockedRealDownloader(Downloader):
        def __init__(self, settings):
            super().__init__(settings, client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True), sleep=lambda _: None)

    monkeypatch.setattr(cli_mod, "Downloader", MockedRealDownloader)
    monkeypatch.setattr(cli_mod, "_runtime", lambda: _build_fake_rt(tmp_path))

    # Probe human-readable shows network path (no-proxy -> direct).
    res_probe = runner.invoke(
        cli_mod.app,
        ["download", "https://cdn.example.test/fw.zip", "--probe", "--no-proxy"],
    )
    assert res_probe.exit_code == 0, res_probe.output
    assert "网络路径" in res_probe.output and "直连" in res_probe.output

    # Non-JSON download with --hash shows hash phase and computed MD5/SHA256 in result table.
    out_dir = tmp_path / "downloads_hash"
    res_dl = runner.invoke(
        cli_mod.app,
        ["download", "https://cdn.example.test/fw.zip", "-o", str(out_dir), "--hash", "--segments", "1"],
    )
    assert res_dl.exit_code == 0, res_dl.output
    assert "正在本地计算/校验哈希" in res_dl.output
    assert hashlib.md5(payload).hexdigest() in res_dl.output
    assert (out_dir / "fw.zip").read_bytes() == payload


def test_cli_device_located_md5_is_passed_for_verify(tmp_path, monkeypatch):
    from ota_atlas.core.latest import LocatedPackage

    payload_md5 = "c" * 32
    loc = LocatedPackage(
        brand="xiaomi",
        adapter_id="xiaomi",
        model_code="testcode",
        display_name="Xiaomi Test",
        chinese_name="小米测试",
        region="cn",
        source_url="https://cdn.example.test/fw.zip",
        version_label="OS4.0.1.CNXM",
        md5=payload_md5,
        size_bytes=12345,
        origin_type="community_index",
        origin_detail="test",
    )
    captured: list[dict[str, Any]] = []

    class FakeDL:
        def __init__(self, settings):
            pass

        def configure_proxy(self, **kw):
            pass

        def describe_proxy_path(self, url=None):
            return "直连"

        def download(self, **kwargs):
            captured.append(kwargs)
            return DownloadResult(
                path=str(kwargs["dest_dir"] / "fw.zip"),
                filename="fw.zip",
                bytes_downloaded=12345,
                total_bytes=12345,
                md5=kwargs.get("expected_md5"),
                sha256=None,
                verified=True,
                url=kwargs["url"],
            )

        def close(self):
            pass

    class FakeLatest:
        def __init__(self, _rt):
            pass

        def resolve_latest(self, **kw):
            return loc

        def close(self):
            pass

    monkeypatch.setattr(cli_mod, "Downloader", FakeDL)
    monkeypatch.setattr(cli_mod, "LatestPackageResolver", FakeLatest)
    monkeypatch.setattr(
        cli_mod,
        "_select_catalog_device",
        lambda *a, **kw: ("xiaomi", "xiaomi", "testcode", "cn", "Xiaomi Test", "小米测试"),
    )
    monkeypatch.setattr(cli_mod, "_print_located_summary", lambda *a, **kw: None)
    rt = _build_fake_rt(tmp_path, verify_cfg=True)
    monkeypatch.setattr(cli_mod, "_runtime", lambda: rt)

    # --device with located.md5 and config verify=true -> auto verify md5.
    res = runner.invoke(cli_mod.app, ["download", "--device", "小米测试", "--yes", "--json"])
    assert res.exit_code == 0, res.output
    assert captured[-1]["expected_md5"] == payload_md5

    # Explicit --skip-verify overrides located.md5.
    res = runner.invoke(cli_mod.app, ["download", "--device", "小米测试", "--yes", "--skip-verify", "--json"])
    assert res.exit_code == 0, res.output
    assert captured[-1]["expected_md5"] is None


def test_subprocess_kill_then_resume_integrity(tmp_path):
    """Hard-kill a real `ota download` subprocess mid-download, then re-run and verify byte-exact resume."""
    import http.server
    import subprocess
    import sys

    payload = make_bytes(8 * 1024 * 1024)  # 8 MiB
    rate_limit = {"slow": True}
    resume_gate = threading.Event()
    ranges_seen: list[str | None] = []
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _headers(self, status: int, extra: dict[str, str]) -> None:
            self.send_response(status)
            self.send_header("Accept-Ranges", "bytes")
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()

        def do_HEAD(self):
            self._headers(200, {"Content-Length": str(len(payload)), "ETag": "test-etag-1"})

        def do_GET(self):
            rng = parse_range(self.headers.get("Range"))
            with lock:
                ranges_seen.append(self.headers.get("Range"))
            if self.headers.get("Range") == "bytes=0-0":
                self._headers(
                    206,
                    {
                        "Content-Length": "1",
                        "ETag": "test-etag-1",
                        "Content-Range": f"bytes 0-0/{len(payload)}",
                    },
                )
                self.wfile.write(payload[:1])
                self.wfile.flush()
                return
            if rng is None:
                start, end = 0, len(payload) - 1
                status = 200
            else:
                start = rng[0]
                end = min(len(payload) - 1, rng[1]) if rng[1] is not None else len(payload) - 1
                status = 206
            body = payload[start : end + 1]
            self._headers(
                status,
                {
                    "Content-Length": str(len(body)),
                    "ETag": "test-etag-1",
                    **({"Content-Range": f"bytes {start}-{end}/{len(payload)}"} if status == 206 else {}),
                },
            )
            try:
                if rate_limit["slow"] and status == 206 and len(body) > 1024 * 1024:
                    # Send 512 KiB (>= two 256 KiB iter_bytes chunks) then hold the connection
                    # open so workers write part of each segment to disk and pause.
                    head_len = 512 * 1024
                    self.wfile.write(body[:head_len])
                    self.wfile.flush()
                    if not resume_gate.wait(timeout=30.0):
                        return
                    self.wfile.write(body[head_len:])
                    self.wfile.flush()
                else:
                    self.wfile.write(body)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/pkg.zip"

    home = tmp_path / "home"
    out_dir = tmp_path / "downloads"
    import os

    env = dict(os.environ)
    repo_src = str(Path(__file__).resolve().parents[1] / "src")
    existing_pp = env.get("PYTHONPATH", "")
    env.update(
        {
            "OTA_ATLAS_HOME": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": repo_src + (os.pathsep + existing_pp if existing_pp else ""),
        }
    )
    child_code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from ota_atlas.infra.config import load_settings\n"
        "from ota_atlas.download.downloader import Downloader\n"
        "s = load_settings()\n"
        "d = Downloader(s)\n"
        "try:\n"
        "    r = d.download(url=sys.argv[1], dest_dir=Path(sys.argv[2]), segments=4, chunk_size=2097152)\n"
        "    print(json.dumps(r.model_dump(mode='json')))\n"
        "finally:\n"
        "    d.close()\n"
    )
    cmd = [sys.executable, "-X", "utf8", "-B", "-c", child_code, url, str(out_dir)]
    proc = subprocess.Popen(cmd, cwd=str(tmp_path), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 15.0
    found_state = False
    while time.monotonic() < deadline and proc.poll() is None:
        parts = list(out_dir.glob("*.part.json"))
        if parts:
            found_state = True
            break
        time.sleep(0.05)
    # Give other in-flight workers a moment to finish their 512 KiB unbuffered writes.
    time.sleep(0.3)
    early_exit = proc.poll()
    if early_exit is None:
        proc.kill()  # simulate closing window / taskkill mid-download
    out1, err1 = proc.communicate(timeout=10)
    resume_gate.set()
    assert found_state and early_exit is None, (
        f"first run exited early or never wrote state: early_exit={early_exit} stdout={out1!r} stderr={err1!r}"
    )
    parts = list(out_dir.glob("*.part.json"))
    saved_state = json.loads(parts[0].read_text(encoding="utf-8"))
    done_recorded = sum(s["done"] for s in saved_state["segments"])
    assert 0 < done_recorded < len(payload), f"expected partial progress in state, got {done_recorded}"
    with lock:
        first_ranges = [r for r in ranges_seen if r and r != "bytes=0-0"]
    assert len(first_ranges) >= 2, f"expected active parallel range downloads before kill, got {first_ranges}"

    # Second run on the SAME directory resumes (unthrottled now) and completes byte-exactly.
    rate_limit["slow"] = False
    with lock:
        ranges_seen.clear()
    proc2 = subprocess.run(cmd, cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60)
    server.shutdown()
    server.server_close()

    assert proc2.returncode == 0, f"resume failed: stdout={proc2.stdout} stderr={proc2.stderr}"
    result = json.loads(proc2.stdout)
    assert result["resumed"] is True
    final_files = [p for p in out_dir.glob("*.zip") if p.is_file()]
    assert len(final_files) == 1
    assert final_files[0].read_bytes() == payload
    # Every non-probe GET Range in the resumed run must start >= 0 and never redownload from 0 wholesale.
    with lock:
        starts = []
        for r in ranges_seen:
            if r and r != "bytes=0-0":
                a, _ = parse_range(r)
                starts.append(a)
    assert starts and any(a > 0 for a in starts), f"expected Range resume offsets > 0, got {starts}"


def test_probe_retries_connect_timeout_then_succeeds(settings, tmp_path):
    calls = {"head": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            calls["head"] += 1
            if calls["head"] <= 2:
                raise httpx.ConnectTimeout("simulated slow CDN IP handshake", request=request)
            return httpx.Response(
                200,
                headers={"content-length": "4096", "accept-ranges": "bytes", "etag": "p1"},
            )
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    out = dl.probe(url="https://cdn.example.test/slow.zip")
    client.close()
    assert out["status"] == 200
    assert out["total_size"] == 4096
    assert out["accept_ranges"] is True
    assert calls["head"] == 3


def test_probe_gives_up_after_bounded_connect_timeouts(settings):
    from ota_atlas.core.errors import DownloadError

    calls = {"head": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["head"] += 1
        raise httpx.ConnectTimeout("always unreachable", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    raised = False
    try:
        dl.probe(url="https://cdn.example.test/dead.zip")
    except DownloadError as exc:
        raised = True
        assert "ConnectTimeout" in str(exc)
    finally:
        client.close()
    assert raised is True
    assert calls["head"] == 3

def test_parallel_local_segment_timeouts_requeue_without_global_abort(settings, tmp_path):
    # Regression for real Xiaomi 12.5GB failure: a single poison CDN edge IP repeatedly timing out
    # on one segment must NOT kill healthy workers; the segment is requeued and eventually finishes.
    settings.download.retries = 1
    settings.download.verify = True
    payload = make_bytes(8 * 1024 * 1024)
    poison_hits = {"n": 0}
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        rng = request.headers["range"][6:]
        a, b = rng.split("-", 1)
        start, end = int(a), min(int(b), len(payload) - 1)
        if start == 0:
            with lock:
                poison_hits["n"] += 1
                hit = poison_hits["n"]
            if hit <= 8:
                raise httpx.ConnectTimeout("simulated TLS blackhole edge IP", request=request)
        return httpx.Response(206, headers={"content-range": f"bytes {start}-{end}/{len(payload)}"}, content=payload[start : end + 1])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    try:
        res = dl.download(
            url="https://cdn.example.test/poison-ip.zip",
            expected_md5=hashlib.md5(payload).hexdigest(),
            dest_dir=tmp_path / "dl",
            segments=4,
            chunk_size=1024 * 1024,
        )
    finally:
        client.close()
    assert res.verified is True
    assert Path(res.path).read_bytes() == payload
    assert poison_hits["n"] == 9  # 8 timeouts absorbed via requeue, 9th attempt succeeds


def test_parallel_all_connect_timeouts_abort_within_budget(settings, tmp_path):
    settings.download.retries = 1
    payload = make_bytes(256 * 1024)
    calls = {"get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        calls["get"] += 1
        raise httpx.ConnectTimeout("total outage", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    try:
        with pytest.raises(DownloadError):
            dl.download(
                url="https://cdn.example.test/all-down.zip",
                dest_dir=tmp_path / "dl",
                segments=4,
                chunk_size=64 * 1024,
            )
    finally:
        client.close()
    assert 0 < calls["get"] < 200

