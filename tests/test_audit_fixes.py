"""Regression tests for real-network audit fixes (brand/region guards, index fetch, list dedup, query warnings).

All tests are offline, cross-platform, and isolated via tmp_path.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import ota_atlas.cli.main as cli_mod
from ota_atlas.core.catalog import CatalogService
from ota_atlas.core.latest import LatestPackageResolver, _xiaomi_entry_region
from ota_atlas.core.models import DeviceQuery, OtaPackage, QueryResult, ResolvedLink, utcnow
from ota_atlas.core.services import QueryService

runner = CliRunner()


# --------------------------------------------------------------------- helpers
class _MemStore:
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

    def add_history(self, **kwargs: Any) -> None:
        pass


def _make_cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    entries = [
        {
            "brand": "oneplus",
            "codename": "PJX110",
            "primary_name": "OnePlus Ace 3 Pro",
            "names": ["OnePlus Ace 3 Pro", "一加 Ace 3 Pro"],
            "aliases": ["一加Ace3Pro", "ace3pro"],
            "regions": ["cn"],
        },
        {
            "brand": "oppo",
            "codename": "PLS120",
            "primary_name": "OPPO A6",
            "names": ["OPPO A6"],
            "aliases": [],
            "regions": ["cn"],
        },
        {
            "brand": "oppo",
            "codename": "CPH2831",
            "primary_name": "OPPO A6",
            "names": ["OPPO A6"],
            "aliases": [],
            "regions": ["global"],
        },
    ]
    (catalog_dir / "devices.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")

    settings = SimpleNamespace(
        extracted_path=tmp_path / "extracted",
        downloads_path=tmp_path / "downloads",
        root=tmp_path,
    )
    store = _MemStore()

    class _FakeResolverService:
        def resolve_text(self, text: str) -> Any:
            return SimpleNamespace(
                resolved=SimpleNamespace(
                    url="https://cdn.allawntech.com/fake.zip",
                    source_link=text,
                    filename="fake.zip",
                    required_headers={},
                    size_bytes=12345,
                    expires_at=None,
                    ttl_seconds=600,
                ),
                brand=None,
            )

    from ota_atlas.core.latest import LocatedPackage

    loc = LocatedPackage(
        brand="oneplus",
        adapter_id="oneplus",
        model_code="PJX110",
        display_name="OnePlus Ace 3 Pro",
        chinese_name="一加 Ace 3 Pro",
        region="cn",
        source_url="https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=2",
        version_label="PJX110_17.0.1.200(CN01)",
        origin_type="测试",
        origin_detail="测试定位",
    )

    class _FakeLatestResolver:
        def __init__(self) -> None:
            self.list_calls: list[dict[str, Any]] = []

        def resolve_latest(self, **kwargs: Any) -> Any:
            return loc

        def list_versions(self, **kwargs: Any) -> tuple[list[Any], list[str]]:
            self.list_calls.append(kwargs)
            return [], []

        def close(self) -> None:
            pass

    fake_latest = _FakeLatestResolver()
    fake_naming = SimpleNamespace(
        plan_for_link=lambda resolved, **kw: SimpleNamespace(filename=resolved.filename or "fake.zip", fallback=False, reason=""),
        plan_for_package=lambda pkg: SimpleNamespace(filename=pkg.filename or "pkg.zip", fallback=False, reason=""),
        plan_original=lambda fn: SimpleNamespace(filename=fn, fallback=False, reason=""),
    )
    rt = SimpleNamespace(
        catalog=CatalogService(catalog_dir),
        store=store,
        settings=settings,
        resolver=_FakeResolverService(),
        naming=fake_naming,
        query=SimpleNamespace(last_package=lambda pid: None),
        close=lambda: None,
    )
    monkeypatch.setattr(cli_mod, "_runtime", lambda: rt)
    monkeypatch.setattr(cli_mod, "_make_latest_resolver", lambda _rt: fake_latest)
    return {"rt": rt, "latest": fake_latest, "loc": loc, "tmp_path": tmp_path}


# --------------------------------------------------------- brand / region guards
@pytest.mark.parametrize("cmd", ["download", "parts", "extract"])
def test_invalid_brand_filter_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cmd: str) -> None:
    _make_cli_env(monkeypatch, tmp_path)
    args = [cmd, "-d", "PJX110", "--brand", "apple", "--json"]
    if cmd == "download":
        args.append("--list-versions")
    if cmd == "extract":
        args.extend(["-p", "boot"])
    res = runner.invoke(cli_mod.app, args)
    assert res.exit_code == 1, res.output
    data = json.loads(res.stdout)
    assert data["ok"] is False
    assert data["error"]["code"] == "invalid_query"
    assert "不支持的品牌参数" in data["error"]["message"]


def test_brand_conflict_with_exact_known_model_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _make_cli_env(monkeypatch, tmp_path)
    res = runner.invoke(
        cli_mod.app,
        ["download", "-d", "PJX110", "--brand", "redmi", "--list-versions", "--json"],
    )
    assert res.exit_code == 1, res.output
    data = json.loads(res.stdout)
    assert data["error"]["code"] == "invalid_query"
    assert "不一致" in data["error"]["message"]
    # Must not have queried any version index under the mismatched brand
    assert env["latest"].list_calls == []


def test_overseas_only_model_auto_region_and_cph_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _make_cli_env(monkeypatch, tmp_path)

    # Overseas-only model code CPH2831 (regions=['global']) must NOT become oneplus/cn.
    res = runner.invoke(cli_mod.app, ["download", "-d", "CPH2831", "--list-versions", "--json"])
    assert res.exit_code == 0, res.output
    dev = json.loads(res.stdout)["device"]
    assert dev["brand"] == "oppo"
    assert dev["model_code"] == "CPH2831"
    assert dev["region"] == "global"
    assert dev["display_name"] == "OPPO A6"

    # Domestic-first when multiple regional entries share the display name.
    res_cn = runner.invoke(cli_mod.app, ["download", "-d", "OPPO A6", "--list-versions", "--json"])
    assert res_cn.exit_code == 0, res_cn.output
    dev_cn = json.loads(res_cn.stdout)["device"]
    assert dev_cn["model_code"] == "PLS120"
    assert dev_cn["region"] == "cn"

    # Explicit -r short option is respected strictly.
    res_explicit = runner.invoke(cli_mod.app, ["download", "-d", "OPPO A6", "--region", "global", "--list-versions", "--json"])
    assert res_explicit.exit_code == 0, res_explicit.output
    assert json.loads(res_explicit.stdout)["device"]["region"] == "global"

    res_explicit_cn = runner.invoke(cli_mod.app, ["download", "-d", "CPH2831", "-r", "cn", "--list-versions", "--json"])
    assert res_explicit_cn.exit_code == 0, res_explicit_cn.output
    assert json.loads(res_explicit_cn.stdout)["device"]["region"] == "cn"

    # Unlisted CPH-prefixed model code defaults to oppo rather than oneplus.
    res_new = runner.invoke(cli_mod.app, ["download", "-d", "CPH9999", "--list-versions", "--json"])
    assert res_new.exit_code == 0, res_new.output
    dev_new = json.loads(res_new.stdout)["device"]
    assert dev_new["brand"] == "oppo"
    assert dev_new["model_code"] == "CPH9999"


# ------------------------------------------------------------------- probe JSON
def test_probe_json_includes_located_info(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _make_cli_env(monkeypatch, tmp_path)

    class _FakeDownloader:
        def __init__(self, _settings: Any) -> None:
            pass

        def probe(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "status": 200,
                "host": "https://cdn.allawntech.com",
                "total_size": 12345,
                "accept_ranges": True,
                "etag": "abc",
                "last_modified": None,
            }

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_mod, "Downloader", _FakeDownloader)

    res = runner.invoke(cli_mod.app, ["download", "-d", "PJX110", "--probe", "--yes", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["status"] == 200 and data["total_size"] == 12345
    assert data["located"]["version_label"] == "PJX110_17.0.1.200(CN01)"
    assert data["located"]["model_code"] == "PJX110"

    # Plain URL probe keeps original compact schema (no synthetic located field).
    res_url = runner.invoke(
        cli_mod.app,
        ["download", "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=2", "--probe", "--json"],
    )
    assert res_url.exit_code == 0, res_url.output
    data_url = json.loads(res_url.stdout)
    assert data_url["status"] == 200 and "located" not in data_url


# ------------------------------------------------------------- list_versions
def test_oplus_list_no_refetch_failed_txt_and_dedup_region_suffix(tmp_path: Path) -> None:
    paths = [
        "links/ACE3PRO/PJX110_17.0.1.200.txt",
        "links/ACE3PRO/PJX110_16.0.5.1301(CN01).txt",
        "links/ACE3PRO/PJX110_16.0.5.1001(CN01).txt",
    ]
    # Live index has 17.0.1.200 without "(CN01)", while snapshot has it with "(CN01)".
    dc_v1 = "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=v1"
    dc_v3 = "https://component-ota-cn.allawntech.com/downloadCheck?c=3&p=v3"
    snap_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=s&p=snap"
    snap_file = tmp_path / "snap.json"
    snap_file.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-30T00:00:00Z",
                "oplus": {
                    "PJX110": [
                        {
                            "url": snap_url,
                            "version_label": "PJX110_17.0.1.200(CN01)",
                            "region": "cn",
                            "origin": "snapshot",
                        }
                    ]
                },
                "xiaomi": {},
            }
        ),
        encoding="utf-8",
    )

    fetch_counts: dict[str, int] = {}

    rt = SimpleNamespace(store=_MemStore(), http=SimpleNamespace(client=None), resolver=None, query=None)
    index_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(404)))
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client)
    resolver._oplus_index_paths = lambda: (list(paths), False)  # type: ignore[method-assign]

    def fake_fetch(repo: str, branch: str, path: str, **kw: Any) -> tuple[str, str]:
        fetch_counts[path] = fetch_counts.get(path, 0) + 1
        if path.endswith("17.0.1.200.txt"):
            return dc_v1, "mock"
        if path.endswith("16.0.5.1001(CN01).txt"):
            return dc_v3, "mock"
        # 16.0.5.1301 txt exists but contains no valid link
        return "no link here", "mock"

    resolver._fetch_github_file_text = fake_fetch  # type: ignore[method-assign]
    try:
        items, _notes = resolver.list_versions(adapter_id="oneplus", model_code="PJX110", region="cn", limit=20)
        labels = [it.version_label for it in items]
        # 16.0.5.1301 was already prefetched and has no link -> must NOT be fetched a second time.
        assert fetch_counts["links/ACE3PRO/PJX110_16.0.5.1301(CN01).txt"] == 1
        # Snapshot's PJX110_17.0.1.200(CN01) has the same numeric version as live 17.0.1.200 -> deduplicated.
        assert labels == ["PJX110_17.0.1.200", "PJX110_16.0.5.1001(CN01)"]
        assert items[0].url == dc_v1 and items[0].recommended is True
    finally:
        resolver.close()
        index_client.close()


def test_xiaomi_list_labels_real_region_on_cross_region_fallback(tmp_path: Path) -> None:
    snap_file = tmp_path / "empty_snap.json"
    snap_file.write_text('{"oplus": {}, "xiaomi": {}}', encoding="utf-8")
    yml_text = (
        "- codename: houji\n"
        "  branch: Stable\n"
        "  method: Recovery\n"
        "  version: OS2.0.1.0.XOMMIXM\n"
        "  link: https://cdnorg.d.miui.com/OS2.0.1.0.XOMMIXM/houji-ota_full.zip\n"
        "  region: Global\n"
    )
    rt = SimpleNamespace(store=_MemStore(), http=SimpleNamespace(client=None), resolver=None, query=None)
    index_client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=yml_text))
    )
    resolver = LatestPackageResolver(rt, snapshot_path=snap_file, client=index_client)
    try:
        items, notes = resolver.list_versions(adapter_id="xiaomi", model_code="houji", region="cn", limit=20)
        assert len(items) == 1
        assert items[0].version_label == "OS2.0.1.0.XOMMIXM"
        # Fallback listed a Global (MIXM) package while cn was requested: label must be real region.
        assert items[0].region == "global"
        assert items[0].region != "other"
    finally:
        resolver.close()
        index_client.close()

    # Pure helper sanity across suffixes and region field fallback.
    assert _xiaomi_entry_region({"version": "OS4.0.1.0.XOCCNXM"}, "global") == "cn"
    assert _xiaomi_entry_region({"version": "OS4.0.1.0.XOCEUXM"}, "cn") == "eu"
    assert _xiaomi_entry_region({"version": "custom-ver", "region": "India"}, "cn") == "in"
    assert _xiaomi_entry_region({"version": "custom-ver"}, "cn") == "cn"


# ------------------------------------------------------- github fetch priority
def test_fetch_github_file_text_prefers_jsdelivr_then_raw() -> None:
    seen: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="body-content")

    rt = SimpleNamespace(store=_MemStore(), http=SimpleNamespace(client=None), resolver=None, query=None)
    client = httpx.Client(transport=httpx.MockTransport(ok_handler))
    resolver = LatestPackageResolver(rt, client=client)
    try:
        text, transport = resolver._fetch_github_file_text("owner/repo", "main", "data/latest.yml")
        assert text == "body-content"
        assert transport.startswith("jsDelivr CDN")
        assert len(seen) == 1 and "cdn.jsdelivr.net" in seen[0]
    finally:
        resolver.close()
        client.close()

    # Fallback to GitHub Raw when jsDelivr fails.
    seen_fallback: list[str] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_fallback.append(url)
        if "cdn.jsdelivr.net" in url:
            return httpx.Response(403, text="forbidden")
        return httpx.Response(200, text="raw-body")

    client2 = httpx.Client(transport=httpx.MockTransport(fallback_handler))
    resolver2 = LatestPackageResolver(rt, client=client2)
    try:
        text2, transport2 = resolver2._fetch_github_file_text("owner/repo", "main", "data/latest.yml")
        assert text2 == "raw-body"
        assert transport2.startswith("GitHub Raw")
        assert len(seen_fallback) == 2 and "cdn.jsdelivr.net" in seen_fallback[0] and "raw.githubusercontent.com" in seen_fallback[1]
    finally:
        resolver2.close()
        client2.close()


# ------------------------------------------------------------ query warnings
def _make_pkg(ota_version: str) -> OtaPackage:
    return OtaPackage(
        id=f"pkg-{ota_version[-4:]}",
        brand="xiaomi",
        model_code="houji",
        region="cn",
        ota_version=ota_version,
        download_url="https://cdnorg.d.miui.com/x.zip",
        filename="x.zip",
    )


def test_query_same_version_warning_live_and_cached() -> None:
    class _FakeAdapter:
        adapter_id = "xiaomi"
        brands = ("xiaomi",)

        def search(self, query: DeviceQuery, ctx: Any) -> list[OtaPackage]:
            # Simulate upstream returning the exact current version as LatestRom
            return [_make_pkg(query.current_version)]

    store = _MemStore()
    settings = SimpleNamespace(cache=SimpleNamespace(query_ttl_seconds=600))
    svc = QueryService(
        SimpleNamespace(for_brand=lambda b: _FakeAdapter()),
        store,  # type: ignore[arg-type]
        settings,  # type: ignore[arg-type]
        http=None,  # type: ignore[arg-type]
    )
    q = DeviceQuery(brand="xiaomi", model="houji", region="cn", current_version="OS2.0.210.0.VGQCNXM")

    r1 = svc.search(q, use_cache=True, refresh=True)
    assert r1.warnings and "当前版本一致" in r1.warnings[0]

    # Cached branch must produce the exact same warning
    r2 = svc.search(q, use_cache=True, refresh=False)
    assert r2.cached is True
    assert r2.warnings == r1.warnings

    # Upstream returns a genuinely newer version -> no warning
    class _NewerAdapter(_FakeAdapter):
        def search(self, query: DeviceQuery, ctx: Any) -> list[OtaPackage]:
            return [_make_pkg("OS2.0.215.0.VGQCNXM")]

    svc2 = QueryService(
        SimpleNamespace(for_brand=lambda b: _NewerAdapter()),
        _MemStore(),  # type: ignore[arg-type]
        settings,  # type: ignore[arg-type]
        http=None,  # type: ignore[arg-type]
    )
    r3 = svc2.search(q, use_cache=False)
    assert r3.warnings == []


def test_query_cli_prints_warnings_in_human_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    q = DeviceQuery(brand="xiaomi", model="houji", region="cn", current_version="OS2.0.210.0.VGQCNXM")
    qr = QueryResult(
        packages=[_make_pkg("OS2.0.210.0.VGQCNXM")],
        cached=False,
        fetched_at=utcnow(),
        adapter_id="xiaomi",
        warnings=["测试同版本警告：返回版本与输入一致"],
    )
    fake_rt = SimpleNamespace(
        query=SimpleNamespace(search=lambda *a, **k: qr),
        close=lambda: None,
    )
    monkeypatch.setattr(cli_mod, "_runtime", lambda: fake_rt)
    res = runner.invoke(
        cli_mod.app,
        ["query", "-b", "xiaomi", "-m", "houji", "-r", "cn", "-v", q.current_version],
    )
    assert res.exit_code == 0, res.output
    assert "测试同版本警告" in res.output


def test_pytest_cli_runs_never_write_repo_logs_or_var() -> None:
    """Running pytest directly from the repo checkout must not write repo var/ or logs/."""
    repo_root = Path(__file__).resolve().parents[1]
    repo_log = repo_root / "logs" / "ota.log"
    repo_db = repo_root / "var" / "ota.db"

    before_log = repo_log.read_bytes() if repo_log.exists() else None
    before_db_mtime = repo_db.stat().st_mtime_ns if repo_db.exists() else None

    # Invoke a real CLI command without overriding OTA_ATLAS_HOME (uses conftest isolation).
    res = runner.invoke(cli_mod.app, ["doctor", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    root_str = data["paths"]["root"]
    assert Path(root_str).resolve() != repo_root
    assert Path(data["paths"]["logs"]).resolve().is_relative_to(Path(root_str).resolve())

    after_log = repo_log.read_bytes() if repo_log.exists() else None
    after_db_mtime = repo_db.stat().st_mtime_ns if repo_db.exists() else None
    assert after_log == before_log, "pytest must never append to repository logs/ota.log"
    assert after_db_mtime == before_db_mtime, "pytest must never modify repository var/ota.db"
