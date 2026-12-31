"""Tests for frozen-executable (PyInstaller) runtime and bundled data path resolution."""

from __future__ import annotations

import sys
from pathlib import Path

from ota_atlas.infra import config


def _make_populated_data(base: Path) -> Path:
    data_dir = base / "data"
    (data_dir / "catalog").mkdir(parents=True)
    (data_dir / "catalog" / "oneplus.json").write_text('{"entries": []}', encoding="utf-8")
    (data_dir / "xiaomi_devices.json").write_text('{"devices": []}', encoding="utf-8")
    (data_dir / "latest_snapshot.json").write_text('{"version": 1, "oplus": {}, "xiaomi": {}}', encoding="utf-8")
    return data_dir


def test_non_frozen_root_ignores_executable_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("OTA_ATLAS_HOME", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "elsewhere" / "OtaAtlas.exe"))

    root = config.default_root()
    assert root != (tmp_path / "elsewhere")


def test_frozen_root_defaults_to_executable_directory_and_creates_nothing(monkeypatch, tmp_path):
    exe_dir = tmp_path / "portable"
    exe_dir.mkdir()
    monkeypatch.delenv("OTA_ATLAS_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local_appdata"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "OtaAtlas.exe"))
    monkeypatch.chdir(tmp_path)

    assert config.default_root() == exe_dir.resolve()
    # default_root() must not leave any probe files or runtime directories behind
    assert list(exe_dir.iterdir()) == []


def test_frozen_root_falls_back_to_localappdata_when_exe_dir_readonly(monkeypatch, tmp_path):
    exe_dir = tmp_path / "program_files_like"
    exe_dir.mkdir()
    local_appdata = tmp_path / "local_appdata"
    monkeypatch.delenv("OTA_ATLAS_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "OtaAtlas.exe"))
    monkeypatch.setattr(config, "_directory_writable", lambda _p: False)

    assert config.default_root() == (local_appdata / "OtaAtlas").resolve()


def test_frozen_root_env_override_still_wins(monkeypatch, tmp_path):
    exe_dir = tmp_path / "bin"
    exe_dir.mkdir()
    custom_home = tmp_path / "custom_home"
    monkeypatch.setenv("OTA_ATLAS_HOME", str(custom_home))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "OtaAtlas.exe"))

    assert config.default_root() == custom_home.resolve()


def test_frozen_data_dir_onefile_meipass(monkeypatch, tmp_path):
    meipass = tmp_path / "_MEI12345"
    expected_data = _make_populated_data(meipass)
    exe_dir = tmp_path / "app"
    exe_dir.mkdir()

    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path / "empty_runtime_home"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "OtaAtlas.exe"))
    monkeypatch.chdir(tmp_path)

    assert config.default_data_dir() == expected_data.resolve()
    assert (config.default_data_dir() / "latest_snapshot.json").is_file()


def test_frozen_data_dir_onedir_internal(monkeypatch, tmp_path):
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    exe_dir = tmp_path / "onedir_app"
    expected_data = _make_populated_data(exe_dir / "_internal")

    monkeypatch.delenv("OTA_ATLAS_HOME", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "OtaAtlas.exe"))
    monkeypatch.chdir(tmp_path)

    assert config.default_data_dir() == expected_data.resolve()


def test_frozen_data_dir_ota_home_override_wins(monkeypatch, tmp_path):
    meipass = tmp_path / "_MEI999"
    _make_populated_data(meipass)
    custom_home = tmp_path / "home"
    custom_data = _make_populated_data(custom_home)

    monkeypatch.setenv("OTA_ATLAS_HOME", str(custom_home))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "OtaAtlas.exe"))

    assert config.default_data_dir() == custom_data.resolve()


def test_print_json_emits_utf8_when_stdout_is_gbk_pipe(monkeypatch):
    import io
    import json

    from ota_atlas.cli.main import _print_json

    raw = io.BytesIO()
    fake_stdout = io.TextIOWrapper(raw, encoding="gbk")
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    payload = {"msg": "一加 Ace 3 Pro 查询完成", "count": 1}
    _print_json(payload)

    decoded = raw.getvalue().decode("utf-8")
    assert json.loads(decoded) == payload


def test_print_json_stringio_without_buffer(monkeypatch):
    import io

    from ota_atlas.cli.main import _print_json

    fake_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    _print_json({"ok": True, "text": "你好"})

    assert "你好" in fake_stdout.getvalue()


def test_directory_writable_permission_error_returns_immediately(monkeypatch, tmp_path):
    """ACL read-only dirs must return False on first PermissionError without retry loop."""
    import os

    calls = []
    real_open = os.open

    def fake_open(path, flags, mode=0o777, *args, **kwargs):
        if ".ota_wtest_" in str(path):
            calls.append(str(path))
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode, *args, **kwargs)

    assert not hasattr(config, "tempfile")
    monkeypatch.setattr(config.os, "open", fake_open)
    assert config._directory_writable.__wrapped__(str(tmp_path)) is False
    assert len(calls) == 1
    assert list(tmp_path.iterdir()) == []


def test_directory_writable_real_windows_acl_deny(tmp_path):
    """Real Windows ACL deny-write probe must complete fast and leave no files behind."""
    import csv
    import io
    import os
    import subprocess
    import threading
    import time

    import pytest

    if os.name != "nt":
        pytest.skip("Windows ACL semantics only")

    acl_dir = tmp_path / "acl_deny"
    acl_dir.mkdir()
    who = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    sid = next(csv.reader(io.StringIO(who)))[1]
    deny = subprocess.run(
        ["icacls", str(acl_dir), "/deny", f"*{sid}:(WD,AD,WA)"],
        check=False,
        capture_output=True,
        text=True,
    )
    if deny.returncode != 0:
        pytest.skip("icacls deny not permitted in this environment")

    outcome = {}

    def run_probe():
        t0 = time.perf_counter()
        outcome["writable"] = config._directory_writable.__wrapped__(str(acl_dir))
        outcome["elapsed"] = time.perf_counter() - t0

    try:
        worker = threading.Thread(target=run_probe, daemon=True)
        worker.start()
        worker.join(timeout=5.0)
        assert not worker.is_alive(), "directory writable probe hung on ACL read-only directory"
        assert outcome["writable"] is False
        assert outcome["elapsed"] < 5.0
        assert list(acl_dir.iterdir()) == []
    finally:
        subprocess.run(["icacls", str(acl_dir), "/reset", "/Q"], check=False, capture_output=True)


# ------------------------------------------------------- stdio encoding guard


def test_configure_stdio_utf8_forces_utf8_on_cp1252_pipe_without_explicit_env(monkeypatch):
    import io

    from ota_atlas.cli import configure_stdio_utf8

    raw = io.BytesIO()
    fake_stdout = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    configure_stdio_utf8()
    sys.stdout.write("离线机型目录：一加 Ace 3 Pro\n")
    sys.stdout.flush()

    assert fake_stdout.encoding.lower() == "utf-8"
    assert "一加 Ace 3 Pro" in raw.getvalue().decode("utf-8")


def test_configure_stdio_utf8_respects_explicit_env_but_never_crashes(monkeypatch):
    import io

    from ota_atlas.cli import configure_stdio_utf8

    raw = io.BytesIO()
    fake_stdout = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    monkeypatch.setattr(sys, "stdout", fake_stdout)

    configure_stdio_utf8()
    sys.stdout.write("离线机型目录\n")
    sys.stdout.flush()

    # User explicitly requested cp1252: encoding is respected, errors become replace (no exception).
    assert fake_stdout.encoding.lower() == "cp1252"
    assert fake_stdout.errors == "replace"


def test_cli_help_survives_simulated_cp1252_pipe(tmp_path):
    import os
    import subprocess

    wrapper = (
        "import io, os, sys; "
        "sys.argv = ['ota', '--help']; "
        "raw_out = sys.stdout.buffer; raw_err = sys.stderr.buffer; "
        "sys.stdout = io.TextIOWrapper(raw_out, encoding='cp1252', errors='strict'); "
        "sys.stderr = io.TextIOWrapper(raw_err, encoding='cp1252', errors='strict'); "
        "os.environ.pop('PYTHONIOENCODING', None); "
        "from ota_atlas.cli import configure_stdio_utf8; configure_stdio_utf8(); "
        "from ota_atlas.cli.main import main; main()"
    )
    env = os.environ.copy()
    env.pop("PYTHONIOENCODING", None)
    env["OTA_ATLAS_HOME"] = str(tmp_path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", wrapper],
        capture_output=True,
        env=env,
        cwd=str(tmp_path),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    out_text = proc.stdout.decode("utf-8")
    assert "download" in out_text and "全量包" in out_text
