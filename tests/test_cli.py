from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

from typer.testing import CliRunner

from ota_atlas.cli.main import app

runner = CliRunner()


def _strip_ansi(text: str) -> str:
    """Strip ANSI SGR sequences so help assertions are independent of terminal color settings."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_brands_json(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["brands", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert {item["adapter_id"] for item in data} == {"oppo", "oneplus", "realme", "xiaomi", "redmi"}
    xiaomi = next(item for item in data if item["adapter_id"] == "xiaomi")
    assert "search" in xiaomi["capabilities"] and "resolve" in xiaomi["capabilities"]


def test_doctor_json_reports_venv_and_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["python"]["in_venv"] is True
    assert Path(data["python"]["prefix"]).resolve() == Path(sys.prefix).resolve()
    assert data["paths"]["root"] == str(tmp_path)
    assert data["paths"]["db"].startswith(str(tmp_path))
    assert {row["name"] for row in data["env"]} == {"TEMP", "TMP", "PIP_CACHE_DIR", "UV_CACHE_DIR"}
    assert all("on_d_drive" not in row and row["set"] == bool(row["value"]) for row in data["env"])


def test_doctor_human_output_is_platform_neutral(monkeypatch, tmp_path):
    """doctor must not hardcode personal drive-letter preferences for cache directories."""
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path / "temp_cache"))
    monkeypatch.setenv("TMP", str(tmp_path / "tmp_cache"))
    monkeypatch.delenv("PIP_CACHE_DIR", raising=False)
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    text = _strip_ansi(result.output)
    assert "已设置" in text
    assert "未设置" in text
    assert "运行目录磁盘可用" in text
    assert "D 盘" not in text
    assert "非 D" not in text


def test_resolve_rejects_unknown_link_with_json_error(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["resolve", "https://example.com/fw.zip", "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["ok"] is False
    assert data["error"]["code"] == "invalid_query"


def test_query_version_required_in_help_and_usage(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    for cmd in ("query", "search"):
        help_result = runner.invoke(app, [cmd, "--help"])
        assert help_result.exit_code == 0
        help_text = _strip_ansi(help_result.output)
        # Group wrapped description lines under their owning option row.
        blocks: dict[str, str] = {}
        current_key = None
        for line in help_text.splitlines():
            stripped = line.strip("│ ")
            m = re.match(r"^(?:\*\s+)?(--[a-z-]+)", stripped)
            if line.startswith("│") and m:
                current_key = m.group(1)
                blocks[current_key] = line
            elif line.startswith("│") and current_key is not None and line.rstrip().endswith("│"):
                blocks[current_key] += "\n" + line
            else:
                current_key = None
        version_block = blocks["--version"]
        region_block = blocks["--region"]
        assert "[required]" in version_block
        assert "[default:" not in version_block
        assert "[required]" not in region_block
        assert "[default: cn]" in region_block

        result = runner.invoke(app, [cmd, "--brand", "xiaomi", "--model", "houji"])
        assert result.exit_code == 2
        out = _strip_ansi(result.output)
        assert "--version" in out
        assert "Missing option" in out


def _copy_catalog(tmp_path):
    src = Path(__file__).resolve().parents[1] / "data" / "catalog"
    shutil.copytree(src, tmp_path / "data" / "catalog")


def test_devices_search_filters(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    _copy_catalog(tmp_path)
    result = runner.invoke(app, ["devices", "oneplus", "--search", "Ace 3 Pro", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data and data[0]["codename"] == "PJX110"
    assert data[0]["primary_name"] == "OnePlus Ace 3 Pro"

    result = runner.invoke(app, ["devices", "--search", "Xiaomi 14", "--region", "cn", "--limit", "5", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert 1 <= len(data) <= 5
    assert any(item["codename"] == "houji" for item in data)


def test_help_mentions_new_options(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["download", "--help"])
    assert result.exit_code == 0 and "--original-name" in _strip_ansi(result.output)
    result = runner.invoke(app, ["extract", "--help"])
    out = _strip_ansi(result.output)
    assert result.exit_code == 0 and "--partitions" in out and "--all" in out
    result = runner.invoke(app, ["parts", "--help"])
    assert result.exit_code == 0 and "--package-id" in _strip_ansi(result.output)


def test_devices_with_empty_ota_atlas_home_uses_bundled_catalog(monkeypatch, tmp_path):
    # Do NOT copy data/ into the runtime home: bundled read-only catalog must still load.
    home = tmp_path / "fresh_runtime_home"
    monkeypatch.setenv("OTA_ATLAS_HOME", str(home))
    expected_total = sum(
        len(json.loads(p.read_text(encoding="utf-8")).get("entries", []))
        for p in (Path(__file__).resolve().parents[1] / "data" / "catalog").glob("*.json")
    )

    result = runner.invoke(app, ["devices", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert len(data) == expected_total and expected_total >= 1200

    hit = runner.invoke(app, ["devices", "oneplus", "--search", "Ace 3 Pro", "--json"])
    assert hit.exit_code == 0, hit.output
    hits = json.loads(hit.stdout)
    assert hits and hits[0]["codename"] == "PJX110"
    assert hits[0]["primary_name"] == "OnePlus Ace 3 Pro"


def test_search_alias_and_query_help(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    for cmd in ("query", "search", "resolve", "download"):
        result = runner.invoke(app, [cmd, "--help"])
        assert result.exit_code == 0, result.output
    top = runner.invoke(app, ["--help"])
    assert top.exit_code == 0
    top_text = _strip_ansi(top.output)
    for name in ("query", "resolve", "download"):
        assert name in top_text
    # `search` is a hidden compatibility alias: still callable, but not listed in top-level command rows.
    command_rows = [line for line in top_text.splitlines() if line.strip("│ ").startswith("search ")]
    assert command_rows == [], f"hidden alias 'search' must not appear as a command row: {command_rows}"
