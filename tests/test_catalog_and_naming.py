from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx

from ota_atlas.core.catalog import CatalogService
from ota_atlas.core.models import OtaPackage, ResolvedLink
from ota_atlas.core.naming import (
    build_friendly_filename,
    humanize_fallback_reason,
    plan_friendly,
    plan_original,
    version_label_from_package,
)
from ota_atlas.core.services import NamingService
from ota_atlas.infra.config import AppSettings
from ota_atlas.infra.http import HttpTransport
from ota_atlas.infra.range_source import BytesSource
from ota_atlas.infra.remote_zip import RemoteZipReader, parse_key_value_lines


def make_package(**overrides) -> OtaPackage:
    data = dict(
        id="abc123",
        brand="oneplus",
        sub_brand="oneplus",
        model_code="PJX110",
        device_name=None,
        region="cn",
        branch="stable",
        os_version="ColorOS 17.0.1",
        ota_version="PJX110_11.H.11_3110_202611252004",
        android_version="17.0",
        security_patch="2026-11-01",
        size_bytes=9234861147,
        md5=None,
        format="zip",
        filename="218a4c4155d546398c36c44297e9064b.zip",
        download_url="https://gauss.example.allawnfs.com/component-ota/26/11/25/218a4c4155d546398c36c44297e9064b.zip",
        extra={"version_name": "PJX110_17.0.1.200(CN01)"},
    )
    data.update(overrides)
    return OtaPackage(**data)


def test_catalog_loads_seed_and_searches():
    catalog = CatalogService()
    counts = catalog.counts()
    assert counts.get("xiaomi", 0) + counts.get("redmi", 0) >= 227
    assert counts.get("oneplus", 0) >= 10

    hits = catalog.search("Ace 3 Pro", brand="oneplus")
    assert hits and hits[0].codename == "PJX110"
    assert hits[0].primary_name == "OnePlus Ace 3 Pro"

    # Chinese alias / name search
    assert any(e.codename == "PJX110" for e in catalog.search("一加 Ace 3 Pro"))
    assert any(e.codename == "houji" for e in catalog.search("Xiaomi 14", brand="xiaomi"))

    entry = catalog.by_codename("houji_global")
    assert entry is not None and entry.primary_name == "Xiaomi 14"
    assert catalog.by_codename("PJX110", "oneplus").primary_name == "OnePlus Ace 3 Pro"
    assert catalog.display_name("redmi", "vermeer") == "Redmi K70"
    assert catalog.search(brand="oneplus", series="Ace", region="cn")
    assert all(e.brand == "oneplus" for e in catalog.search("Ace", brand="oneplus"))
    # Entries without region metadata (Xiaomi list) are not filtered out by --region.
    assert any(e.codename == "houji" for e in catalog.search("Xiaomi 14", brand="xiaomi", region="cn"))


def test_friendly_filename_examples():
    assert (
        build_friendly_filename(
            original_filename="218a4c4155d546398c36c44297e9064b.zip",
            device="OnePlus Ace 3 Pro",
            codename="PJX110",
            version="17.0.1.200(CN01)",
            region="cn",
        )
        == "OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip"
    )
    assert (
        build_friendly_filename(
            original_filename="houji-ota_full-OS2.0.215.0.VNCCNXM-user-15.0-0123456789ab.zip",
            device="Xiaomi 14",
            codename="houji",
            version="OS2.0.215.0.VNCCNXM",
            region="CN",
        )
        == "Xiaomi 14 (houji)_OS2.0.215.0.VNCCNXM_CN.zip"
    )


def test_version_label_from_package():
    pkg = make_package()
    assert version_label_from_package(pkg) == "17.0.1.200(CN01)"
    xiaomi = make_package(brand="xiaomi", model_code="houji", ota_version="OS2.0.215.0.VNCCNXM", extra={})
    assert version_label_from_package(xiaomi) == "OS2.0.215.0.VNCCNXM"


def test_plan_friendly_fallbacks():
    plan = plan_friendly(
        original_filename="abc.zip",
        device=None,
        codename="PJX110",
        version="17.0.1.200(CN01)",
        region="CN",
    )
    assert plan.fallback is True and plan.mode == "fallback_original"
    assert plan.filename == "abc.zip" and plan.reason == "missing_device_name"
    assert "机型目录" in humanize_fallback_reason(plan.reason)

    plan = plan_friendly(
        original_filename="abc.zip",
        device="OnePlus Ace 3 Pro",
        codename="PJX110",
        version="17.0.1.200(CN01)",
        region="CN",
        template="{unknown}",
    )
    assert plan.fallback and plan.reason.startswith("invalid_template")

    long_version = "V" * 200
    plan = plan_friendly(
        original_filename="abc.zip", device="Device", codename="X", version=long_version, region="CN"
    )
    assert plan.fallback and plan.reason == "name_too_long"

    original = plan_original("abc.zip")
    assert original.filename == "abc.zip" and original.mode == "original" and not original.fallback


def test_remote_zip_reader_with_bytes_source():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("META-INF/com/android/metadata", "version_name=PJX110_17.0.1.200(CN01)\nproduct_name=PJX110\n")
        zf.writestr("payload.bin", b"CrAU" + b"\x00" * 100)
    data = buf.getvalue()
    reader = RemoteZipReader(BytesSource(data)).open()
    meta = parse_key_value_lines(reader.read_text("META-INF/com/android/metadata"))
    assert meta["version_name"] == "PJX110_17.0.1.200(CN01)"
    assert meta["product_name"] == "PJX110"
    source = reader.open_entry_source("payload.bin")
    assert source.size == 104 and source.read(0, 4) == b"CrAU"
    reader.close()


def _mock_zip_client(zip_bytes: bytes) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(zip_bytes)), "accept-ranges": "bytes", "etag": "z1"})
        rng = request.headers.get("range", "")
        start, end = 0, len(zip_bytes) - 1
        if rng.startswith("bytes="):
            a, b = rng[6:].split("-", 1)
            start = int(a)
            end = int(b) if b else len(zip_bytes) - 1
            end = min(end, len(zip_bytes) - 1)
            return httpx.Response(
                206,
                headers={"content-range": f"bytes {start}-{end}/{len(zip_bytes)}", "content-length": str(end - start + 1)},
                content=zip_bytes[start : end + 1],
            )
        return httpx.Response(200, content=zip_bytes)

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def _naming_service(tmp_path: Path, client: httpx.Client, **settings_overrides) -> NamingService:
    settings = AppSettings(root=tmp_path, **settings_overrides)
    settings.ensure_dirs()
    http = HttpTransport(settings, client=client)
    return NamingService(settings, CatalogService(), http)


def test_naming_service_plan_for_package(tmp_path):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    service = _naming_service(tmp_path, client)
    plan = service.plan_for_package(make_package())
    assert plan.filename == "OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip"
    assert plan.mode == "friendly" and not plan.fallback

    unknown = service.plan_for_package(make_package(brand="oneplus", model_code="UNKNOWN999"))
    assert unknown.fallback and unknown.filename == "218a4c4155d546398c36c44297e9064b.zip"
    assert unknown.reason == "missing_device_name"

    original_settings = AppSettings(root=tmp_path, download={"naming": "original"})
    original_service = NamingService(original_settings, CatalogService(), HttpTransport(original_settings, client=client))
    assert original_service.plan_for_package(make_package()).filename == "218a4c4155d546398c36c44297e9064b.zip"


def test_naming_service_plan_for_xiaomi_link(tmp_path):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    service = _naming_service(tmp_path, client)
    url = "https://cdnorg.d.miui.com/OS2.0.215.0.VNCCNXM/houji-ota_full-OS2.0.215.0.VNCCNXM-user-15.0-0123456789ab.zip?t=1&s=abc"
    resolved = ResolvedLink(
        url=url,
        source_link=url,
        resolved_at=datetime.now(timezone.utc),
        filename="houji-ota_full-OS2.0.215.0.VNCCNXM-user-15.0-0123456789ab.zip",
    )
    plan = service.plan_for_link(resolved, source_link=url, re_resolve=lambda: resolved)
    assert plan.filename == "Xiaomi 14 (houji)_OS2.0.215.0.VNCCNXM_CN.zip"
    assert plan.mode == "friendly"


def test_naming_service_plan_for_oplus_link_reads_metadata(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("META-INF/com/android/metadata", "version_name=PJX110_17.0.1.200(CN01)\nproduct_name=PJX110\n")
    zip_bytes = buf.getvalue()
    client = _mock_zip_client(zip_bytes)
    service = _naming_service(tmp_path, client)
    url = "https://gauss-compota-c-cn.allawnfs.com/remove-x/component-ota/26/11/25/218a4c4155d546398c36c44297e9064b.zip?sign=1&Expires=1700000000"
    resolved = ResolvedLink(
        url=url,
        source_link="https://component-ota-cn.allawntech.com/downloadCheck?c=1",
        resolved_at=datetime.now(timezone.utc),
        filename="218a4c4155d546398c36c44297e9064b.zip",
        required_headers={"userid": "oplus-ota|"},
    )
    plan = service.plan_for_link(resolved, source_link=resolved.source_link, re_resolve=lambda: resolved)
    assert plan.filename == "OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip", plan
    assert plan.mode == "friendly"


def test_catalog_large_expansion_quality():
    import json
    from pathlib import Path

    from ota_atlas.core.catalog import default_catalog_dir

    catalog = CatalogService()
    root = default_catalog_dir()
    expected_total = sum(
        len(json.loads(p.read_text(encoding="utf-8")).get("entries", []))
        for p in root.glob("*.json")
    )
    counts = catalog.counts()
    assert sum(counts.values()) == expected_total
    assert len(catalog.entries) == expected_total
    assert expected_total >= 1200
    assert counts.get("oppo", 0) >= 200
    assert counts.get("oneplus", 0) >= 100
    assert counts.get("realme", 0) >= 150
    for brand in ("oppo", "oneplus", "realme", "xiaomi"):
        data = json.loads((root / f"{brand}.json").read_text(encoding="utf-8"))
        codes = [e["codename"] for e in data["entries"]]
        assert len(codes) == len(set(codes)), f"duplicate codename in {brand}.json"
        for e in data["entries"]:
            assert e["primary_name"] and e["primary_name"].isascii()
            assert e["source"]

    assert catalog.display_name("oneplus", "CPH2649") == "OnePlus 13"
    assert catalog.display_name("realme", "RMX5010") == "realme GT7 Pro"
    # Chinese names / aliases still searchable on the expanded catalog
    assert catalog.search("真我 GT7 Pro", brand="realme")


def test_naming_service_non_cn_package_friendly_name(tmp_path):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    service = _naming_service(tmp_path, client)
    pkg = make_package(
        brand="oneplus",
        model_code="CPH2649",
        region="in",
        ota_version="CPH2649_11.C.52_1520_202504271301",
        filename="8747a387d2024e9a924dc8624126d4a2.zip",
        extra={"version_name": "CPH2649_15.0.0.821(EX01)"},
    )
    plan = service.plan_for_package(pkg)
    assert plan.mode == "friendly" and not plan.fallback
    assert plan.filename == "OnePlus 13 (CPH2649)_15.0.0.821(EX01)_IN.zip"


def test_readonly_data_independent_of_empty_ota_atlas_home(monkeypatch, tmp_path):
    from ota_atlas.adapters.xiaomi.adapter import _load_catalog as load_xiaomi_devices
    from ota_atlas.core.catalog import default_catalog_dir
    from ota_atlas.core.runtime import build_runtime
    from ota_atlas.infra.config import default_data_dir

    repo_root = Path(__file__).resolve().parents[1]
    bundled_data = repo_root / "data"
    expected_total = sum(
        len(json.loads(p.read_text(encoding="utf-8")).get("entries", []))
        for p in (bundled_data / "catalog").glob("*.json")
    )
    expected_xiaomi = len(
        json.loads((bundled_data / "xiaomi_devices.json").read_text(encoding="utf-8")).get("devices", [])
    )

    # 1) OTA_ATLAS_HOME points to a directory without data/ at all
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setenv("OTA_ATLAS_HOME", str(empty_home))
    assert default_data_dir() == bundled_data
    assert default_catalog_dir() == bundled_data / "catalog"
    assert len(CatalogService().entries) == expected_total
    assert len(load_xiaomi_devices()) == expected_xiaomi

    rt = build_runtime()
    try:
        assert rt.settings.root == empty_home
        assert len(rt.catalog.entries) == expected_total
        # Runtime directories belong to OTA_ATLAS_HOME, but it must never fabricate a data/ dir
        assert rt.settings.db_path.exists()
        assert not (empty_home / "data").exists()
    finally:
        rt.close()

    # 2) OTA_ATLAS_HOME/data exists but is empty (must not be mistaken for an override)
    (tmp_path / "data" / "catalog").mkdir(parents=True)
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    assert default_data_dir() == bundled_data
    assert len(CatalogService().entries) == expected_total


def test_explicit_data_under_ota_atlas_home_overrides_bundled(monkeypatch, tmp_path):
    from ota_atlas.infra.config import default_data_dir

    custom_catalog = tmp_path / "data" / "catalog"
    custom_catalog.mkdir(parents=True)
    payload = {
        "entries": [
            {"brand": "custom", "codename": "cst1", "primary_name": "Custom One"},
            {"brand": "custom", "codename": "cst2", "primary_name": "Custom Two"},
        ]
    }
    (custom_catalog / "custom.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))

    assert default_data_dir() == tmp_path / "data"
    catalog = CatalogService()
    assert catalog.counts() == {"custom": 2}
    assert catalog.display_name("custom", "cst1") == "Custom One"
