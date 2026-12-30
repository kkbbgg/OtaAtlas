from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_payload import build_synthetic_package, build_zip  # noqa: E402

from ota_atlas.cli.main import app  # noqa: E402
from ota_atlas.core.catalog import CatalogService  # noqa: E402
from ota_atlas.core.errors import InvalidQueryError  # noqa: E402
from ota_atlas.core.latest import LatestLookupError, LocatedPackage, VersionListItem  # noqa: E402
from ota_atlas.payload.source import open_payload_from_local  # noqa: E402

runner = CliRunner()


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


class _TTYStringIO(io.StringIO):
    """StringIO that advertises itself as an interactive terminal for tests."""

    def isatty(self) -> bool:
        return True


class _MemoryStore:
    def __init__(self) -> None:
        self.kv: dict[str, Any] = {}
        self.history_added: list[Any] = []

    def get_kv(self, key: str) -> Any:
        return self.kv.get(key)

    def set_kv(self, key: str, value: Any) -> None:
        self.kv[key] = value

    def add_history(self, **kwargs: Any) -> None:
        self.history_added.append(kwargs)

    def get_history(self, *_args: Any, **_kwargs: Any) -> list:
        return []


class FakeLatestResolver:
    """Controllable resolver; records every call so tests can assert no-download / no-lookup."""

    instances: list["FakeLatestResolver"] = []

    def __init__(self) -> None:
        self.resolve_calls: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.next_result: LocatedPackage | None = None
        self.raise_error: Exception | None = None
        self.list_items: list[VersionListItem] = []
        self.closed = False
        FakeLatestResolver.instances.append(self)

    def resolve_latest(self, **kwargs: Any) -> LocatedPackage:
        self.resolve_calls.append(kwargs)
        if self.raise_error is not None:
            raise self.raise_error
        assert self.next_result is not None
        return self.next_result

    def list_versions(self, **kwargs: Any) -> tuple[list[VersionListItem], list[str]]:
        self.list_calls.append(kwargs)
        return list(self.list_items), ["只读列表测试备注"]

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    """Isolated runtime wired with the real catalog and real synthetic OTA payload zip."""
    FakeLatestResolver.instances.clear()
    import ota_atlas.cli.main as cli_mod

    catalog_dir = Path(__file__).resolve().parents[1] / "data" / "catalog"
    store = _MemoryStore()

    payload_bytes, expected_blobs = build_synthetic_package()
    zip_bytes = build_zip(payload_bytes)
    local_zip = tmp_path / "synthetic_full.zip"
    local_zip.write_bytes(zip_bytes)

    extracted_dir = tmp_path / "extracted"
    downloads_dir = tmp_path / "downloads"
    settings = SimpleNamespace(
        extracted_path=extracted_dir,
        downloads_path=downloads_dir,
        root_path=tmp_path,
    )

    class _FakeNaming:
        def plan_for_link(self, resolved: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(filename="OnePlus_Ace_3_Pro_PJX110_17.0.1.200_CN01.zip", fallback=False, reason="")

        def plan_for_package(self, package: Any) -> Any:
            return SimpleNamespace(filename="pkg.zip", fallback=False, reason="")

        def plan_original(self, fn: str) -> Any:
            return SimpleNamespace(filename=fn, fallback=False, reason="")

    class _FakeResolverService:
        def __init__(self) -> None:
            self.seen_targets: list[str] = []

        def resolve_text(self, text: str) -> Any:
            self.seen_targets.append(text)
            return SimpleNamespace(
                resolved=SimpleNamespace(
                    url="https://cdn.allawntech.com/fake_pkg.zip?Expires=9999",
                    source_link=text,
                    filename="fake_pkg.zip",
                    required_headers={},
                    size_bytes=len(zip_bytes),
                    expires_at=None,
                    ttl_seconds=600,
                ),
                brand=None,
            )

    resolver_svc = _FakeResolverService()
    rt = SimpleNamespace(
        catalog=CatalogService(catalog_dir),
        store=store,
        settings=settings,
        resolver=resolver_svc,
        naming=_FakeNaming(),
        query=SimpleNamespace(last_package=lambda pid: None),
        close=lambda: None,
    )

    monkeypatch.setattr(cli_mod, "_runtime", lambda: rt)
    monkeypatch.setattr(
        cli_mod,
        "_make_latest_resolver",
        lambda _rt: FakeLatestResolver(),
    )

    # Route _open_payload's remote branch to our real local synthetic zip so real extraction runs.
    def fake_open_payload(rt_arg: Any, source: str | None, package_id: str | None, progress: Any = None):
        assert package_id is None
        opened = open_payload_from_local(local_zip)
        return opened, (source or "local")

    monkeypatch.setattr(cli_mod, "_open_payload", fake_open_payload)

    holder: dict[str, Any] = {
        "rt": rt,
        "store": store,
        "resolver_svc": resolver_svc,
        "expected_blobs": expected_blobs,
        "local_zip": local_zip,
        "extracted_dir": extracted_dir,
        "cli_mod": cli_mod,
    }
    return holder


def _loc_for(model_code: str = "PJX110", version: str = "PJX110_17.0.1.200(CN01)", origin: str = "社区实时索引") -> LocatedPackage:
    return LocatedPackage(
        brand="oneplus",
        adapter_id="oneplus",
        model_code=model_code,
        display_name="OnePlus Ace 3 Pro" if model_code == "PJX110" else "OnePlus Ace 7 Pro",
        chinese_name="一加 Ace 3 Pro" if model_code == "PJX110" else "一加 Ace 7 Pro",
        region="cn",
        source_url=f"https://component-ota-cn.allawntech.com/downloadCheck?c=mock&p=1&s={model_code}",
        version_label=version,
        size_bytes=10_123_456_789,
        origin_type=origin,
        origin_detail="测试模拟定位详情",
        index_attempted=True,
        index_status="模拟实时社区索引",
    )


def _install_loc(cli_env: dict[str, Any], loc: LocatedPackage | None, monkeypatch) -> FakeLatestResolver:
    loc = loc or _loc_for()
    fake = _make_preloaded_resolver(loc)
    monkeypatch.setattr(cli_env["cli_mod"], "_make_latest_resolver", lambda _rt: fake)
    return fake


def _make_preloaded_resolver(loc: LocatedPackage) -> FakeLatestResolver:
    r = FakeLatestResolver()
    r.next_result = loc
    return r


# --------------------------------------------------------------- help & mutex
def test_help_exposes_device_options() -> None:
    for cmd in ("download", "extract", "parts"):
        res = runner.invoke(app, [cmd, "--help"])
        assert res.exit_code == 0
        out = _strip_ansi(res.output)
        assert "--device" in out
        assert "--yes" in out
        if cmd == "download":
            assert "--list-versions" in out


@pytest.mark.parametrize(
    "args",
    [
        ["download", "--device", "PJX110", "https://example.com/x.zip"],
        ["download", "--device", "PJX110", "--package-id", "abc"],
        ["download", "--list-versions"],
        ["download", "--list-versions", "--device", "PJX110", "https://example.com/x.zip"],
        ["extract", "--device", "PJX110", "https://example.com/x.zip", "-p", "boot"],
        ["extract", "--device", "PJX110"],  # missing -p / --all
        ["parts", "--device", "PJX110", "--package-id", "abc"],
    ],
)
def test_mutex_and_usage_errors_exit_code_2(args: list[str]) -> None:
    res = runner.invoke(app, args)
    assert res.exit_code == 2, res.output


# -------------------------------------------------------- fuzzy confirmation
def test_exact_normalized_input_proceeds_non_tty(cli_env: dict[str, Any], monkeypatch) -> None:
    loc = _loc_for()
    fake = _install_loc(cli_env, loc, monkeypatch)
    res = runner.invoke(app, ["extract", "--device", "一加ace3pro", "-p", "boot,init_boot", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["located"]["version_label"] == "PJX110_17.0.1.200(CN01)"
    assert data["located"]["model_code"] == "PJX110"
    assert len(data["results"]) == 2
    # Real bytes verified from synthetic payload!
    for r in data["results"]:
        written = Path(r["path"]).read_bytes()
        assert written == cli_env["expected_blobs"][r["partition"]]
    assert len(fake.resolve_calls) == 1
    assert fake.resolve_calls[0]["model_code"] == "PJX110"


def test_fuzzy_input_non_tty_without_yes_blocked_with_candidates(cli_env: dict[str, Any], monkeypatch) -> None:
    fake = _install_loc(cli_env, _loc_for(), monkeypatch)
    res = runner.invoke(app, ["extract", "--device", "一加ace3pro手滑", "-p", "boot", "--json"])
    assert res.exit_code == 1, res.output
    data = json.loads(res.stdout)
    assert data["ok"] is False
    assert data["error"]["code"] == "invalid_query"
    cands = data["error"]["details"]["candidates"]
    assert cands[0]["codename"] == "PJX110"
    # Never attempted to locate ROM when user has not confirmed!
    assert fake.resolve_calls == []


def test_fuzzy_input_with_yes_auto_confirms_top(cli_env: dict[str, Any], monkeypatch) -> None:
    fake = _install_loc(cli_env, _loc_for(), monkeypatch)
    res = runner.invoke(app, ["extract", "--device", "1加ace3pro手滑", "--yes", "-p", "boot", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["results"][0]["partition"] == "boot"
    assert len(fake.resolve_calls) == 1


def test_fuzzy_input_tty_confirm_no_cancels_before_network(cli_env: dict[str, Any], monkeypatch) -> None:
    fake = _install_loc(cli_env, _loc_for(), monkeypatch)
    monkeypatch.setattr(cli_env["cli_mod"], "_is_interactive_stdin", lambda: True)
    res = runner.invoke(app, ["extract", "--device", "一加ace3pro手滑", "-p", "boot"], input="n\n")
    assert res.exit_code == 1, res.output
    assert "已取消操作" in _strip_ansi(res.output)
    assert fake.resolve_calls == []


def test_fuzzy_input_tty_select_second_candidate_by_number(cli_env: dict[str, Any], monkeypatch) -> None:
    # Mock find_candidates to return two known candidates so index=2 is deterministic.
    real_find = cli_env["rt"].catalog.find_candidates

    def fake_find(query: str, **kwargs: Any):
        if query == "测试双候选":
            cands = real_find("一加 Ace 3 Pro", **kwargs)
            other = real_find("一加 Ace 7 Pro", **kwargs)
            return [cands[0], other[0]]
        return real_find(query, **kwargs)

    monkeypatch.setattr(cli_env["rt"].catalog, "find_candidates", fake_find)
    loc2 = _loc_for(model_code="PMS110", version="PMS110_17.0.2.301(CN01)")
    loc2.display_name = "OnePlus Ace 7 Pro"
    fake = _install_loc(cli_env, loc2, monkeypatch)

    # JSON mode is non-interactive by contract -> non-unique fuzzy without --yes exits 1.
    res = runner.invoke(app, ["parts", "--device", "测试双候选", "--json"])
    assert res.exit_code == 1

    # Non-TTY pipe feeding "2\n" without a real terminal must NOT auto-confirm.
    monkeypatch.setattr(cli_env["cli_mod"], "_is_interactive_stdin", lambda: False)
    res_pipe = runner.invoke(app, ["parts", "--device", "测试双候选"], input="2\n")
    assert res_pipe.exit_code == 1, res_pipe.output
    assert fake.resolve_calls == []

    # Interactive terminal + user enters 2 -> selects second candidate.
    monkeypatch.setattr(cli_env["cli_mod"], "_is_interactive_stdin", lambda: True)
    res2 = runner.invoke(app, ["parts", "--device", "测试双候选"], input="2\n")
    assert res2.exit_code == 0, res2.output
    assert fake.resolve_calls[0]["model_code"] == "PMS110"


def test_exact_tty_prompt_confirm_yes(cli_env: dict[str, Any], monkeypatch) -> None:
    fake = _install_loc(cli_env, _loc_for(), monkeypatch)
    monkeypatch.setattr(cli_env["cli_mod"], "_is_interactive_stdin", lambda: True)
    res = runner.invoke(app, ["parts", "--device", "PJX110"], input="y\n")
    assert res.exit_code == 0, res.output
    assert len(fake.resolve_calls) == 1


# ------------------------------------------------------------- --list-versions
def test_list_versions_never_downloads_and_needs_no_confirmation_even_fuzzy(cli_env: dict[str, Any], monkeypatch) -> None:
    FakeLatestResolver.instances.clear()
    loc = _loc_for()
    fake = _install_loc(cli_env, loc, monkeypatch)
    fake.list_items = [
        VersionListItem(
            version_label="PJX110_17.0.1.200(CN01)",
            url="https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=1&s=latest",
            size_bytes=10_000_000_000,
            region="cn",
            source="实时社区索引 (oplusrom)",
            recommended=True,
        ),
        VersionListItem(
            version_label="PJX110_16.0.5.1301(CN01)",
            url="https://component-ota-cn.allawntech.com/downloadCheck?c=2&p=2&s=older",
            size_bytes=9_500_000_000,
            region="cn",
            source="内置官方快照",
            recommended=False,
        ),
    ]

    class ForbiddenDownloader:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            raise AssertionError("--list-versions must never instantiate Downloader")

    monkeypatch.setattr(cli_env["cli_mod"], "Downloader", ForbiddenDownloader)

    # Human readable (fuzzy input, no --yes) -> succeeds read-only
    res = runner.invoke(app, ["download", "--device", "一加ace3pro手滑", "--list-versions"])
    assert res.exit_code == 0, res.output
    out = _strip_ansi(res.output)
    assert "PJX110_17.0.1.200(CN01)" in out
    assert "17.0.1.200" in out and "downloadCheck" in out
    assert fake.resolve_calls == []

    # JSON mode pure JSON
    res_json = runner.invoke(app, ["download", "--device", "一加 Ace 3 Pro", "--list-versions", "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.stdout)
    assert data["ok"] is True
    assert data["recommended_version"] == "PJX110_17.0.1.200(CN01)"
    assert data["count"] == 2


# ------------------------------------------------------- download & --extract
def test_download_by_device_uses_located_url_and_optional_local_extract(cli_env: dict[str, Any], monkeypatch) -> None:
    loc = _loc_for(version="PJX110_17.0.1.200(CN01)")
    _install_loc(cli_env, loc, monkeypatch)

    from ota_atlas.core.models import DownloadResult

    class FakeDownloader:
        def __init__(self, _settings: Any) -> None:
            pass

        def download(self, **kwargs: Any) -> DownloadResult:
            assert kwargs["url"] == "https://cdn.allawntech.com/fake_pkg.zip?Expires=9999"
            dest = cli_env["local_zip"]
            return DownloadResult(
                path=str(dest),
                filename=dest.name,
                bytes_downloaded=dest.stat().st_size,
                total_bytes=dest.stat().st_size,
                sha256=None,
                md5=None,
                verified=False,
                resumed=False,
                elapsed_seconds=0.5,
                url=kwargs["url"],
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_env["cli_mod"], "Downloader", FakeDownloader)
    res = runner.invoke(
        app,
        ["download", "--device", "一加Ace3Pro", "--extract", "boot,init_boot", "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["located"]["version_label"] == "PJX110_17.0.1.200(CN01)"
    assert len(data["extract_results"]) == 2
    for r in data["extract_results"]:
        assert Path(r["path"]).read_bytes() == cli_env["expected_blobs"][r["partition"]]
    # Also recorded to history
    assert cli_env["rt"].resolver.seen_targets == [loc.source_url]


def test_parts_by_device_json_contains_partitions_and_located(cli_env: dict[str, Any], monkeypatch) -> None:
    _install_loc(cli_env, _loc_for(), monkeypatch)
    res = runner.invoke(app, ["parts", "--device", "PJX110", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["located"]["model_code"] == "PJX110"
    names = {p["name"] for p in data["partitions"]}
    assert {"boot", "init_boot"}.issubset(names)


def test_locate_failure_clean_error_json(cli_env: dict[str, Any], monkeypatch) -> None:
    fake = _install_loc(cli_env, _loc_for(), monkeypatch)
    fake.raise_error = LatestLookupError("未能定位到可用官方全量包（测试）", hint="检查网络后重试")
    res = runner.invoke(app, ["download", "--device", "一加 Ace 3 Pro", "--json"])
    assert res.exit_code == 1
    data = json.loads(res.stdout)
    assert data["ok"] is False
    assert data["error"]["code"] == "latest_lookup_failed"
    assert "未能定位到可用官方全量包" in data["error"]["message"]


def test_brand_filter_and_redmi_mapping(cli_env: dict[str, Any], monkeypatch) -> None:
    # Redmi K90 maps to brand 'xiaomi' adapter with redmi brand label handled cleanly
    fake = _install_loc(cli_env, _loc_for(model_code="annibale", version="OS3.0.2.0.WPKCNXM"), monkeypatch)
    loc = fake.next_result
    assert loc is not None
    loc.display_name = "Redmi K90"
    loc.chinese_name = "红米 K90"
    res = runner.invoke(app, ["parts", "--device", "红米k90", "--yes", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["located"]["model_code"] == "annibale"
    assert fake.resolve_calls[0]["adapter_id"] == "xiaomi"


def test_list_versions_limit_and_save_links(cli_env: dict[str, Any], monkeypatch, tmp_path: Path) -> None:
    fake = _install_loc(cli_env, _loc_for(), monkeypatch)
    fake.list_items = [
        VersionListItem(
            version_label=f"PJX110_16.0.1.{100+i}(CN01)",
            url=f"https://component-ota-cn.allawntech.com/downloadCheck?c=item{i}&p=abc{i}",
            size_bytes=9_000_000_000 + i,
            region="cn",
            source="实时社区索引 (oplusrom)",
            recommended=(i == 0),
        )
        for i in range(6)
    ]

    class ForbiddenDownloader:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            raise AssertionError("--list-versions must never instantiate Downloader")

    monkeypatch.setattr(cli_env["cli_mod"], "Downloader", ForbiddenDownloader)

    # 1. Default limit is 20 when not specified; pass -n 2 truncates strictly to 2
    res = runner.invoke(app, ["download", "--device", "PJX110", "--list-versions", "-n", "2"])
    assert res.exit_code == 0, res.output
    assert fake.list_calls[-1]["limit"] == 2
    out = _strip_ansi(res.output)
    assert "PJX110_16.0.1.100(CN01)" in out and "PJX110_16.0.1.101(CN01)" in out
    assert "PJX110_16.0.1.102(CN01)" not in out

    # 2. -n 0 lists all (passes limit=0 to engine and never slices to 0)
    res_all = runner.invoke(app, ["download", "--device", "PJX110", "--list-versions", "--limit", "0"])
    assert res_all.exit_code == 0, res_all.output
    assert fake.list_calls[-1]["limit"] == 0
    out_all = _strip_ansi(res_all.output)
    for i in range(6):
        assert f"PJX110_16.0.1.{100+i}(CN01)" in out_all

    # 3. --save-links exports every single version with full unbroken URL line by line
    out_file = tmp_path / "sub" / "ace3pro_links.txt"
    res_save = runner.invoke(app, ["download", "--device", "PJX110", "--list-versions", "-n", "0", "--save-links", str(out_file), "--json"])
    assert res_save.exit_code == 0, res_save.output
    data = json.loads(res_save.stdout)
    assert data["count"] == 6
    assert data["saved_links_file"] == str(out_file.resolve())
    text = out_file.read_text(encoding="utf-8")
    for i in range(6):
        assert f"{i+1}. PJX110_16.0.1.{100+i}(CN01)" in text
        assert f"https://component-ota-cn.allawntech.com/downloadCheck?c=item{i}&p=abc{i}\n" in text

    # 4. Negative limit -> exit 2; --limit/--save-links without --list-versions -> exit 2
    assert runner.invoke(app, ["download", "--device", "PJX110", "--list-versions", "-n", "-1"]).exit_code == 2
    assert runner.invoke(app, ["download", "--device", "PJX110", "--limit", "5", "--yes"]).exit_code == 2
    assert runner.invoke(app, ["download", "--device", "PJX110", "--save-links", str(out_file), "--yes"]).exit_code == 2
