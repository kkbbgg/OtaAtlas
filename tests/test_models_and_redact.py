from __future__ import annotations

from ota_atlas.core.models import Brand, DeviceQuery, make_package_id, normalize_android_version
from ota_atlas.download.downloader import sanitize_filename
from ota_atlas.adapters.xiaomi import protocol as xp
from ota_atlas.infra.redact import redact_text, redact_url, url_for_log


def test_device_query_normalizes_brand_region_branch():
    q = DeviceQuery(brand="Xiaomi", model=" houji ", region="CN", branch="release", current_version="OS2.0.5.0.VNCCNXM")
    assert q.brand == "xiaomi"
    assert q.model == "houji"
    assert q.region == "cn"
    assert q.branch == "stable"


def test_make_package_id_is_stable_and_short():
    a = make_package_id(Brand.XIAOMI, "houji", "cn", "OS2.0.215.0.VNCCNXM", "a.zip")
    b = make_package_id("xiaomi", "HOUJI", "CN", "OS2.0.215.0.VNCCNXM", "A.ZIP")
    assert a == b
    assert len(a) == 12


def test_normalize_android_version():
    assert normalize_android_version("Android 13") == "13.0"
    assert normalize_android_version("13") == "13.0"
    assert normalize_android_version("15.0") == "15.0"
    assert normalize_android_version(None) is None


def test_parse_filesize():
    assert xp.parse_filesize("6.0G") == int(6.0 * 1024**3)
    assert xp.parse_filesize("512M") == 512 * 1024**2
    assert xp.parse_filesize("1.5GB") == int(1.5 * 1024**3)
    assert xp.parse_filesize("bad") is None


def test_infer_android_version():
    assert xp.infer_android_version("OS2.0.5.0.VNCCNXM") == "15.0"
    assert xp.infer_android_version("OS3.0.306.0.WNCCNXM") == "16.0"
    assert xp.infer_android_version("V14.0.4.0.TMCCNXM") == "13.0"
    assert xp.infer_android_version("nonsense") is None


def test_sanitize_filename():
    assert sanitize_filename("houji-ota.zip?t=1&s=abc") == "houji-ota.zip"
    assert sanitize_filename("bad:name*.zip") == "bad_name_.zip"
    assert sanitize_filename("") == "download.bin"
    assert sanitize_filename("CON.zip") == "_CON.zip"


def test_redact_url_and_text():
    url = "https://gauss.example.allawnfs.com/a.zip?sign=abc&t=6553f100&Expires=1700000000&Signature=xyz%3D"
    redacted = redact_url(url)
    assert "sign=***" in redacted
    assert "Signature=***" in redacted
    assert "Expires=1700000000" in redacted
    assert "abc" not in redacted
    assert "xyz" not in redacted
    assert url_for_log(url) == "https://gauss.example.allawnfs.com/a.zip"
    text = "GET https://x/y.zip?t=123&s=deadbeef Authorization: Bearer secret-token userid: oplus-ota|"
    out = redact_text(text)
    assert "deadbeef" not in out
    assert "secret-token" not in out
    assert "oplus-ota|" not in out
