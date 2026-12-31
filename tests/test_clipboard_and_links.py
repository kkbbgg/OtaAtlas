from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

import ota_atlas.cli.main as cli_mod
import ota_atlas.infra.clipboard as clip_mod
from ota_atlas.core.catalog import CatalogService
from ota_atlas.core.latest import VersionListItem
from ota_atlas.core.link_input import normalize_link_input
from ota_atlas.core.models import ResolveResult, ResolvedLink, utcnow
from ota_atlas.core.services import ResolveService
from ota_atlas.adapters import build_default_registry
from ota_atlas.infra.clipboard import ClipboardError

runner = CliRunner()

CDN_URL = "https://gauss-cdn.allawnfs.com/remove-abc123/component-ota/25/12/31/full_ace5pro.zip?Expires=2000000000&Signature=AbCdEf123456"


# ---------------------------------------------------------- normalize_link_input
def test_normalize_clean_url_unchanged_and_quiet():
    s, changed = normalize_link_input(CDN_URL)
    assert s == CDN_URL and changed is False
    s2, changed2 = normalize_link_input(f'  "{CDN_URL}"  ')
    assert s2 == CDN_URL and changed2 is False


def test_normalize_rejoins_hard_wrapped_lines():
    part = len(CDN_URL) // 2
    wrapped = f"{CDN_URL[:part]}\r\n     {CDN_URL[part:]}\r\n"
    s, changed = normalize_link_input(wrapped)
    assert s == CDN_URL and changed is True


def test_normalize_rejoins_from_bordered_table_cell():
    part = 80
    p1 = CDN_URL[:part]
    p2 = CDN_URL[part : part + 50]
    p3 = CDN_URL[part + 50 :]
    bordered = f"│ 直链  {p1}\n│       {p2}\n│       {p3}       │\n"
    s, changed = normalize_link_input(bordered)
    assert s == CDN_URL and changed is True


def test_normalize_does_not_merge_same_line_cli_flags_or_two_urls():
    # URL followed by space-separated flag on the SAME line: keep only URL token
    s, _ = normalize_link_input(f"{CDN_URL} --json")
    assert s == CDN_URL

    # Two different URLs pasted together: never squash them into one monster URL
    u1 = "https://gauss-cdn.allawnfs.com/a.zip?Expires=2000000000"
    u2 = "https://gauss-cdn.allawnfs.com/b.zip?Expires=2000000000"
    s2, _ = normalize_link_input(f"{u1}\n{u2}")
    assert s2 == u1


def test_normalize_extracts_url_from_prose_or_command():
    messy = 'ota resolve "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=2" --yes 说明'
    s, changed = normalize_link_input(messy)
    assert s == "https://component-ota-cn.allawntech.com/downloadCheck?c=1&p=2"
    assert changed is True


def test_resolve_service_cleans_linebreaks_and_still_enforces_domain(monkeypatch):
    http = SimpleNamespace(client=None)
    svc = ResolveService(build_default_registry(), http)  # type: ignore[arg-type]

    cut = 75
    wrapped = CDN_URL[:cut] + "\n     " + CDN_URL[cut:]
    res = svc.resolve_text(wrapped)
    assert isinstance(res, ResolveResult)
    assert res.resolved.url == CDN_URL

    with pytest.raises(Exception) as exc_info:
        svc.resolve_text("https://evil-unofficial.example.com/a.zip\n?x=1")
    assert getattr(exc_info.value, "code", None) == "invalid_query"


# ------------------------------------------------------------- clipboard module
def test_clipboard_posix_fallbacks(monkeypatch):
    monkeypatch.setattr(clip_mod.sys, "platform", "linux")
    monkeypatch.setattr(clip_mod.shutil, "which", lambda _name: None)
    with pytest.raises(ClipboardError) as e_set:
        clip_mod.set_clipboard_text("abc")
    assert e_set.value.code == "clipboard_error"
    with pytest.raises(ClipboardError):
        clip_mod.read_clipboard_text()

    # Simulate wl-copy / wl-paste present
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("input")))
        return SimpleNamespace(returncode=0, stdout=b"line1\nline2", stderr=b"")

    monkeypatch.setattr(clip_mod.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("wl-copy", "wl-paste") else None)
    monkeypatch.setattr(clip_mod.subprocess, "run", fake_run)
    clip_mod.set_clipboard_text("abc")
    assert calls[0][0][0] == "wl-copy" and calls[0][1] == b"abc"
    assert clip_mod.read_clipboard_text() == "line1\nline2"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native clipboard API test")
def test_win32_clipboard_roundtrip_no_newline_and_survives_process_exit():
    orig = clip_mod.read_clipboard_text()
    had_text = orig != "" or clip_mod._win32_lib()[0].IsClipboardFormatAvailable(clip_mod.CF_UNICODETEXT)
    sample = CDN_URL  # 145+ chars, exact ASCII
    try:
        clip_mod.set_clipboard_text(sample)
        assert clip_mod.read_clipboard_text() == sample
        assert "\n" not in clip_mod.read_clipboard_text() and "\r" not in clip_mod.read_clipboard_text()

        # Write from a separate child process and verify clipboard persists after child exits
        child_code = "import sys; from ota_atlas.infra.clipboard import set_clipboard_text; set_clipboard_text(sys.argv[1])"
        proc = subprocess.run([sys.executable, "-B", "-c", child_code, sample], capture_output=True, timeout=20)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        assert clip_mod.read_clipboard_text() == sample
    finally:
        if had_text:
            clip_mod.set_clipboard_text(orig)


# --------------------------------------------------------------- CLI fixtures
class _MemStore:
    def __init__(self) -> None:
        self.history: list[Any] = []

    def add_history(self, **kwargs: Any) -> None:
        self.history.append(kwargs)

    def get_kv(self, key: str):
        return None

    def set_kv(self, key: str, value) -> None:
        pass


class _FakeResolverSvc:
    def __init__(self) -> None:
        self.seen: list[str] = []
        self.resolved_url = CDN_URL

    def resolve_text(self, text: str) -> ResolveResult:
        self.seen.append(text)
        return ResolveResult(
            resolved=ResolvedLink(
                url=self.resolved_url,
                source_link=text,
                resolved_at=utcnow(),
                filename="full_ace5pro.zip",
                size_bytes=9_000_000_000,
                required_headers={},
                ttl_seconds=600,
                expires_at=None,
            ),
            adapter_id="oplus",
            brand="oneplus",
            kind="oplus_download_check",
        )


class _FakeLatestResolver:
    def __init__(self, items: list[VersionListItem]) -> None:
        self.items = items
        self.list_calls: list[dict[str, Any]] = []
        self.resolve_calls: list[dict[str, Any]] = []
        self.closed = False

    def list_versions(self, **kwargs: Any) -> tuple[list[VersionListItem], list[str]]:
        self.list_calls.append(kwargs)
        return list(self.items), ["测试备注"]

    def resolve_latest(self, **kwargs: Any):
        self.resolve_calls.append(kwargs)
        raise AssertionError("resolve_latest must not run")

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def cli_harness(monkeypatch, tmp_path: Path):
    store = _MemStore()
    resolver = _FakeResolverSvc()
    items = [
        VersionListItem(
            version_label=f"PJK110_16.0.{i}.0(CN01)",
            url=f"https://component-ota-cn.allawntech.com/downloadCheck?c={i}&p=param_{i}&s=signature_{i}_long_" + ("x" * 90),
            size_bytes=8_000_000_000 + i,
            region="cn",
            source="内置官方快照" if i == 0 else "实时社区索引 (oplusrom)",
            recommended=(i == 2),
        )
        for i in range(6)
    ]
    latest = _FakeLatestResolver(items)
    repo_root = Path(__file__).resolve().parents[1]
    rt = SimpleNamespace(
        catalog=CatalogService(repo_root / "data" / "catalog"),
        store=store,
        resolver=resolver,
        settings=SimpleNamespace(
            root_path=tmp_path,
            downloads_path=tmp_path / "downloads",
            extracted_path=tmp_path / "extracted",
        ),
        naming=SimpleNamespace(
            plan_for_link=lambda *a, **k: SimpleNamespace(filename="pkg.zip", fallback=False, reason=""),
            plan_for_package=lambda *a, **k: SimpleNamespace(filename="pkg.zip", fallback=False, reason=""),
            plan_original=lambda fn: SimpleNamespace(filename=fn, fallback=False, reason=""),
        ),
        query=SimpleNamespace(last_package=lambda _pid: None),
        http=SimpleNamespace(client=None),
        close=lambda: None,
    )
    clip_state: dict[str, Any] = {"value": "", "writes": [], "fail_set": False}

    def fake_set(text: str) -> None:
        if clip_state["fail_set"]:
            raise ClipboardError("模拟剪贴板被占用")
        clip_state["value"] = text
        clip_state["writes"].append(text)

    def fake_read() -> str:
        return clip_state["value"]

    monkeypatch.setattr(cli_mod, "_runtime", lambda: rt)
    monkeypatch.setattr(cli_mod, "_make_latest_resolver", lambda _rt: latest)
    monkeypatch.setattr(cli_mod, "set_clipboard_text", fake_set)
    monkeypatch.setattr(cli_mod, "read_clipboard_text", fake_read)

    class ForbiddenDownloader:
        def __init__(self, *_a, **_kw):
            raise AssertionError("Downloader must not be instantiated in list/clipboard-error tests")

    monkeypatch.setattr(cli_mod, "Downloader", ForbiddenDownloader)
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path / "home"))

    return {
        "rt": rt,
        "resolver": resolver,
        "latest": latest,
        "items": items,
        "clip": clip_state,
        "monkeypatch": monkeypatch,
    }


# --------------------------------------------------- --list-versions copy & pick
def test_list_versions_copy_index_covers_beyond_first_five_and_no_newline(cli_harness):
    h = cli_harness
    # Index 6 is outside the 5-link preview, but must copy cleanly
    res = runner.invoke(cli_mod.app, ["download", "-d", "ace3pro", "--list-versions", "--copy", "6"])
    assert res.exit_code == 0, res.output
    assert h["clip"]["writes"] == [h["items"][5].url]
    written = h["clip"]["value"]
    assert "\n" not in written and "\r" not in written
    assert "已复制序号 6" in res.output
    # Never blocks on input, never resolves or downloads
    assert h["latest"].resolve_calls == []
    assert h["resolver"].seen == []


def test_list_versions_copy_json_pure_and_range_errors(cli_harness):
    h = cli_harness
    res_json = runner.invoke(cli_mod.app, ["download", "-d", "PJX110", "--list-versions", "--copy", "2", "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.stdout)
    assert data["ok"] is True
    assert data["copied_index"] == 2
    assert data["copied_version"] == h["items"][1].version_label
    assert data["copied_url"] == h["items"][1].url
    assert h["clip"]["writes"][-1] == h["items"][1].url

    # Out of range N -> exit 1, nothing written
    before = list(h["clip"]["writes"])
    res_bad = runner.invoke(cli_mod.app, ["download", "-d", "PJX110", "--list-versions", "--copy", "99"])
    assert res_bad.exit_code == 1
    assert h["clip"]["writes"] == before

    res_bad_json = runner.invoke(cli_mod.app, ["download", "-d", "PJX110", "--list-versions", "--copy", "0", "--json"])
    # 0 fails parameter validation at exit code 2
    assert res_bad_json.exit_code == 2


def test_list_versions_copy_pick_argument_conflicts(cli_harness):
    cases = [
        ["download", "-d", "PJX110", "--copy", "1"],
        ["download", "-d", "PJX110", "--pick"],
        ["download", "-d", "PJX110", "--list-versions", "--copy", "0"],
        ["download", "-d", "PJX110", "--list-versions", "--copy", "1", "--pick"],
        ["download", "-d", "PJX110", "--list-versions", "--pick", "--json"],
        ["download", "-c", "-d", "PJX110"],
        ["download", "-c", "--list-versions", "-d", "PJX110"],
        ["download", "-c", "https://component-ota-cn.allawntech.com/downloadCheck?a=1"],
    ]
    for args in cases:
        res = runner.invoke(cli_mod.app, args)
        assert res.exit_code == 2, f"expected exit 2 for {args}, got {res.exit_code}: {res.output}"


def test_list_versions_pick_loop_consecutive_copies_one_fetch(cli_harness):
    h = cli_harness
    # Sequence:
    #   "2" -> copies 序号 2 (items[1])
    #   "abc" / "99" -> invalid & out-of-range, ignored without copying
    #   "" (bare Enter) -> copies recommended item, which sits at 序号 3 (items[2], 1-based)
    #   "4" first try -> transient clipboard failure (reported, loop keeps going)
    #   "4" retry -> copies 序号 4 (items[3])
    #   "q" -> exits cleanly
    inputs = "2\nabc\n99\n\n4\n4\nq\n"
    orig_set = cli_mod.set_clipboard_text
    fail_once = {"done": False}

    def flaky_set(text: str) -> None:
        if not fail_once["done"] and text == h["items"][3].url:
            fail_once["done"] = True
            raise ClipboardError("临时占用")
        orig_set(text)

    h["monkeypatch"].setattr(cli_mod, "set_clipboard_text", flaky_set)

    res = runner.invoke(cli_mod.app, ["download", "-d", "ace5pro", "--list-versions", "--pick"], input=inputs)
    assert res.exit_code == 0, res.output
    assert len(h["latest"].list_calls) == 1
    assert h["latest"].resolve_calls == []
    assert h["resolver"].seen == []
    assert h["clip"]["writes"] == [h["items"][1].url, h["items"][2].url, h["items"][3].url]
    for u in h["clip"]["writes"]:
        assert "\n" not in u and "\r" not in u
    assert "复制失败" in res.output
    assert "已退出连续复制模式" in res.output


def test_list_versions_pick_eof_never_loops_forever(cli_harness):
    h = cli_harness
    res = runner.invoke(cli_mod.app, ["download", "-d", "PJX110", "--list-versions", "--pick"], input="")
    assert res.exit_code == 0, res.output
    assert h["clip"]["writes"] == []
    assert "已退出连续复制模式" in res.output


def test_list_versions_default_preview_has_no_hard_breaks(cli_harness):
    h = cli_harness
    res = runner.invoke(cli_mod.app, ["download", "-d", "PJX110", "--list-versions"], input="")
    assert res.exit_code == 0, res.output
    # Non-blocking without --copy/--pick: stdin input must not be consumed (returns immediately)
    assert len(h["latest"].list_calls) == 1
    assert h["clip"]["writes"] == []
    # In CliRunner non-TTY, Rich console width default 80 -> soft_wrap=True keeps each URL on ONE output line
    for it in h["items"][:5]:
        assert it.url in res.output.replace("\r\n", "\n"), "URL must appear intact on a single output line"


# -------------------------------------------------------------- resolve & download
def test_resolve_argument_and_clipboard_mutual_exclusion(cli_harness):
    assert runner.invoke(cli_mod.app, ["resolve"]).exit_code == 2
    assert runner.invoke(cli_mod.app, ["resolve", CDN_URL, "-c"]).exit_code == 2
    assert cli_harness["resolver"].seen == []


def test_resolve_clipboard_in_and_copy_out(cli_harness):
    h = cli_harness
    src_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=abc&p=123&s=tok"
    # Simulate user clipboard holding a hard-wrapped source link
    h["clip"]["value"] = src_url[:45] + "\r\n     " + src_url[45:]
    res = runner.invoke(cli_mod.app, ["resolve", "-c", "--copy"])
    assert res.exit_code == 0, res.output
    assert h["resolver"].seen == [src_url]  # cleaned before resolve
    assert h["clip"]["value"] == CDN_URL  # replaced by resolved CDN direct link
    assert "\n" not in h["clip"]["value"] and "\r" not in h["clip"]["value"]
    assert "直链已复制到剪贴板" in res.output
    assert "full_ace5pro.zip" in res.output


def test_resolve_clipboard_copy_json(cli_harness):
    h = cli_harness
    h["clip"]["value"] = CDN_URL
    res = runner.invoke(cli_mod.app, ["resolve", "--clipboard", "--copy", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["clipboard_copied"] is True
    assert data["resolved"]["url"] == CDN_URL
    assert h["clip"]["writes"] == [CDN_URL]


def test_resolve_positional_healing_with_real_service_and_mocked_clipboard(monkeypatch, tmp_path: Path):
    real_set_calls: list[str] = []
    monkeypatch.setattr(cli_mod, "set_clipboard_text", lambda s: real_set_calls.append(s))
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path / "home"))
    part = len(CDN_URL) // 2
    broken = f"{CDN_URL[:part]}\r\n    {CDN_URL[part:]}"
    res = runner.invoke(cli_mod.app, ["resolve", broken, "--copy"])
    assert res.exit_code == 0, res.output
    assert real_set_calls == [CDN_URL]
    assert "已自动整理" in res.output
    assert "直链已复制到剪贴板" in res.output


def test_resolve_empty_clipboard_and_clipboard_write_failure(cli_harness):
    h = cli_harness
    h["clip"]["value"] = ""
    res_empty = runner.invoke(cli_mod.app, ["resolve", "-c", "--json"])
    assert res_empty.exit_code == 1
    data = json.loads(res_empty.stdout)
    assert data["ok"] is False and data["error"]["code"] == "invalid_query"

    h["clip"]["value"] = CDN_URL
    h["clip"]["fail_set"] = True
    res_fail = runner.invoke(cli_mod.app, ["resolve", CDN_URL, "--copy", "--json"])
    assert res_fail.exit_code == 1
    j2 = json.loads(res_fail.stdout)
    assert j2["ok"] is False and j2["error"]["code"] == "clipboard_error"


def test_download_clipboard_probe_flow(cli_harness):
    h = cli_harness
    src_url = "https://component-ota-cn.allawntech.com/downloadCheck?c=dl1&p=9"
    h["clip"]["value"] = src_url[:30] + "\n   " + src_url[30:]

    class FakeDownloader:
        def __init__(self, _settings):
            pass

        def probe(self, *, url, headers, re_resolve):
            return {"host": "cdn.example.com", "status": 200, "total_size": 123, "accept_ranges": True, "etag": None}

        def close(self):
            pass

    h["monkeypatch"].setattr(cli_mod, "Downloader", FakeDownloader)
    res = runner.invoke(cli_mod.app, ["download", "-c", "--probe", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["status"] == 200
    assert h["resolver"].seen == [src_url]


def test_open_payload_cleans_multiline_source_before_resolve_and_re_resolve(monkeypatch):
    seen: list[str] = []
    opened_token = object()

    class _R:
        def resolve_text(self, text: str):
            seen.append(text)
            return SimpleNamespace(resolved=SimpleNamespace(url=CDN_URL, required_headers={}))

    monkeypatch.setattr(cli_mod, "open_payload_from_remote", lambda *a, **k: opened_token)
    rt = SimpleNamespace(resolver=_R(), http=SimpleNamespace(client=None))
    part = len(CDN_URL) // 2
    broken = f"{CDN_URL[:part]}\n   {CDN_URL[part:]}"
    opened, label = cli_mod._open_payload(rt, broken, None)  # type: ignore[arg-type]
    assert opened is opened_token and label
    assert seen == [CDN_URL]  # re_resolve closure also captured cleaned source
