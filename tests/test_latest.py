from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from ota_atlas.core.errors import NotFoundError, OtaError
from ota_atlas.core.latest import (
    LatestLookupError,
    LatestPackageResolver,
    PackageCandidate,
    parse_miui_tracker_yml,
    version_sort_key,
)


class FakeStore:
    """Pure in-memory stand-in for Store (no SQLite or disk I/O)."""

    def __init__(self) -> None:
        self.kv: dict[str, Any] = {}
        self.cache: dict[str, Any] = {}

    def get_kv(self, key: str) -> Any:
        return self.kv.get(key)

    def set_kv(self, key: str, value: Any) -> None:
        self.kv[key] = value

    def get_cache(self, key: str) -> Any:
        return self.cache.get(key)

    def set_cache(self, key: str, namespace: str, value: Any, ttl: int = 1800) -> None:
        self.cache[key] = value


class FakeHttp:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client


class FakeResolver:
    """Stand-in for ResolveService: validates downloadCheck/cdn links without network."""

    def __init__(self, urls_map: dict[str, tuple[str, int]], fail_urls: set[str] | None = None) -> None:
        self.urls_map = urls_map
        self.fail_urls = fail_urls or set()

    def resolve_text(self, text: str) -> Any:
        if text in self.fail_urls or text not in self.urls_map:
            raise LatestLookupError(f"链接解析失败: {text[:80]}")
        final_url, size = self.urls_map[text]
        return SimpleNamespace(
            resolved=SimpleNamespace(url=final_url, size_bytes=size, required_headers={}, filename=final_url.rsplit("/", 1)[-1]),
            brand=None,
        )


def _make_fake_zip_bytes(model_code: str, version_name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        meta = f"ota-required-cache=0\nota-type=BLOCK\nproduct_name={model_code}\nversion_name={version_name}\n"
        zf.writestr("META-INF/com/android/metadata", meta)
        zf.writestr("payload.bin", b"\x00" * 128)
    return buf.getvalue()


def _serve_range(zip_bytes: bytes) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range") or ""
        total = len(zip_bytes)
        if not rng:
            return httpx.Response(200, content=zip_bytes, headers={"content-length": str(total), "accept-ranges": "bytes"})
        spec = rng.replace("bytes=", "")
        start_s, end_s = spec.split("-", 1)
        if start_s == "":
            # suffix range: last N bytes
            n = int(end_s)
            start = max(0, total - n)
            end = total - 1
        else:
            start = int(start_s)
            end = min(total - 1, int(end_s)) if end_s else total - 1
        body = zip_bytes[start : end + 1]
        return httpx.Response(
            206,
            content=body,
            headers={"content-range": f"bytes {start}-{end}/{total}", "content-length": str(len(body)), "accept-ranges": "bytes"},
        )

    return handler


def _make_runtime(zip_payloads: dict[str, bytes] | None = None, fail_cdn_urls: set[str] | None = None) -> tuple[Any, httpx.Client]:
    """Create a FakeRuntime whose http.client serves mock CDN zip bytes over Range."""
    zip_payloads = zip_payloads or {}
    fail_cdn_urls = fail_cdn_urls or set()

    base_handler = _serve_range(b"")

    def transport_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for cdn_url, blob in zip_payloads.items():
            if url.startswith(cdn_url) or url.split("?")[0] == cdn_url.split("?")[0]:
                if cdn_url in fail_cdn_urls:
                    raise httpx.ConnectTimeout("simulated CDN timeout", request=request)
                return base_handler.__wrapped__(request) if hasattr(base_handler, "__wrapped__") else _serve_range(blob)(request)
        return httpx.Response(404, content=b"not found")

    # Build per-URL range handler cleanly
    def full_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for cdn_url, blob in zip_payloads.items():
            if url.split("?")[0] == cdn_url.split("?")[0]:
                if cdn_url in fail_cdn_urls:
                    raise httpx.ConnectTimeout("simulated CDN timeout", request=request)
                return _serve_range(blob)(request)
        return transport_handler(request)

    mock_client = httpx.Client(transport=httpx.MockTransport(full_handler))
    store = FakeStore()
    rt = SimpleNamespace(store=store, http=FakeHttp(mock_client), resolver=None, query=None)
    return rt, mock_client


# ------------------------------------------------------------------ pure funcs
def test_version_sort_key_numeric_order() -> None:
    assert version_sort_key("PJX110_16.0.5.1301(CN01)") > version_sort_key("PJX110_16.0.5.701(CN01)")
    assert version_sort_key("17.0.1.200") > version_sort_key("16.0.5.1301")
    assert version_sort_key("OS4.0.7.0.XPKCNXM") > version_sort_key("OS2.0.215.0.XPKCNXM")
    assert version_sort_key(None) == (0, 0, 0, 0, 0, 0, 0, 0)


def test_parse_miui_tracker_yml_preserves_urls_and_types() -> None:
    sample = """
- android: '16.0'
  branch: Stable
  codename: venice
  date: 2026-12-20
  link: https://cdnorg.d.miui.com/OS4.0.7.0.XPKCNXM/miui_VENICE_OS4.0.7.0.XPKCNXM_xxxx.zip
  md5: abcdef123456
  method: Recovery
  name: Xiaomi 18
  size: 8.5G
  version: OS4.0.7.0.XPKCNXM
- android: '16.0'
  branch: Weekly
  codename: venice
  date: 2026-12-21
  link: https://bigota.d.miui.com/miui_w.zip
  md5: null
  method: Fastboot
  name: Xiaomi 18
  size: 9.0G
  version: OS4.1.0.1.XPKCNXM
"""
    rows = parse_miui_tracker_yml(sample)
    assert len(rows) == 2
    assert rows[0]["link"] == "https://cdnorg.d.miui.com/OS4.0.7.0.XPKCNXM/miui_VENICE_OS4.0.7.0.XPKCNXM_xxxx.zip"
    assert rows[0]["branch"] == "Stable" and rows[0]["method"] == "Recovery"
    assert rows[1]["branch"] == "Weekly" and rows[1]["md5"] == ""


# --------------------------------------------------------------- oplus live
def test_oplus_live_index_selects_highest_numeric_version_and_picks_downloadcheck(tmp_path: Path) -> None:
    dc_old = "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=2&s=oldtoken"
    dc_new = "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=2&s=newtoken"
    dc_other = "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=2&s=othertoken"
    cdn_new = "https://component-ota-cn.allawntech.com/oplus/218a4c4155d546398c36c44297e9064b.zip?Expires=9999"
    urls_map = {
        dc_old: ("https://cdn.example/old.zip", 10),
        dc_new: (cdn_new, 123456),
        dc_other: ("https://cdn.example/other.zip", 11),
    }
    zip_blobs = {cdn_new: _make_fake_zip_bytes("PJX110", "PJX110_17.0.1.200(CN01)")}

    tree_json = {
        "tree": [
            {"path": "links/一加ACE3PRO/PJX110_17.0.0.100(CN01).txt", "type": "blob"},
            {"path": "links/一加ACE3PRO/PJX110_16.0.5.701(CN01).txt", "type": "blob"},
            {"path": "links/一加ACE3PRO/PJX110_17.0.1.200(CN01).txt", "type": "blob"},
            {"path": "links/一加ACE7PRO/PMS110_17.0.2.301(CN01).txt", "type": "blob"},
        ]
    }

    index_client_holder: dict[str, httpx.Client] = {}

    def index_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "git/trees/main" in url:
            return httpx.Response(200, json=tree_json)
        if "PJX110_17.0.1.200(CN01).txt" in request.url.path or "%E4%B8%80%E5%8A%A0" in url:
            if "PJX110_17.0.1.200" in url or "PJX110_17.0.1.200" in request.url.path:
                return httpx.Response(200, text=f"版本：17.0.1.200\n{dc_new}\n")
            if "PJX110_17.0.0.100" in url:
                return httpx.Response(200, text=f"{dc_old}\n")
            if "PJX110_16.0.5.701" in url:
                return httpx.Response(200, text=f"{dc_other}\n")
        return httpx.Response(404, text="no")

    rt, cdn_client = _make_runtime(zip_blobs)
    rt.resolver = FakeResolver(urls_map)
    index_client = httpx.Client(transport=httpx.MockTransport(index_handler))
    index_client_holder["c"] = index_client

    resolver = LatestPackageResolver(
        rt,
        snapshot_path=tmp_path / "snap.json",
        client=index_client,
        sleep_fn=lambda _: None,
    )
    try:
        loc = resolver.resolve_latest(
            brand="oneplus",
            adapter_id="oneplus",
            model_code="PJX110",
            display_name="OnePlus Ace 3 Pro",
            chinese_name="一加 Ace 3 Pro",
        )
        assert loc.version_label == "PJX110_17.0.1.200(CN01)"
        assert loc.source_url == dc_new
        assert loc.origin_type == "社区实时索引"
        assert "oplusrom" in loc.origin_detail
        # local verified cache was written for offline resilience
        assert any(k.startswith("latest_verified:") for k in rt.store.kv)
    finally:
        resolver.close()
        cdn_client.close()


def test_oplus_index_mirrors_fallback_and_contents_api(tmp_path: Path) -> None:
    dc_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=a&p=b&s=mirrortoken"
    cdn_url = "https://cdn.example/pkg.zip"
    import base64

    def index_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "git/trees/main" in url:
            # Simulate raw tree endpoint failing -> cache falls back to bundled or raises -> test raw fail on txt + tree via jsDelivr?
            # Here tree works on api.github.com, txt fails on Raw and jsDelivr, succeeds via Contents API base64.
            return httpx.Response(200, json={"tree": [{"path": "links/ACE3PRO/PJX110_17.0.1.200.txt", "type": "blob"}]})
        if "raw.githubusercontent.com" in url:
            raise httpx.ConnectTimeout("raw blocked", request=request)
        if "cdn.jsdelivr.net" in url:
            return httpx.Response(403, text="forbidden")
        if "api.github.com/repos/" in url and "/contents/" in url:
            b64 = base64.b64encode(f"{dc_url}\n".encode()).decode()
            return httpx.Response(200, json={"content": b64, "encoding": "base64"})
        return httpx.Response(404)

    rt, cdn_client = _make_runtime({cdn_url: _make_fake_zip_bytes("PJX110", "PJX110_17.0.1.200(CN01)")})
    rt.resolver = FakeResolver({dc_url: (cdn_url, 100)})
    index_client = httpx.Client(transport=httpx.MockTransport(index_handler))
    resolver = LatestPackageResolver(rt, snapshot_path=tmp_path / "snap.json", client=index_client, sleep_fn=lambda _: None)
    try:
        loc = resolver.resolve_latest(
            brand="oneplus", adapter_id="oneplus", model_code="PJX110", display_name="OnePlus Ace 3 Pro"
        )
        assert loc.version_label == "PJX110_17.0.1.200(CN01)"
        assert loc.source_url == dc_url
        assert "Contents API" in (loc.origin_detail or "")
    finally:
        resolver.close()
        cdn_client.close()


# ---------------------------------------------------------------- xiaomi live
def test_xiaomi_live_prefers_cn_stable_recovery_over_global_and_fastboot(tmp_path: Path) -> None:
    cn_link = "https://cdnorg.d.miui.com/OS4.0.7.0.XPKCNXM/miui_XIAOMI_OS4.0.7.0.XPKCNXM_abcd.zip"
    gl_link = "https://cdnorg.d.miui.com/OS4.1.0.0.XPKMIXM/miui_XIAOMI_OS4.1.0.0.XPKMIXM_efgh.zip"
    tgz_link = "https://cdnorg.d.miui.com/OS9.9.9.0.XPKCNXM/miui_XIAOMI_fastboot_zzzz.tgz"
    yml = f"""
- android: '16.0'
  branch: Stable
  codename: venice
  date: '2026-12-20'
  link: {cn_link}
  md5: aaaa
  method: Recovery
  name: Xiaomi 18
  size: 8.5G
  version: OS4.0.7.0.XPKCNXM
- android: '16.0'
  branch: Stable
  codename: venice
  date: '2026-12-21'
  link: {gl_link}
  md5: bbbb
  method: Recovery
  name: Xiaomi 18
  size: 8.6G
  version: OS4.1.0.0.XPKMIXM
- android: '16.0'
  branch: Stable
  codename: venice
  date: '2026-12-22'
  link: {tgz_link}
  md5: cccc
  method: Fastboot
  name: Xiaomi 18
  size: 9.1G
  version: OS9.9.9.0.XPKCNXM
"""

    def index_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("latest.yml") and "miui-updates-tracker" in str(request.url):
            return httpx.Response(200, text=yml)
        return httpx.Response(404)

    # Xiaomi official CDN 1-byte probe
    def cdn_probe(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("range") == "bytes=0-0"
        return httpx.Response(206, content=b"\x50", headers={"content-range": "bytes 0-0/9000000000"})

    client = httpx.Client(transport=httpx.MockTransport(cdn_probe))
    rt, _ = _make_runtime()
    rt.http.client = httpx.Client(transport=httpx.MockTransport(lambda req: cdn_probe(req)))
    rt.resolver = FakeResolver({cn_link: (cn_link, 9000000000)})

    # Use a client wrapper that routes GitHub index URLs to index_handler and miui.com to cdn_probe
    def combined_handler(request: httpx.Request) -> httpx.Response:
        if "miui-updates-tracker" in str(request.url) or "raw.githubusercontent.com" in str(request.url) or "jsdelivr" in str(request.url) or "api.github.com" in str(request.url):
            return index_handler(request)
        return cdn_probe(request)

    shared = httpx.Client(transport=httpx.MockTransport(combined_handler))
    rt.http.client = shared
    resolver = LatestPackageResolver(rt, snapshot_path=tmp_path / "snap.json", client=shared, sleep_fn=lambda _: None)
    try:
        loc = resolver.resolve_latest(
            brand="xiaomi", adapter_id="xiaomi", model_code="venice", display_name="Xiaomi 18", chinese_name="小米 18"
        )
        assert loc.version_label == "OS4.0.7.0.XPKCNXM"
        assert loc.source_url == cn_link
        assert loc.origin_type == "社区实时索引"
        assert loc.size_bytes == 9000000000
    finally:
        resolver.close()
        client.close()
        shared.close()


# ------------------------------------------------------- Tier B snapshot flow
def _write_snapshot(path: Path, family: str, model: str, label: str, url: str, ota_ver: str = "") -> None:
    data = {
        "version": 1,
        "generated_at": "2026-12-30T00:00:00+00:00",
        "oplus": {model: []},
        "xiaomi": {},
    }
    row = {
        "url": url,
        "version_label": label,
        "ota_version": ota_ver,
        "size_bytes": 9_800_000_000,
        "md5": None,
        "region": "cn",
    }
    data[family][model] = [row]
    if model == "PMS110":
        data["oplus"] = {model: [row]}
    else:
        data["oplus"] = {model: [row] if family == "oplus" else []}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_tier_b_snapshot_fallback_refreshes_via_official_to_newer_version(tmp_path: Path) -> None:
    """Community index unreachable -> snapshot baseline 17.0.1.200 -> official API returns 17.0.2.301 -> uses newer."""
    snap_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=snap&p=1&s=oldsnap"
    snap_cdn = "https://cdn.example/snap.zip"
    new_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=new&p=2&s=newpkg"
    new_cdn = "https://cdn.example/newer.zip"
    snap_file = tmp_path / "snap.json"
    _write_snapshot(snap_file, "oplus", "PMS110", "PMS110_17.0.1.200(CN01)", snap_url, "PMS110_11.A.20_0200_202612010000")

    def dead_index_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("all github mirrors down (simulated)", request=request)

    from ota_atlas.core.models import OtaPackage

    refreshed_pkg = OtaPackage(
        id="pkg-new-pms110",
        brand="oneplus",
        model_code="PMS110",
        region="cn",
        os_version="17.0.2.301",
        ota_version="PMS110_11.A.26_0260_202612022226",
        filename="newer.zip",
        download_url="https://expiring.cdn.example/temp?Expires=100",
        mirror_urls=[new_url],
        size_bytes=9813644518,
        extra={"version_name": "PMS110_17.0.2.301(CN01)"},
    )

    rt, cdn_client = _make_runtime(
        {
            snap_cdn: _make_fake_zip_bytes("PMS110", "PMS110_17.0.1.200(CN01)"),
            new_cdn: _make_fake_zip_bytes("PMS110", "PMS110_17.0.2.301(CN01)"),
        }
    )
    new_zip_real_size = len(_make_fake_zip_bytes("PMS110", "PMS110_17.0.2.301(CN01)"))
    rt.resolver = FakeResolver({snap_url: (snap_cdn, 9800000000), new_url: (new_cdn, 9813644518)})

    calls: list[str] = []

    def fake_search(q: Any, **kwargs: Any) -> Any:
        calls.append(f"{q.model}:{q.current_version}")
        return SimpleNamespace(packages=[refreshed_pkg])

    rt.query = SimpleNamespace(search=fake_search)
    index_client = httpx.Client(transport=httpx.MockTransport(dead_index_handler))
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client, sleep_fn=lambda _: None)
    try:
        loc = resolver.resolve_latest(
            brand="oneplus", adapter_id="oneplus", model_code="PMS110", display_name="OnePlus Ace 7 Pro"
        )
        assert calls, "official API refresh should be attempted when falling back to snapshot"
        assert loc.version_label == "PMS110_17.0.2.301(CN01)"
        assert loc.source_url == new_url, "must prefer long-lived downloadCheck mirror over 10-min expiring URL"
        assert loc.origin_type == "内置快照 + 官方接口补查更新"
        assert loc.index_attempted and loc.index_status
        assert loc.official_refresh_attempted
        assert "17.0.2.301" in (loc.official_refresh_status or "")
        assert loc.size_bytes == new_zip_real_size
    finally:
        resolver.close()
        index_client.close()
        cdn_client.close()


def test_tier_b_snapshot_not_downgraded_when_official_only_offers_older_or_2004(tmp_path: Path) -> None:
    """Snapshot has 17.0.1.200 (preview manual build); ordinary OTA API only gives older 16.0.5.1301 -> keep 17.0.1.200."""
    snap_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=snap&p=1&s=keepme"
    snap_cdn = "https://cdn.example/keepme.zip"
    old_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=old&p=1&s=older"
    old_cdn = "https://cdn.example/older.zip"
    snap_file = tmp_path / "snap.json"
    _write_snapshot(snap_file, "oplus", "PJX110", "PJX110_17.0.1.200(CN01)", snap_url, "PJX110_11.A.38_0380_202409241710")

    from ota_atlas.core.models import OtaPackage

    older_pkg = OtaPackage(
        id="pkg-old-pjx110",
        brand="oneplus",
        model_code="PJX110",
        region="cn",
        os_version="16.0.5.1301",
        ota_version="PJX110_11.F.18_2180_202610152246",
        download_url=old_cdn,
        mirror_urls=[old_url],
        size_bytes=9000000000,
        extra={"version_name": "PJX110_16.0.5.1301(CN01)"},
    )

    rt, cdn_client = _make_runtime({snap_cdn: _make_fake_zip_bytes("PJX110", "PJX110_17.0.1.200(CN01)")})
    rt.resolver = FakeResolver({snap_url: (snap_cdn, 9900000000), old_url: (old_cdn, 9000000000)})
    # Official chain: returns older_pkg on first hop, then raises NotFoundError (2004) on next hop
    state = {"n": 0}

    def fake_search(q: Any, **kwargs: Any) -> Any:
        state["n"] += 1
        if state["n"] == 1:
            return SimpleNamespace(packages=[older_pkg])
        raise NotFoundError("responseCode=2004 artifactV1Result is empty")

    rt.query = SimpleNamespace(search=fake_search)
    index_client = httpx.Client(transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectTimeout("offline", request=req))))
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client, sleep_fn=lambda _: None)
    try:
        loc = resolver.resolve_latest(
            brand="oneplus", adapter_id="oneplus", model_code="PJX110", display_name="OnePlus Ace 3 Pro"
        )
        assert loc.version_label == "PJX110_17.0.1.200(CN01)"
        assert loc.source_url == snap_url
        assert "补查" in (loc.official_refresh_status or "")
        # Never claims it switched to a newer version
        assert "已自动采用" not in (loc.official_refresh_status or "")
    finally:
        resolver.close()
        index_client.close()
        cdn_client.close()


def test_tier_b_skips_official_refresh_when_disabled(tmp_path: Path) -> None:
    snap_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=snap&p=1&s=norefresh"
    snap_cdn = "https://cdn.example/norefresh.zip"
    snap_file = tmp_path / "snap.json"
    _write_snapshot(snap_file, "oplus", "PMS110", "PMS110_17.0.2.301(CN01)", snap_url, "PMS110_11.A.26_0260_202612022226")

    rt, cdn_client = _make_runtime({snap_cdn: _make_fake_zip_bytes("PMS110", "PMS110_17.0.2.301(CN01)")})
    rt.resolver = FakeResolver({snap_url: (snap_cdn, 9800000000)})

    def should_not_be_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("official refresh must not be called when allow_official_refresh=False")

    rt.query = SimpleNamespace(search=should_not_be_called)
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, sleep_fn=lambda _: None)
    try:
        loc = resolver.resolve_latest(
            brand="oneplus",
            adapter_id="oneplus",
            model_code="PMS110",
            display_name="OnePlus Ace 7 Pro",
            allow_index=False,
            allow_official_refresh=False,
        )
        assert loc.version_label == "PMS110_17.0.2.301(CN01)"
        assert loc.index_attempted is False
        assert loc.official_refresh_attempted is False
    finally:
        resolver.close()
        cdn_client.close()


def test_wrong_model_in_zip_metadata_rejected(tmp_path: Path) -> None:
    bad_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=bad&p=1&s=wrongmodel"
    bad_cdn = "https://cdn.example/badmodel.zip"
    rt, cdn_client = _make_runtime({bad_cdn: _make_fake_zip_bytes("RMX5200", "RMX5200_16.0.10.500(CN01)")})
    rt.resolver = FakeResolver({bad_url: (bad_cdn, 123)})
    resolver = LatestPackageResolver(rt, snapshot_path=tmp_path / "snap.json", sleep_fn=lambda _: None)
    try:
        with pytest.raises(LatestLookupError):
            resolver._verify_candidate(
                PackageCandidate(url=bad_url, version_label="RMX5200_16.0.10.500(CN01)"),
                expected_model="PMS110",
                adapter_id="oneplus",
            )
    finally:
        resolver.close()
        cdn_client.close()


def test_list_versions_combines_sources_and_marks_recommended(tmp_path: Path) -> None:
    dc_v1 = "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=1&s=v701"
    dc_v2 = "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=1&s=v1301"
    snap_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=s&p=1&s=v200"
    snap_file = tmp_path / "snap.json"
    _write_snapshot(snap_file, "oplus", "PJX110", "PJX110_17.0.1.200(CN01)", snap_url)

    tree = {
        "tree": [
            {"path": "links/OP/PJX110_16.0.5.701(CN01).txt", "type": "blob"},
            {"path": "links/OP/PJX110_16.0.5.1301(CN01).txt", "type": "blob"},
        ]
    }

    def index_handler(request: httpx.Request) -> httpx.Response:
        if "git/trees/main" in str(request.url):
            return httpx.Response(200, json=tree)
        if "16.0.5.701" in str(request.url):
            return httpx.Response(200, text=dc_v1)
        if "16.0.5.1301" in str(request.url):
            return httpx.Response(200, text=dc_v2)
        return httpx.Response(404)

    rt, cdn_client = _make_runtime()
    index_client = httpx.Client(transport=httpx.MockTransport(index_handler))
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client, sleep_fn=lambda _: None)
    try:
        items, notes = resolver.list_versions(adapter_id="oneplus", model_code="PJX110", allow_index=True)
        labels = [i.version_label for i in items]
        assert "PJX110_16.0.5.701(CN01)" in labels
        assert "PJX110_16.0.5.1301(CN01)" in labels
        assert "PJX110_17.0.1.200(CN01)" in labels
        rec = [i.version_label for i in items if i.recommended]
        assert rec == ["PJX110_17.0.1.200(CN01)"]
        # Must not trigger any download resolution / network ROM fetch
        assert isinstance(notes, list)
    finally:
        resolver.close()
        index_client.close()
        cdn_client.close()


def test_all_sources_exhausted_raises_ota_error(tmp_path: Path) -> None:
    snap_file = tmp_path / "nonexistent_snap.json"
    rt, cdn_client = _make_runtime()
    rt.query = SimpleNamespace(search=lambda *a, **k: (_ for _ in ()).throw(NotFoundError("no ota")))
    index_client = httpx.Client(
        transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectTimeout("offline", request=req)))
    )
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client, sleep_fn=lambda _: None)
    try:
        with pytest.raises(OtaError) as exc_info:
            resolver.resolve_latest(
                brand="oneplus", adapter_id="oneplus", model_code="ZZZ999", display_name="Nonexistent"
            )
        assert isinstance(exc_info.value, LatestLookupError)
    finally:
        resolver.close()
        index_client.close()
        cdn_client.close()


# ----------------------------------------------------- bundled snapshot file
def test_bundled_snapshot_file_is_valid_official_long_lived() -> None:
    snap_path = Path(__file__).resolve().parents[1] / "data" / "latest_snapshot.json"
    assert snap_path.exists(), "bundled data/latest_snapshot.json must be committed"
    data = json.loads(snap_path.read_text(encoding="utf-8"))
    oplus = data.get("oplus") or {}
    xiaomi = data.get("xiaomi") or {}
    assert len(oplus) >= 100
    assert len(xiaomi) >= 100

    must_have_oplus = {"PJX110", "PMS110", "PYB110", "PYF110", "PLG110", "RMX6699"}
    assert must_have_oplus.issubset(set(oplus.keys()))
    assert "venice" in xiaomi and "annibale" in xiaomi

    for family in (oplus, xiaomi):
        for model, rows in family.items():
            assert isinstance(rows, list) and len(rows) >= 1
            for r in rows:
                u = r["url"]
                assert u.startswith("https://")
                # Must be official hosts, never third-party mirror hosts or 10-minute expiring raw CDN links.
                assert ("allawntech.com" in u) or ("allawnfs.com" in u) or ("allawnos.com" in u) or ("miui.com" in u)
                assert "Expires=" not in u, f"snapshot must not store short-TTL Expires links: {u[:80]}"
    assert r.get("version_label")


def test_official_chain_refresh_does_not_stop_early_below_snapshot(tmp_path: Path) -> None:
    """From seed 11.A.1 -> 14.1 -> 15.0 -> 16.0 must walk all the way without stopping when below snapshot 17."""
    snap_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=snap&p=1&s=chain"
    snap_cdn = "https://cdn.example/chain_snap.zip"
    snap_file = tmp_path / "snap.json"
    _write_snapshot(snap_file, "oplus", "PJX110", "PJX110_17.0.1.200(CN01)", snap_url, "")  # no ota_version -> seed 11.A.1

    from ota_atlas.core.models import OtaPackage

    steps_map = {
        "PJX110_11.A.1_0001_202501010000": ("PJX110_11.A.41_0410_202410221156", "PJX110_14.1.0.510(CN01)"),
        "PJX110_11.A.41_0410_202410221156": ("PJX110_11.C.21_1210_202501102256", "PJX110_15.0.0.500(CN01)"),
        "PJX110_11.C.21_1210_202501102256": ("PJX110_11.F.13_2130_202512181912", "PJX110_16.0.2.400(CN01)"),
        "PJX110_11.F.13_2130_202512181912": ("PJX110_11.F.18_2180_202610152246", "PJX110_16.0.5.1301(CN01)"),
    }

    rt, cdn_client = _make_runtime({snap_cdn: _make_fake_zip_bytes("PJX110", "PJX110_17.0.1.200(CN01)")})
    rt.resolver = FakeResolver({snap_url: (snap_cdn, 100)})
    visited: list[str] = []

    def fake_search(q: Any, **kwargs: Any) -> Any:
        ver = q.current_version
        visited.append(ver)
        if ver not in steps_map:
            raise NotFoundError("responseCode=2004")
        nxt_ota, label = steps_map[ver]
        pkg = OtaPackage(
            id=f"pkg-{nxt_ota}",
            brand="oneplus",
            model_code="PJX110",
            region="cn",
            ota_version=nxt_ota,
            download_url=snap_url,  # reuses verified fake zip for verification
            mirror_urls=[snap_url],
            extra={"version_name": label},
        )
        # Override verified label by monkeypatching _verify_candidate below
        return SimpleNamespace(packages=[pkg])

    # For pure chain traversal logic test, mock verification to echo candidate fields (already verified offline above)
    orig_verify = resolver_verify = None
    rt.query = SimpleNamespace(search=fake_search)
    index_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="x")))
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client, sleep_fn=lambda _: None)
    resolver._verify_candidate = lambda cand, **kw: cand.model_copy(  # type: ignore[method-assign]
        update={"version_label": cand.version_label, "size_bytes": 900}
    )
    try:
        loc = resolver.resolve_latest(
            brand="oneplus", adapter_id="oneplus", model_code="PJX110", display_name="OnePlus Ace 3 Pro", allow_index=False
        )
        # Walked through all 4 chain steps + 5th probe hitting 2004 stop (not truncated below snapshot version)
        expected_visited = list(steps_map.keys()) + ["PJX110_11.F.18_2180_202610152246"]
        assert visited == expected_visited, f"chain stopped early: {visited}"
        assert loc.version_label == "PJX110_17.0.1.200(CN01)"  # snapshot 17.0.1.200 still higher, never downgraded
        assert "PJX110_16.0.5.1301(CN01)" in (loc.official_refresh_status or "")
        assert "最终采用版本 PJX110_17.0.1.200(CN01)" in (loc.official_refresh_status or "")
    finally:
        resolver.close()
        index_client.close()
        cdn_client.close()



# ------------------------------------------------ list-versions link & limit fixes
def test_extract_oplus_links_supports_direct_official_zip_and_filters_signed() -> None:
    from ota_atlas.core.latest import _extract_oplus_links

    direct = "https://gauss-componentotacostmanual-cn.allawnfs.com/remove-abc/component-ota/24/10/24/xyz.zip"
    # 1) downloadCheck preferred when both exist
    dc = "https://component-ota-cn.allawntech.com/downloadCheck?c=abc123&p=def456"
    assert _extract_oplus_links(f"{direct}\n{dc}") == [dc]
    # 2) direct official zip without Expires is extracted
    assert _extract_oplus_links(direct + "\n") == [direct]
    # 3) signed / Expires short-TTL links are rejected
    assert _extract_oplus_links(direct + "?Expires=1720000000&Signature=abcdef") == []
    # 4) non-official hosts are rejected
    assert _extract_oplus_links("https://evil-mirror.example.com/fake.zip") == []


def test_list_versions_returns_all_11_mixed_links_and_honors_limit_zero(tmp_path: Path) -> None:
    versions = [
        "17.0.1.200(CN01)", "16.0.5.1301(CN01)", "16.0.5.1001(CN01)", "16.0.5.701(CN01)",
        "16.0.3.501(CN01)", "16.0.3.500(CN01)", "16.0.2.400(CN01)", "16.0.1.301(CN01)",
        "15.0.0.861(CN01)", "15.0.0.500(CN01)", "14.1.0.510(CN01)",
    ]
    paths = [f"links/一加ACE3PRO/PJX110_{v}.txt" for v in versions]
    direct_older = {
        "15.0.0.861(CN01)": "https://gauss-componentotacostmanual-cn.allawnfs.com/remove-a/component-ota/25/10/13/a.zip",
        "15.0.0.500(CN01)": "https://gauss-componentotacostmanual-cn.allawnfs.com/remove-b/component-ota/25/01/15/b.zip",
        "14.1.0.510(CN01)": "https://gauss-componentotacostmanual-cn.allawnfs.com/remove-c/component-ota/24/10/24/c.zip",
    }

    def fake_fetch(repo: str, branch: str, path: str, **kw: Any) -> tuple[str, str]:
        ver = path.split("/")[-1][len("PJX110_"):-4]
        if ver in direct_older:
            return direct_older[ver], "mock"
        return f"https://component-ota-cn.allawntech.com/downloadCheck?c={len(ver)}ab&p={ver[:2]}cd", "mock"

    snap_file = tmp_path / "empty_snap.json"
    snap_file.write_text('{"oplus": {}, "xiaomi": {}}', encoding="utf-8")
    rt, cdn_client = _make_runtime({})
    index_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="")))
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client, sleep_fn=lambda _: None)
    resolver._oplus_index_paths = lambda: (list(paths), False)  # type: ignore[method-assign]
    resolver._fetch_github_file_text = fake_fetch  # type: ignore[method-assign]
    try:
        items, notes = resolver.list_versions(adapter_id="oneplus", model_code="PJX110", region="cn", limit=20)
        assert len(items) == 11
        labels = [it.version_label for it in items]
        assert "PJX110_14.1.0.510(CN01)" in labels and "PJX110_15.0.0.500(CN01)" in labels
        assert items[0].version_label == "PJX110_17.0.1.200(CN01)" and items[0].recommended is True
        old_item = next(it for it in items if it.version_label == "PJX110_14.1.0.510(CN01)")
        assert old_item.url == direct_older["14.1.0.510(CN01)"]

        items_zero, _ = resolver.list_versions(adapter_id="oneplus", model_code="PJX110", region="cn", limit=0)
        assert len(items_zero) == 11

        items_five, _ = resolver.list_versions(adapter_id="oneplus", model_code="PJX110", region="cn", limit=5)
        assert len(items_five) == 5
    finally:
        resolver.close()
        index_client.close()
        cdn_client.close()
