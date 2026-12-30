from __future__ import annotations

import io
import zipfile

import httpx
import pytest

from ota_atlas.adapters.oplus import protocol as oplus_protocol
from ota_atlas.adapters.xiaomi.adapter import XiaomiAdapter
from ota_atlas.core.adapter import AdapterContext
from ota_atlas.core.errors import InvalidQueryError
from ota_atlas.core.models import Brand, DeviceQuery
from ota_atlas.infra.config import AppSettings
from ota_atlas.infra.range_source import BytesSource  # noqa: F401

from .conftest import load_fixture
from .test_xiaomi_adapter import FakeHttp, FakeResponse, encrypt_like_server


def _make_zip_bytes(metadata_text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("META-INF/com/android/metadata", metadata_text)
        zf.writestr("payload.bin", b"CrAU" + b"\x00" * 64)
    return buf.getvalue()


def _zip_client(data: bytes, *, last_modified: str | None = "Wed, 24 Sep 2025 08:36:04 GMT", fail: bool = False) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail:
            return httpx.Response(403, text="forbidden")
        if request.method == "HEAD":
            headers = {"content-length": str(len(data)), "accept-ranges": "bytes", "etag": "e1"}
            if last_modified:
                headers["last-modified"] = last_modified
            return httpx.Response(200, headers=headers)
        rng = request.headers.get("range", "bytes=0-")
        a, b = rng[6:].split("-", 1)
        start = int(a)
        end = min(int(b) if b else len(data) - 1, len(data) - 1)
        return httpx.Response(
            206,
            headers={"content-range": f"bytes {start}-{end}/{len(data)}", "content-length": str(end - start + 1)},
            content=data[start : end + 1],
        )

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def _query_with_client(tmp_path, client: httpx.Client, enrich: bool = True):
    settings = AppSettings(root=tmp_path)
    settings.query.enrich_package_metadata = enrich
    fixture = load_fixture("xiaomi_miota_houji_cn.json")
    http = FakeHttp(FakeResponse(text=encrypt_like_server(fixture)))
    http.client = client
    http.settings = settings
    adapter = XiaomiAdapter()
    query = DeviceQuery(brand=Brand.XIAOMI, model="houji", region="cn", current_version="OS2.0.5.0.VNCCNXM")
    return adapter.search(query, AdapterContext(http=http))[0]


def test_xiaomi_enrichment_patch_and_publish_time(tmp_path):
    data = _make_zip_bytes("post-security-patch-level=2025-08-01\npost-timestamp=1758188839\n")
    pkg = _query_with_client(tmp_path, _zip_client(data))
    assert pkg.security_patch == "2025-08-01"
    assert pkg.extra["security_patch_source"] == "package_metadata"
    assert pkg.publish_time == "2025-09-24T08:36:04+00:00"
    assert pkg.extra["publish_time_source"] == "cdn_last_modified"
    assert pkg.extra["package_build_time"] == "2025-09-18T09:47:19+00:00"


def test_xiaomi_enrichment_fallback_to_build_timestamp(tmp_path):
    data = _make_zip_bytes("post-security-patch-level=2025-08-01\npost-timestamp=1758188839\n")
    pkg = _query_with_client(tmp_path, _zip_client(data, last_modified=None))
    assert pkg.publish_time == "2025-09-18T09:47:19+00:00"
    assert pkg.extra["publish_time_source"] == "package_build_timestamp"


def test_xiaomi_enrichment_disabled_and_failure_safe(tmp_path):
    data = _make_zip_bytes("post-security-patch-level=2025-08-01\n")
    pkg = _query_with_client(tmp_path, _zip_client(data), enrich=False)
    assert pkg.security_patch is None and pkg.publish_time is None

    failed = _query_with_client(tmp_path, _zip_client(data, fail=True), enrich=True)
    assert failed.ota_version == "OS2.0.215.0.VNCCNXM"
    assert failed.security_patch is None and failed.publish_time is None
    assert failed.extra.get("metadata_enrichment_error")


def test_oplus_region_profiles_and_aliases():
    assert oplus_protocol.resolve_region_profile("global").key == "gl"
    assert oplus_protocol.resolve_region_profile("global").host == "https://component-ota-sg.allawnos.com"
    assert oplus_protocol.resolve_region_profile("global").carrier_id == "10100111"
    assert oplus_protocol.resolve_region_profile("in").host == "https://component-ota-in.allawnos.com"
    assert oplus_protocol.resolve_region_profile("in").carrier_id == "00011011"
    assert oplus_protocol.resolve_region_profile("EU").key == "eu"
    assert oplus_protocol.resolve_region_profile("sg").key == "sg"
    with pytest.raises(InvalidQueryError):
        oplus_protocol.resolve_region_profile("jp")


def test_oplus_in_model_suffix_retry_and_carrier_override(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_once(http, profile, *, model, ota_version, nv_carrier):
        calls.append((model, nv_carrier))
        if model == "CPH2649":
            return 2004, None, "artifactV1Result is empty"
        return 200, {"versionName": "CPH2649_15.0.0.821(EX01)"}, ""

    monkeypatch.setattr(oplus_protocol, "_query_once", fake_once)
    data, meta = oplus_protocol.query_ota_with_meta(
        object(),
        model="CPH2649",
        ota_version="CPH2649_11.A.45_0450_202503211524",
        region="in",
    )
    assert data["versionName"] == "CPH2649_15.0.0.821(EX01)"
    assert meta["query_model"] == "CPH2649IN"
    assert meta["nv_carrier"] == "00011011"
    assert calls[0][0] == "CPH2649" and calls[1][0] == "CPH2649IN"

    # Explicit carrier override disables the IN suffix retry expectation
    def fake_ok(http, profile, *, model, ota_version, nv_carrier):
        return 200, {"ok": True}, ""

    monkeypatch.setattr(oplus_protocol, "_query_once", fake_ok)
    _, meta2 = oplus_protocol.query_ota_with_meta(object(), model="RMX1234", ota_version="V", region="in", nv_carrier="00011111")
    assert meta2["nv_carrier"] == "00011111"


def test_oplus_non_cn_normalize_region_display():
    data = load_fixture("oplus_query_rmx3706.json")
    from ota_atlas.adapters.oplus.adapter import OnePlusAdapter

    adapter = OnePlusAdapter()
    query = DeviceQuery(brand="oneplus", model="CPH2653", region="global", current_version="CPH2653_11.A.45_0450_202503211525")
    pkgs = adapter._normalize(
        query,
        data,
        {"query_profile": "gl", "query_model": "CPH2653", "nv_carrier": "10100111"},
    )
    assert pkgs[0].region == "global"
    assert pkgs[0].extra["query_profile"] == "gl"
    assert pkgs[0].extra["nv_carrier"] == "10100111"
