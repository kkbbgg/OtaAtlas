from __future__ import annotations

import base64
import json
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ota_atlas.adapters.xiaomi import protocol
from ota_atlas.adapters.xiaomi.adapter import RedmiAdapter, XiaomiAdapter
from ota_atlas.core.adapter import AdapterContext
from ota_atlas.core.errors import InvalidQueryError, NotFoundError, UnsupportedCapabilityError
from ota_atlas.core.models import Brand, Capability, DeviceQuery

from .conftest import load_fixture


class FakeResponse:
    def __init__(self, *, text: str = "", json_data=None, status_code: int = 200, headers=None):
        self.text = text
        self._json = json_data
        self.status_code = status_code
        self.headers = headers or {}

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self.text)


class FakeHttp:
    def __init__(self, response: FakeResponse):
        self.response = response
        self.calls: list[dict] = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.response


def encrypt_like_server(obj: dict) -> str:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    encryptor = Cipher(algorithms.AES(protocol.PROTOCOL_KEY), modes.CBC(protocol.PROTOCOL_IV)).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode("ascii")


def test_encrypt_roundtrip_with_reference_aes():
    payload = protocol.build_payload(
        codename="houji",
        profile=protocol.region_profile("cn"),
        rom_version="OS2.0.5.0.VNCCNXM",
        android_version="15.0",
    )
    q = protocol.encrypt_payload(payload)
    raw = base64.urlsafe_b64decode(q)
    decryptor = Cipher(algorithms.AES(protocol.PROTOCOL_KEY), modes.CBC(protocol.PROTOCOL_IV)).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    decoded = json.loads((unpadder.update(padded) + unpadder.finalize()).decode("utf-8"))
    assert decoded == payload
    assert decoded["b"] == "F"
    assert decoded["d"] == "houji"
    assert decoded["r"] == "CN"
    assert decoded["options"] == {"av": "9.3.7"}


def test_build_payload_global_codename_ext():
    payload = protocol.build_payload(
        codename="houji",
        profile=protocol.region_profile("global"),
        rom_version="os2.0.4.0.vncmixm",
        android_version="15.0",
    )
    assert payload["d"] == "houji_global"
    assert payload["r"] == "MI"
    assert payload["l"] == "en_US"
    assert payload["ov"] == "OS2.0.4.0.VNCMIXM"
    assert payload["v"] == "MIUI-OS2.0.4.0.VNCMIXM"


def test_decrypt_response_matches_encrypt_helper():
    fixture = load_fixture("xiaomi_miota_houji_cn.json")
    cipher_text = encrypt_like_server(fixture)
    assert json.loads(protocol.decrypt_response(cipher_text))["LatestRom"]["version"] == "OS2.0.215.0.VNCCNXM"


def test_xiaomi_adapter_search_normalizes_fixture():
    fixture = load_fixture("xiaomi_miota_houji_cn.json")
    http = FakeHttp(FakeResponse(text=encrypt_like_server(fixture)))
    adapter = XiaomiAdapter()
    query = DeviceQuery(brand=Brand.XIAOMI, model="houji", region="cn", current_version="OS2.0.5.0.VNCCNXM")
    packages = adapter.search(query, AdapterContext(http=http))

    assert len(packages) == 1
    pkg = packages[0]
    assert pkg.brand == "xiaomi"
    assert pkg.model_code == "houji"
    assert pkg.device_name == "Xiaomi 14"
    assert pkg.ota_version == "OS2.0.215.0.VNCCNXM"
    assert pkg.os_version == "HyperOS 2.2"
    assert pkg.android_version == "15.0"
    assert pkg.md5 == "0123456789abcdef0123456789abcdef"
    assert pkg.size_bytes == int(6.0 * 1024**3)
    assert pkg.format.value == "zip"
    assert pkg.filename == "houji-ota_full-OS2.0.215.0.VNCCNXM-user-15.0-0123456789ab.zip"
    assert pkg.download_url.startswith("https://superota.d.miui.com/OS2.0.215.0.VNCCNXM/houji-ota_full-")
    assert len(pkg.mirror_urls) == 2
    assert any("ultimateota.d.miui.com" in u for u in pkg.mirror_urls)
    assert any("cdnorg.d.miui.com" in u for u in pkg.mirror_urls)
    assert pkg.expires_at is None  # Xiaomi URL `t` is a signing timestamp, not expiry
    assert pkg.extra["changelog"]
    assert "WLAN" in pkg.extra["changelog"] or "蓝牙" in pkg.extra["changelog"]

    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://update.miui.com/updates/miotaV3.php"
    assert call["data"]["s"] == "1"
    assert call["data"]["t"] == ""
    assert call["data"]["q"]


def test_xiaomi_adapter_global_uses_intl_host():
    fixture = load_fixture("xiaomi_miota_houji_global.json")
    http = FakeHttp(FakeResponse(text=encrypt_like_server(fixture)))
    adapter = XiaomiAdapter()
    query = DeviceQuery(brand=Brand.XIAOMI, model="houji", region="global", current_version="OS2.0.4.0.VNCMIXM")
    packages = adapter.search(query, AdapterContext(http=http))
    assert packages[0].ota_version == "OS2.0.206.0.VNCMIXM"
    assert packages[0].device_name == "Xiaomi 14"
    assert http.calls[0]["url"] == "https://update.intl.miui.com/updates/miotaV3.php"


def test_xiaomi_adapter_rejects_beta_and_missing_version():
    adapter = XiaomiAdapter()
    ctx = AdapterContext(http=FakeHttp(FakeResponse(text="")))
    with pytest.raises(UnsupportedCapabilityError):
        adapter.search(DeviceQuery(brand=Brand.XIAOMI, model="houji", branch="beta", current_version="OS2.0.5.0.VNCCNXM"), ctx)
    with pytest.raises(InvalidQueryError):
        adapter.search(DeviceQuery(brand=Brand.XIAOMI, model="houji"), ctx)


def test_xiaomi_adapter_no_latest_raises_not_found():
    http = FakeHttp(FakeResponse(text=encrypt_like_server({"AuthResult": 0, "CurrentRom": {"version": "OS2.0.5.0.VNCCNXM"}})))
    adapter = RedmiAdapter()
    with pytest.raises(NotFoundError):
        adapter.search(
            DeviceQuery(brand=Brand.REDMI, model="houji", current_version="OS2.0.5.0.VNCCNXM"),
            AdapterContext(http=http),
        )


def test_xiaomi_parse_and_resolve_link():
    adapter = XiaomiAdapter()
    url = "https://cdnorg.d.miui.com/OS2.0.215.0.VNCCNXM/houji-ota_full-OS2.0.215.0.VNCCNXM-user-15.0-0123456789ab.zip?t=1700000000&s=abc123"
    parsed = adapter.parse_link(url)
    assert parsed is not None and parsed.kind == "xiaomi_direct" and parsed.dynamic is False
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    resolved = adapter.resolve(parsed, AdapterContext(http=FakeHttp(FakeResponse(text="")), now=lambda: now))
    assert resolved.url == url
    assert resolved.filename == "houji-ota_full-OS2.0.215.0.VNCCNXM-user-15.0-0123456789ab.zip"
    assert resolved.expires_at is None
    assert resolved.ttl_seconds is None
    assert adapter.parse_link("https://example.com/a.zip") is None
    assert Capability.RESOLVE in adapter.capabilities
