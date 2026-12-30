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


def test_resolve_rejects_unknown_link_with_json_error(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["resolve", "https://example.com/fw.zip", "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["ok"] is False
    assert data["error"]["code"] == "invalid_query"


def test_query_missing_version_returns_clear_error(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["query", "--brand", "xiaomi", "--model", "houji", "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["error"]["code"] == "invalid_query"
    assert "版本" in data["error"]["message"]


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


def test_search_alias_and_query_help(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    for cmd in ("query", "search", "resolve", "download"):
        result = runner.invoke(app, [cmd, "--help"])
        assert result.exit_code == 0, result.output
    top = runner.invoke(app, ["--help"])
    assert top.exit_code == 0
    for name in ("query", "search", "resolve", "download"):
        assert name in _strip_ansi(top.output)
