from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ota_atlas.cli.main import app
from ota_atlas.core.errors import ConcurrentDownloadError, DownloadError, LinkExpiredError
from ota_atlas.core.latest import LatestPackageResolver
from ota_atlas.core.models import OtaPackage, ResolvedLink, utcnow
from ota_atlas.download.downloader import Downloader
from ota_atlas.infra.cache import Store
from ota_atlas.infra.range_source import HttpRangeSource

REPO_SRC = Path(__file__).resolve().parents[1] / "src"
runner = CliRunner()


def make_bytes(size: int) -> bytes:
    return bytes((i * 31 + 7) % 256 for i in range(size))


def make_range_response(payload: bytes, rng: tuple[int, int] | None, *, cut: int | None = None) -> httpx.Response:
    total = len(payload)
    start = rng[0] if rng else 0
    end = (rng[1] if rng and rng[1] < total else total - 1)
    stop = end + 1 if cut is None else min(end + 1, start + cut)
    body = payload[start:stop]
    headers = {
        "content-length": str(total - start),
        "content-range": f"bytes {start}-{end}/{total}",
        "accept-ranges": "bytes",
        "etag": "e1",
    }
    return httpx.Response(206 if rng else 200, headers=headers, content=body)


# ----------------------------------------------------- 1. single-stream retries
def test_single_stream_drops_with_progress_do_not_accumulate(settings, tmp_path):
    payload = make_bytes(4 * 1024 * 1024)
    settings.download.retries = 3  # Old logic aborted after 3 accumulated drops even with progress.
    state = {"drops": 0, "gets": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "accept-ranges": "bytes", "etag": "e1"})
        state["gets"] += 1
        m = re.match(r"bytes=(\d+)-", request.headers.get("range") or "")
        start = int(m.group(1)) if m else 0
        # Every connection transfers 512 KiB and then drops mid-stream.
        chunk = payload[start : start + 512 * 1024]
        if state["drops"] < 6 and start + len(chunk) < len(payload):
            state["drops"] += 1
            return httpx.Response(
                206,
                headers={"content-range": f"bytes {start}-{len(payload) - 1}/{len(payload)}", "content-length": str(len(payload) - start)},
                stream=_BrokenStream([chunk]),
            )
        return make_range_response(payload, (start, len(payload) - 1))

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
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
    assert state["drops"] == 6
    assert not list((tmp_path / "out").glob("*.part*"))


class _BrokenStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self):
        yield from self._chunks
        raise httpx.ReadError("simulated connection reset")


def test_single_stream_consecutive_zero_progress_drops_still_abort(settings, tmp_path):
    payload = make_bytes(1024 * 1024)
    settings.download.retries = 2

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "accept-ranges": "bytes", "etag": "e1"})
        raise httpx.ConnectTimeout("simulated blackhole", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    with pytest.raises(DownloadError):
        dl.download(
            url="https://cdn.example.test/fw.zip",
            filename="fw.zip",
            dest_dir=tmp_path / "out",
            segments=1,
            max_attempts=1,
        )
    client.close()


# ------------------------------------------------------- 2. cross-process lock
def test_part_lock_blocks_second_process_and_cleans_orphan_tmps(settings, tmp_path):
    out = tmp_path / "shared_out"
    out.mkdir()
    part_path = out / "fw.zip.part"
    part_path.write_bytes(b"partial")

    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from ota_atlas.download.downloader import _part_file_lock\n"
        "with _part_file_lock(Path(sys.argv[1])):\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(part_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        line = proc.stdout.readline()
        assert "LOCKED" in line, f"child lock process failed: {proc.stderr.read()}"
        hits = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            hits["n"] += 1
            return httpx.Response(200, content=b"x")

        client = httpx.Client(transport=httpx.MockTransport(handler))
        dl = Downloader(settings, client=client, sleep=lambda _: None)
        with pytest.raises(ConcurrentDownloadError):
            dl.download(
                url="https://cdn.example.test/fw.zip",
                filename="fw.zip",
                dest_dir=out,
                segments=1,
            )
        client.close()
        assert hits["n"] == 0  # rejected by lock before any network/probe call
        assert part_path.read_bytes() == b"partial"  # untouched
    finally:
        if proc.poll() is None and proc.stdin:
            try:
                proc.stdin.write("done\n")
                proc.stdin.flush()
            except OSError:
                pass
        proc.wait(timeout=10)

    # Lock released: orphan tmp files from killed processes are cleaned and download succeeds.
    (out / "fw.zip.part.json.999999.888888.tmp").write_text("stale", encoding="utf-8")
    (out / "fw.zip.part.json.tmp").write_text("stale", encoding="utf-8")
    payload = make_bytes(128 * 1024)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "accept-ranges": "bytes", "etag": "e1"})
        return httpx.Response(200, headers={"content-length": str(len(payload)), "accept-ranges": "bytes", "etag": "e1"}, content=payload)

    client = httpx.Client(transport=httpx.MockTransport(ok_handler), follow_redirects=True)
    dl = Downloader(settings, client=client, sleep=lambda _: None)
    result = dl.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        segments=1,
    )
    client.close()
    assert result.verified is True and Path(result.path).read_bytes() == payload
    assert not list(out.glob("*.part*"))
    assert not (out / "fw.zip.part.json.tmp").exists()


# ------------------------------------------- 3-4. HttpRangeSource resilience
def test_range_source_probe_retries_and_head_fallback():
    payload = make_bytes(4096)
    calls = {"head": 0, "get_probe": 0}

    def handler_a(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            calls["head"] += 1
            if calls["head"] <= 2:
                raise httpx.ConnectTimeout("simulated TLS timeout", request=request)
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "a", "last-modified": "x"})
        return make_range_response(payload, (0, 0))

    c1 = httpx.Client(transport=httpx.MockTransport(handler_a))
    s1 = HttpRangeSource(c1, "https://cdn.example.test/a.zip", sleep=lambda _: None)
    assert s1.size == len(payload) and s1.etag == "a" and calls["head"] == 3
    s1.close()
    c1.close()

    def handler_b(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(405, text="HEAD disabled")
        calls["get_probe"] += 1
        assert request.headers.get("range") == "bytes=0-0"
        return httpx.Response(
            206,
            headers={"content-range": f"bytes 0-0/{len(payload)}", "content-length": "1", "etag": "b"},
            content=payload[:1],
        )

    c2 = httpx.Client(transport=httpx.MockTransport(handler_b))
    s2 = HttpRangeSource(c2, "https://cdn.example.test/b.zip", sleep=lambda _: None)
    assert s2.size == len(payload) and s2.etag == "b" and calls["get_probe"] == 1
    s2.close()
    c2.close()


def test_range_source_survives_more_than_two_link_refreshes_when_progress_flows():
    payload = make_bytes(1024 * 1024)
    slice_size = 64 * 1024
    state = {"host_index": 0, "served": 0}
    refreshed_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        m = re.search(r"u(\d+)\.example\.test", request.url.host)
        idx = int(m.group(1)) if m else 0
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "accept-ranges": "bytes", "etag": "e1"})
        if idx != state["host_index"] or state["served"] >= slice_size:
            return httpx.Response(403, text="url expired")
        start = int(request.headers["range"].split("=")[1].split("-", 1)[0])
        end = min(len(payload) - 1, start + slice_size - 1)
        body = payload[start : end + 1]
        state["served"] += len(body)
        return httpx.Response(
            206,
            headers={"content-range": f"bytes {start}-{end}/{len(payload)}", "content-length": str(len(body))},
            content=body,
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    def re_resolve() -> ResolvedLink:
        state["host_index"] += 1
        state["served"] = 0
        url = f"https://u{state['host_index']}.example.test/pkg.zip"
        refreshed_urls.append(url)
        return ResolvedLink(url=url, source_link="x", resolved_at=utcnow())

    src = HttpRangeSource(client, "https://u0.example.test/pkg.zip", re_resolve=re_resolve, sleep=lambda _: None)
    try:
        data = src.read(0, len(payload))
    finally:
        src.close()
        client.close()
    assert data == payload
    assert len(refreshed_urls) == 15  # 1 MiB / 64 KiB -> 15 re-resolutions (old hard cap of 2 would abort on 3rd)


def test_range_source_stall_fuse_aborts_when_refreshes_yield_no_bytes():
    payload = make_bytes(64 * 1024)
    re_resolves = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "accept-ranges": "bytes"})
        return httpx.Response(403, text="always forbidden")

    client = httpx.Client(transport=httpx.MockTransport(handler))

    def re_resolve() -> ResolvedLink:
        re_resolves["n"] += 1
        return ResolvedLink(url=f"https://r{re_resolves['n']}.example.test/pkg.zip", source_link="x", resolved_at=utcnow())

    src = HttpRangeSource(client, "https://r0.example.test/pkg.zip", re_resolve=re_resolve, sleep=lambda _: None)
    with pytest.raises(LinkExpiredError):
        src.read(0, len(payload))
    src.close()
    client.close()
    assert 3 <= re_resolves["n"] <= 8  # stopped by stall fuse, did not loop forever or hammer API


def test_range_source_partial_progress_resets_failure_counter():
    payload = make_bytes(512 * 1024)
    cuts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "accept-ranges": "bytes"})
        rng_hdr = request.headers.get("range", "")
        m = re.match(r"bytes=(\d+)-(\d+)", rng_hdr)
        start, end = int(m.group(1)), int(m.group(2))
        if cuts["n"] < 6 and start + 64 * 1024 < end:
            cuts["n"] += 1
            part = payload[start : start + 64 * 1024]
            # Stream truncates early: declares full length but sends only 64 KiB then drops.
            return httpx.Response(
                206,
                headers={"content-range": f"bytes {start}-{end}/{len(payload)}", "content-length": str(end - start + 1)},
                stream=_BrokenStream([part]),
            )
        body = payload[start : end + 1]
        return httpx.Response(206, headers={"content-range": f"bytes {start}-{end}/{len(payload)}", "content-length": str(len(body))}, content=body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    src = HttpRangeSource(client, "https://cdn.example.test/pkg.zip", max_retries=3, sleep=lambda _: None)
    try:
        assert src.read(0, len(payload)) == payload
    finally:
        src.close()
        client.close()
    assert cuts["n"] == 6


# ------------------------------------------------------- 5. SQLite WAL + prune
def test_store_wal_and_automatic_expiry_and_retention_cleanup(tmp_path):
    store = Store(tmp_path / "ota.db", history_retention_days=30)
    conn = sqlite3.connect(tmp_path / "ota.db")
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    # Simulate legacy expired cache rows already sitting in the DB (get_cache stays read-only).
    past_ts = (utcnow() - timedelta(seconds=60)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO query_cache(key, adapter_id, payload, created_at, expires_at) VALUES ('expired_key', 'xiaomi', '{}', ?, ?)",
        (past_ts, past_ts),
    )
    old_ts = (utcnow() - timedelta(days=45)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO history(created_at, kind, brand, model, summary) VALUES (?, 'query', 'xiaomi', 'old', 'old')",
        (old_ts,),
    )
    conn.commit()
    assert store.get_cache("expired_key") is None
    assert store.cache_stats()["expired"] == 1
    conn.close()

    # A new cache write or history write prunes expired cache rows and >30d history automatically.
    store.set_cache("fresh_key", "xiaomi", {"packages": []}, ttl_seconds=3600)
    store.add_history(kind="query", summary="new", model="new")
    stats = store.cache_stats()
    assert stats == {"total": 1, "valid": 1, "expired": 0}
    history = store.list_history(limit=10)
    assert len(history) == 1 and history[0]["model"] == "new"

    # Explicit prune_expired also works standalone.
    res = store.prune_expired()
    assert res == {"query_cache": 0, "history": 0}


# ------------------------------------------------------------- 6. doctor check
def test_doctor_reports_bundled_data_health_and_frozen_mode(monkeypatch):
    res = runner.invoke(app, ["doctor", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["python"]["frozen"] is False
    assert data["bundled_data"]["catalog_ok"] is True
    assert data["bundled_data"]["catalog_count"] > 0
    assert data["bundled_data"]["snapshot_ok"] is True

    monkeypatch.setattr("ota_atlas.infra.config.is_frozen", lambda: True)
    res_h = runner.invoke(app, ["doctor"])
    assert res_h.exit_code == 0, res_h.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", res_h.output)
    assert "免安装版" in plain
    assert "内置机型目录" in plain and "内置官方快照" in plain
    assert "未启用" not in plain  # never scares portable-exe users with a red 'venv not enabled'


# -------------------------------------- 7. list_versions official API fallback
class _SpyQueryService:
    def __init__(self) -> None:
        self.called = False

    def search(self, *args: Any, **kwargs: Any) -> Any:
        self.called = True
        raise AssertionError("list_versions must NOT call QueryService.search (would overwrite last_query/history)")


def test_list_versions_official_fallback_is_readonly_and_accurate(tmp_path):
    pkg = OtaPackage(
        id="pkg-official-1",
        brand="oneplus",
        model_code="PMW110",
        region="cn",
        ota_version="PMW110_17.0.2.301_001_202612010000",
        download_url="https://component-ota-cn.allawntech.com/downloadCheck?c=mock&p=1&s=abc",
        size_bytes=9_800_000_000,
        extra={"version_name": "PMW110_17.0.2.301(CN01)"},
    )
    adapter_calls: list[Any] = []

    class _FakeAdapter:
        def search(self, q: Any, ctx: Any) -> list[OtaPackage]:
            adapter_calls.append(q)
            return [pkg]

    class _FakeRegistry:
        def for_brand(self, brand: str) -> _FakeAdapter:
            assert brand == "oneplus"
            return _FakeAdapter()

    class _MemStore:
        def __init__(self) -> None:
            self.kv: dict[str, Any] = {}

        def get_kv(self, k: str) -> Any:
            return self.kv.get(k)

        def set_kv(self, k: str, v: Any) -> None:
            self.kv[k] = v

        def get_cache(self, k: str) -> Any:
            return None

        def set_cache(self, *a: Any, **k: Any) -> None:
            pass

    snap = tmp_path / "empty_snap.json"
    snap.write_text('{"oplus": {}, "xiaomi": {}, "generated_at": "2026-12-01"}', encoding="utf-8")
    spy_query = _SpyQueryService()
    store = _MemStore()
    mock_http_client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    rt = SimpleNamespace(
        store=store,
        http=SimpleNamespace(client=mock_http_client),
        resolver=None,
        query=spy_query,
        registry=_FakeRegistry(),
    )
    index_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
    resolver = LatestPackageResolver(rt, snapshot_path=snap, client=index_client)
    try:
        items, notes = resolver.list_versions(
            adapter_id="oneplus",
            model_code="PMW110",
            region="cn",
            brand="oneplus",
        )
        assert len(items) == 1
        assert items[0].version_label == "PMW110_17.0.2.301(CN01)"
        assert items[0].source == "官方 OTA 接口直查"
        assert items[0].recommended is True
        assert "downloadCheck" in items[0].url
        assert len(adapter_calls) == 1
        assert spy_query.called is False
        assert "last_query" not in store.kv  # never overwrote user's last ota query

        # Opt-out flag keeps strictly index+snapshot behavior.
        items_opt_out, _ = resolver.list_versions(
            adapter_id="oneplus",
            model_code="PMW110",
            region="cn",
            brand="oneplus",
            allow_official_fallback=False,
        )
        assert items_opt_out == []
        assert len(adapter_calls) == 1
    finally:
        resolver.close()
        index_client.close()
        mock_http_client.close()
