from __future__ import annotations

import hashlib
import io
import os
import struct
import zipfile

import httpx
import pytest

from ota_atlas.adapters.xiaomi import protocol as xiaomi_protocol
from ota_atlas.core.models import ResolvedLink, utcnow
from ota_atlas.core.naming import plan_friendly
from ota_atlas.download.downloader import Downloader
from ota_atlas.infra.config import AppSettings
from ota_atlas.infra.http import HttpTransport
from ota_atlas.infra.ratelimit import RateLimiter
from ota_atlas.infra.range_source import HttpRangeSource
from ota_atlas.infra.remote_zip import RemoteZipReader
from ota_atlas.core.errors import UpstreamError
from tests.test_downloader import make_downloader, make_payload, make_transport


FRIENDLY = "OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip"


def test_xiaomi_t_param_is_not_expiry():
    url = "https://cdnorg.d.miui.com/OS2.0.215.0.VNCCNXM/a.zip?t=1700000000&s=abc"
    assert xiaomi_protocol.parse_expiry(url) is None


def test_rate_limiter_spacing_and_no_first_sleep():
    clock_now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock_now[0] += seconds

    limiter = RateLimiter(jitter=0.0, clock=lambda: clock_now[0], sleep=sleep)
    assert limiter.wait("api:host", 3.0) == 0.0
    assert sleeps == []
    assert limiter.wait("api:host", 3.0) == 3.0
    assert sleeps == [3.0]
    # Independent keys do not interfere.
    assert limiter.wait("resolve:host", 1.0) == 0.0


def test_http_transport_retries_5xx_but_not_4xx(settings):
    settings.http.api_min_interval = 0.0
    settings.http.jitter = 0.0
    calls = {"503": 0, "400": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/flaky":
            calls["503"] += 1
            return httpx.Response(503 if calls["503"] < 3 else 200, json={"ok": True})
        calls["400"] += 1
        return httpx.Response(400, text="bad request")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    transport = HttpTransport(settings, client=client, sleep=lambda s: sleeps.append(s))
    resp = transport.request("GET", "https://ota.example.test/flaky")
    assert resp.status_code == 200 and calls["503"] == 3
    assert len(sleeps) == 2

    with pytest.raises(UpstreamError) as excinfo:
        transport.request("GET", "https://ota.example.test/bad")
    assert excinfo.value.status == 400 and calls["400"] == 1
    client.close()


def test_http_range_source_re_resolves_on_403():
    data = make_payload(32 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "old.example.test":
            return httpx.Response(403, text="expired")
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(data)), "etag": "e1", "accept-ranges": "bytes"})
        rng = request.headers.get("range", "bytes=0-")
        a, b = rng[6:].split("-", 1)
        start = int(a)
        end = min(int(b), len(data) - 1)
        return httpx.Response(
            206,
            headers={"content-range": f"bytes {start}-{end}/{len(data)}", "content-length": str(end - start + 1)},
            content=data[start : end + 1],
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    calls = []

    def re_resolve():
        calls.append(1)
        return ResolvedLink(url="https://new.example.test/pkg.zip", source_link="x", resolved_at=utcnow())

    source = HttpRangeSource(client, "https://old.example.test/pkg.zip", re_resolve=re_resolve)
    try:
        assert source.read(0, len(data)) == data
        assert len(calls) == 1
    finally:
        source.close()
        client.close()


def test_parallel_download_re_resolves_mid_download_on_403(settings, tmp_path):
    payload = make_payload(256 * 1024)
    state = {"denied": False, "requests": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"] += 1
        host = request.url.host
        if host == "old.example.test" and request.method == "GET":
            state["denied"] = True
            return httpx.Response(403, text="signature expired")
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": "e1", "accept-ranges": "bytes"})
        rng = request.headers.get("range", "bytes=0-")
        a, b = rng[6:].split("-", 1)
        start, end = int(a), (min(int(b), len(payload) - 1) if b else len(payload) - 1)
        return httpx.Response(206, headers={"content-range": f"bytes {start}-{end}/{len(payload)}"}, content=payload[start : end + 1])

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    downloader = Downloader(settings, client=client, sleep=lambda _: None)
    re_resolves = []

    def re_resolve():
        re_resolves.append(1)
        return ResolvedLink(url="https://new.example.test/fw.zip", source_link="x", resolved_at=utcnow())

    result = downloader.download(
        url="https://old.example.test/fw.zip",
        filename="fw.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=tmp_path / "out",
        segments=4,
        chunk_size=64 * 1024,
        re_resolve=re_resolve,
    )
    client.close()
    assert state["denied"] is True
    assert len(re_resolves) >= 1
    assert result.verified is True and result.md5 == hashlib.md5(payload).hexdigest()


def test_friendly_rename_failure_falls_back_to_original(settings, tmp_path, monkeypatch):
    payload = make_payload(64 * 1024)
    transport, _ = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    real_replace = os.replace

    def flaky_replace(src, dst):
        if str(dst).endswith(FRIENDLY):
            raise PermissionError("simulated lock on friendly target")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    plan = plan_friendly(
        original_filename="orig.zip",
        device="OnePlus Ace 3 Pro",
        codename="PJX110",
        version="17.0.1.200(CN01)",
        region="CN",
    )
    out = tmp_path / "out"
    result = downloader.download(
        url="https://cdn.example.test/orig.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        segments=1,
        naming_plan=plan,
    )
    client.close()
    assert result.filename == "orig.zip"
    assert result.naming_mode == "fallback_original" and result.naming_fallback is True
    assert (result.naming_fallback_reason or "").startswith("rename_failed:PermissionError")
    assert result.requested_filename == FRIENDLY
    assert (out / "orig.zip").read_bytes() == payload
    assert not (out / FRIENDLY).exists()


def test_remote_zip_zip64_extra_parsing():
    extra_body = struct.pack("<QQQ", 5_000_000_000, 6_000_000_000, 7_000_000_000)
    extra = struct.pack("<HH", 0x0001, len(extra_body)) + extra_body
    usize, csize, offset = RemoteZipReader._apply_zip64_extra(extra, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
    assert usize == 5_000_000_000 and csize == 6_000_000_000 and offset == 7_000_000_000


def test_payload_properties_patch_fallback(tmp_path):
    # When metadata has no patch key, payload_properties.txt supplies it.
    from tests.test_non_cn_and_enrichment import _make_zip_bytes, _query_with_client

    # Build a zip with payload_properties carrying security_patch and no patch in metadata
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("META-INF/com/android/metadata", "post-timestamp=1758188839\n")
        zf.writestr("payload_properties.txt", "security_patch=2025-07-01\nFILE_SIZE=64\n")
    zip_bytes = buf.getvalue()
    data_client = _custom_zip_client(zip_bytes)
    pkg = _query_with_client(tmp_path, data_client)
    assert pkg.security_patch == "2025-07-01"
    assert pkg.extra["security_patch_source"] == "package_metadata"


def _custom_zip_client(data: bytes) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(data)), "etag": "x", "accept-ranges": "bytes"})
        rng = request.headers.get("range", "bytes=0-")
        a, b = rng[6:].split("-", 1)
        start, end = int(a), min(int(b), len(data) - 1)
        return httpx.Response(206, headers={"content-range": f"bytes {start}-{end}/{len(data)}"}, content=data[start : end + 1])

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_mirror_failover_when_primary_fails(settings, tmp_path):
    settings.download.retries = 1
    payload = make_payload(64 * 1024)
    mirror_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        etag = "primary-etag" if host == "primary.example.test" else "mirror-etag"
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": etag, "accept-ranges": "bytes"})
        if host == "primary.example.test":
            return httpx.Response(500, text="primary broken")
        mirror_calls.append(request.url)
        rng = request.headers.get("range", "bytes=0-")
        a, b = rng[6:].split("-", 1)
        start, end = int(a), (min(int(b), len(payload) - 1) if b else len(payload) - 1)
        return httpx.Response(206, headers={"content-range": f"bytes {start}-{end}/{len(payload)}"}, content=payload[start : end + 1])

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    downloader = Downloader(settings, client=client, sleep=lambda _: None)
    result = downloader.download(
        url="https://primary.example.test/fw.zip",
        mirror_urls=["https://mirror.example.test/fw.zip"],
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=tmp_path / "out",
        segments=2,
        chunk_size=64 * 1024,
    )
    client.close()
    assert result.verified is True
    assert result.downloaded_from_host == "mirror.example.test"
    assert len(mirror_calls) >= 1
