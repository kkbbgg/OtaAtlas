from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ota_atlas.adapters.oplus import protocol
from ota_atlas.adapters.oplus.adapter import OnePlusAdapter, OppoAdapter, RealmeAdapter
from ota_atlas.core.adapter import AdapterContext
from ota_atlas.core.errors import InvalidQueryError, NotFoundError, ResolveError
from ota_atlas.core.models import Brand, DeviceQuery

from .conftest import load_fixture
from .test_xiaomi_adapter import FakeHttp, FakeResponse


def test_parse_links():
    dc = "https://component-ota-cn.allawntech.com/downloadCheck?c=abc&p=def&g=ghi&id=1&s=xyz"
    parsed = protocol.parse_link(dc)
    assert parsed is not None and parsed.kind == "oplus_download_check" and parsed.dynamic is True
    cdn = "https://gauss-compotaauto-c-cn.allawnfs.com/remove-abc/component-ota/26/11/05/x.zip?sign=1&t=6553f100&Expires=1700000000"
    parsed = protocol.parse_link(cdn)
    assert parsed is not None and parsed.kind == "oplus_cdn" and parsed.dynamic is False
    assert protocol.parse_link("https://example.com/downloadCheck?x=1") is None
    assert protocol.parse_link("not a url") is None


def test_parse_expiry_prefers_expires_and_handles_hex_t():
    url = "https://g.example.allawnfs.com/a.zip?sign=1&t=6553f100&Expires=1700000000"
    assert protocol.parse_expiry(url) == datetime.fromtimestamp(1700000000, tz=timezone.utc)
    url_hex_only = "https://g.example.allawnfs.com/a.zip?t=6553f100"
    assert protocol.parse_expiry(url_hex_only) == datetime.fromtimestamp(int("6553f100", 16), tz=timezone.utc)
    assert protocol.parse_expiry("https://g.example.allawnfs.com/a.zip") is None


def test_resolve_download_check_302():
    expires = 1700000000
    now = datetime.fromtimestamp(expires, tz=timezone.utc) - timedelta(seconds=600)
    location = (
        "https://gauss-compotaauto-c-cn.allawnfs.com/remove-abc/g-ghi/component-ota/26/11/05/x.zip"
        f"?sign=abc&t=6553f100&AWSAccessKeyId=AK&Expires={expires}&Signature=xyz"
    )
    http = FakeHttp(FakeResponse(status_code=302, headers={"location": location}))
    source = "https://component-ota-cn.allawntech.com/downloadCheck?c=abc&p=def&g=ghi&id=1&s=xyz"
    parsed = protocol.parse_link(source)
    resolved = protocol.resolve_link(http, parsed, now)

    assert resolved.url == location
    assert resolved.source_link == source
    assert resolved.filename == "x.zip"
    assert resolved.ttl_seconds == 600
    assert resolved.required_headers == {"userid": "oplus-ota|"}
    assert resolved.status_code == 302
    call = http.calls[0]
    assert call["method"] == "HEAD"
    assert call["headers"] == {"userid": "oplus-ota|"}
    assert call["follow_redirects"] is False
    assert call["bucket"] == "resolve"


def test_resolve_download_check_without_location_raises():
    http = FakeHttp(FakeResponse(status_code=200, text='{"errMsg":"invalid link"}'))
    source = "https://component-ota-cn.allawntech.com/downloadCheck?c=abc"
    parsed = protocol.parse_link(source)
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    with pytest.raises(ResolveError):
        protocol.resolve_link(http, parsed, now)


def test_resolve_download_check_rejects_foreign_host():
    http = FakeHttp(FakeResponse(status_code=302, headers={"location": "https://evil.example.com/x.zip"}))
    source = "https://component-ota-cn.allawntech.com/downloadCheck?c=abc"
    parsed = protocol.parse_link(source)
    with pytest.raises(ResolveError):
        protocol.resolve_link(http, parsed, datetime(2026, 12, 28, tzinfo=timezone.utc))


def test_resolve_direct_cdn_link():
    now = datetime.fromtimestamp(1700000000, tz=timezone.utc) - timedelta(seconds=30)
    url = "https://gauss-compotaauto-c-cn.allawnfs.com/remove-abc/component-ota/26/11/05/x.zip?sign=1&Expires=1700000000"
    parsed = protocol.parse_link(url)
    resolved = protocol.resolve_link(FakeHttp(FakeResponse(text="")), parsed, now)
    assert resolved.url == url
    assert resolved.ttl_seconds == 30
    assert resolved.filename == "x.zip"


def test_query_ota_crypto_roundtrip(monkeypatch):
    key = b"\x11" * 32
    request_iv = b"\x22" * 16
    response_iv = b"\x33" * 16
    values = iter([key, request_iv])
    monkeypatch.setattr(protocol.os, "urandom", lambda n: next(values))

    response_obj = {"responseCode": 200, "realOtaVersion": "RMX3706_TEST", "components": []}
    encryptor = Cipher(algorithms.AES(key), modes.CTR(response_iv)).encryptor()
    cipher = encryptor.update(json.dumps(response_obj).encode()) + encryptor.finalize()
    outer = {"responseCode": 200, "body": json.dumps({"cipher": base64.b64encode(cipher).decode(), "iv": base64.b64encode(response_iv).decode()})}
    http = FakeHttp(FakeResponse(json_data=outer))

    data = protocol.query_ota(http, model="RMX3706", ota_version="RMX3706_11.A.36_0360_202305152136", region="cn")
    assert data == response_obj

    call = http.calls[0]
    assert call["url"] == "https://component-ota-cn.allawntech.com/update/v6"
    assert call["headers"]["otaVersion"] == "RMX3706_11.A.36_0360_202305152136"
    assert call["headers"]["model"] == "RMX3706"
    assert call["headers"]["nvCarrier"] == "10010111"
    assert len(call["headers"]["deviceId"]) == 64
    protected = json.loads(call["headers"]["protectedKey"])["SCENE_1"]
    assert protected["negotiationVersion"] == "1615879139745"
    params = json.loads(call["json"]["params"])
    assert "cipher" in params and "iv" in params


def test_query_ota_error_codes(monkeypatch):
    monkeypatch.setattr(protocol.os, "urandom", lambda n: b"\x01" * n)
    http = FakeHttp(FakeResponse(json_data={"responseCode": 2100, "errMsg": "trace"}))
    with pytest.raises(NotFoundError):
        protocol.query_ota(http, model="RMX3706", ota_version="BAD_VERSION", region="cn")
    http = FakeHttp(FakeResponse(json_data={"responseCode": 2004, "errMsg": "trace"}))
    with pytest.raises(NotFoundError) as excinfo:
        protocol.query_ota(http, model="PJX110", ota_version="PJX110_11.H.11_3110_202611252004", region="cn")
    assert excinfo.value.details["response_code"] == 2004
    with pytest.raises(InvalidQueryError):
        protocol.query_ota(http, model="RMX3706", ota_version="X", region="jp")
    # EU profile is configured now; a 2100 response maps to NotFoundError.
    with pytest.raises(NotFoundError):
        protocol.query_ota(http, model="CPH2747", ota_version="BAD", region="eu")


def test_oplus_adapter_normalizes_fixture():
    data = load_fixture("oplus_query_rmx3706.json")
    adapter = RealmeAdapter()
    query = DeviceQuery(brand=Brand.REALME, model="RMX3706", region="cn", current_version="RMX3706_11.A.36_0360_202305152136")
    packages = adapter._normalize(query, data)
    assert len(packages) == 1
    pkg = packages[0]
    assert pkg.brand == "realme"
    assert pkg.ota_version == "RMX3706_11.A.48_0480_202311201335"
    assert pkg.os_version == "ColorOS 13.1.0"
    assert pkg.android_version == "13.0"
    assert pkg.security_patch == "2023-10-05"
    assert pkg.publish_time == "2024-01-15T15:15:56+00:00"
    assert pkg.size_bytes == 7549973765
    assert pkg.md5 is None
    assert pkg.filename == "mock_full_package_0001.zip"
    assert pkg.download_url.startswith("https://gauss-compotacostauto-cn.allawnfs.com/")
    assert pkg.mirror_urls and pkg.mirror_urls[0].startswith("https://gauss-componentotacostmanual-cn.allawnfs.com/")
    assert pkg.format.value == "zip"
    assert pkg.notes and pkg.notes.startswith("本次更新")
    assert pkg.extra["vab_package_hash"] == "0" * 32
    assert pkg.extra["payload_target_version"] == "RMX3706_11.A.48_0480_202311201335"
    assert pkg.extra["version_name"] == "RMX3706_13.1.0.118(SP01CN01)"


def test_oplus_brand_adapters_share_protocol_but_register_separately():
    for adapter, brand in ((OppoAdapter(), Brand.OPPO), (OnePlusAdapter(), Brand.ONEPLUS), (RealmeAdapter(), Brand.REALME)):
        assert adapter.brands == (brand.value,)
        assert adapter.adapter_id == brand.value
        assert adapter.capabilities


def test_parse_allawnofs_cdn_host():
    url = "https://gauss-componentotamanual.allawnofs.com/remove-abc/component-ota/25/04/28/x.zip?Expires=1700000000"
    parsed = protocol.parse_link(url)
    assert parsed is not None and parsed.kind == "oplus_cdn" and parsed.dynamic is False
    assert protocol.LINK_HOST_SUFFIXES and ".allawnofs.com" in protocol.LINK_HOST_SUFFIXES
