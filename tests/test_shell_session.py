"""Tests for the interactive PowerShell session launcher (`ota shell` and double-click entry)."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest
from typer.testing import CliRunner

from ota_atlas.cli import shell
from ota_atlas.cli.main import app

runner = CliRunner()


def _decode_encoded_command(argv: list[str]) -> str:
    return base64.b64decode(argv[-1]).decode("utf-16-le")


# ----------------------------------------------------------- session script

def test_session_script_frozen_uses_exact_archive_file_and_quotes(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    special_path = r"D:\Apps\Ota Atlas\Ota'sTool.exe"
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", special_path)

    script = shell.build_session_script()

    quoted = special_path.replace(chr(39), chr(39) * 2)
    assert f"if ($args.Count -eq 0) {{ & '{quoted}' '--help' }} else {{ & '{quoted}' @args }}" in script
    assert "$env:OTA_ATLAS_SESSION = '1'" in script
    assert "$env:PYTHONIOENCODING = 'utf-8'" in script
    assert "function global:prompt" in script
    assert script.rstrip().endswith("ota --help")
    # Auto-help runs after the ota function and prompt are defined, exactly once.
    assert script.count("ota --help") == 1
    assert script.index("function global:ota") < script.rindex("ota --help")
    assert script.index("function global:prompt") < script.rindex("ota --help")
    # We must never tamper with PyInstaller's private process-level env vars in PowerShell.
    assert "_PYI_PARENT_PROCESS_LEVEL" not in script
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in script


def test_session_script_frozen_falls_back_to_sys_executable_without_archive_env(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("_PYI_ARCHIVE_FILE", raising=False)
    script = shell.build_session_script()
    assert f"& '{Path(sys.executable).resolve()}' @args" in script


def test_session_script_non_frozen_uses_python_module_invocation(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delenv("_PYI_ARCHIVE_FILE", raising=False)
    script = shell.build_session_script()
    expected_exe = str(Path(sys.executable).resolve())
    assert f"& '{expected_exe}' '-m' 'ota_atlas' '--help'" in script
    assert f"& '{expected_exe}' '-m' 'ota_atlas' @args" in script
    assert script.rstrip().endswith("ota --help")


def test_welcome_banner_advertises_bare_ota_enter_for_help(monkeypatch, tmp_path):
    import io

    buf = io.StringIO()
    fake_console = shell.Console(file=buf, width=1000, force_terminal=False)
    monkeypatch.setattr(shell, "_session_console", fake_console)

    shell._print_welcome_banner(tmp_path)
    text = buf.getvalue()

    assert "ota" in text
    assert "回车" in text
    assert "帮助" in text
    assert "自动显示" in text


def test_build_powershell_argv_flags_and_utf16le_encoding(monkeypatch):
    fake_ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    monkeypatch.setattr(shell, "_powershell_executable", lambda: fake_ps)

    script = shell.build_session_script()
    argv = shell.build_powershell_argv(script)

    assert argv is not None
    assert argv[0] == fake_ps
    assert "-NoLogo" in argv and "-NoProfile" in argv and "-NoExit" in argv
    assert "-EncodedCommand" in argv
    # Interactive sessions do not require overriding system execution policy.
    assert "-ExecutionPolicy" not in argv
    assert "Bypass" not in argv
    assert _decode_encoded_command(argv) == script


# ----------------------------------------------------------- frozen entry dispatch

@pytest.mark.parametrize(
    "args,platform,is_tty,ota_session,expected",
    [
        (["prog", "doctor", "--json"], "win32", True, None, "cli"),
        (["prog"], "win32", True, None, "shell"),
        (["prog"], "win32", False, None, "help"),
        (["prog"], "win32", True, "1", "help"),
        (["prog"], "linux", True, None, "help"),
    ],
)
def test_run_frozen_entry_dispatch(monkeypatch, tmp_path, args, platform, is_tty, ota_session, expected):
    exe_path = tmp_path / "bin" / "OtaAtlas.exe"
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_path))
    monkeypatch.setattr(sys, "argv", list(args))
    monkeypatch.setattr(shell, "_is_interactive_terminal", lambda: is_tty)
    if ota_session is None:
        monkeypatch.delenv("OTA_ATLAS_SESSION", raising=False)
    else:
        monkeypatch.setenv("OTA_ATLAS_SESSION", ota_session)

    calls: dict[str, object] = {}

    def fake_launch(*, cwd=None, **kwargs):
        calls["shell_cwd"] = cwd
        return 0

    def fake_main():
        calls["main_argv"] = list(sys.argv)

    monkeypatch.setattr(shell, "launch_interactive_shell", fake_launch)
    import ota_atlas.cli.main as cli_main

    monkeypatch.setattr(cli_main, "main", fake_main)

    if expected == "shell":
        with pytest.raises(SystemExit) as exc_info:
            shell.run_frozen_entry()
        assert exc_info.value.code == 0
        assert calls["shell_cwd"] == exe_path.resolve().parent
        assert "main_argv" not in calls
    elif expected == "cli":
        shell.run_frozen_entry()
        assert calls["main_argv"] == args
        assert "shell_cwd" not in calls
    else:
        # Help branch exits cleanly (no SystemExit or SystemExit(0)) and restores sys.argv.
        try:
            shell.run_frozen_entry()
        except SystemExit as exc:
            assert exc.code in (None, 0)
        assert calls["main_argv"] == [args[0], "--help"]
        assert "shell_cwd" not in calls
        assert sys.argv == list(args)


# ----------------------------------------------------------- launch_interactive_shell

class _FakePopen:
    instances: ClassVar[list[_FakePopen]] = []
    wait_outcomes: ClassVar[list] = [0]

    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self._outcomes = list(type(self).wait_outcomes)
        type(self).instances.append(self)

    def wait(self, timeout=None):
        outcome = self._outcomes.pop(0) if self._outcomes else 0
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _setup_fake_windows_shell_env(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shell, "_powershell_executable", lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    monkeypatch.setattr(shell, "_is_interactive_terminal", lambda: True)
    monkeypatch.setattr(shell, "_print_welcome_banner", lambda _cwd: None)
    _FakePopen.instances = []
    _FakePopen.wait_outcomes = [0]
    monkeypatch.setattr(shell.subprocess, "Popen", _FakePopen)


def test_launch_interactive_shell_env_preserves_worker_vars_and_survives_ctrl_c(monkeypatch, tmp_path):
    _setup_fake_windows_shell_env(monkeypatch)
    monkeypatch.setenv("PYINSTALLER_RESET_ENVIRONMENT", "1")
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "1")
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", str(tmp_path / "_MEI123"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", str(tmp_path / "OtaAtlas.exe"))
    _FakePopen.wait_outcomes = [KeyboardInterrupt(), KeyboardInterrupt(), 0]

    rc = shell.launch_interactive_shell(cwd=tmp_path)

    assert rc == 0
    assert len(_FakePopen.instances) == 1
    inst = _FakePopen.instances[0]
    # Must share the caller's console (no new console window flags, no redirected stdio).
    assert "creationflags" not in inst.kwargs or inst.kwargs["creationflags"] == 0
    assert inst.kwargs.get("stdout") is None
    assert inst.kwargs.get("stderr") is None
    assert inst.kwargs["cwd"] == str(tmp_path.resolve())
    child_env = inst.kwargs["env"]
    assert child_env["OTA_ATLAS_SESSION"] == "1"
    assert "PYINSTALLER_RESET_ENVIRONMENT" not in child_env
    # Inherited PyInstaller worker environment is forwarded verbatim to PowerShell.
    assert child_env["_PYI_PARENT_PROCESS_LEVEL"] == "1"
    assert child_env["_PYI_APPLICATION_HOME_DIR"] == str(tmp_path / "_MEI123")


def test_launch_interactive_shell_rejects_non_tty_non_windows_and_bad_dir(monkeypatch, tmp_path):
    _setup_fake_windows_shell_env(monkeypatch)
    monkeypatch.setattr(shell, "_is_interactive_terminal", lambda: False)
    assert shell.launch_interactive_shell(cwd=tmp_path) == 1
    assert _FakePopen.instances == []

    _setup_fake_windows_shell_env(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    assert shell.launch_interactive_shell(cwd=tmp_path) == 1
    assert _FakePopen.instances == []

    _setup_fake_windows_shell_env(monkeypatch)
    assert shell.launch_interactive_shell(cwd=tmp_path / "does_not_exist") == 2
    assert _FakePopen.instances == []


# ----------------------------------------------------------- Typer `shell` command

def test_shell_command_non_tty_returns_clear_error_without_hanging(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shell, "_powershell_executable", lambda: r"C:\powershell.exe")
    monkeypatch.setattr(shell, "_is_interactive_terminal", lambda: False)

    result = runner.invoke(app, ["shell"])

    assert result.exit_code == 1
    assert "交互" in result.output or "终端" in result.output


def test_shell_command_cwd_validation_and_invocation(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    monkeypatch.setattr("ota_atlas.cli.main.shell_support_error", lambda *, require_tty: None)

    captured: list[Path] = []

    def fake_launch(*, cwd=None):
        captured.append(cwd)
        return 0

    monkeypatch.setattr("ota_atlas.cli.main.launch_interactive_shell", fake_launch)

    res_default = runner.invoke(app, ["shell"])
    assert res_default.exit_code == 0
    assert captured == [Path.cwd()]

    res_missing = runner.invoke(app, ["shell", "--cwd", str(tmp_path / "nope")])
    assert res_missing.exit_code == 2
    assert len(captured) == 1

    custom = tmp_path / "work dir"
    custom.mkdir()
    res_custom = runner.invoke(app, ["shell", "--cwd", str(custom)])
    assert res_custom.exit_code == 0
    assert captured[-1] == custom.resolve()


def test_shell_appears_in_top_level_help(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "shell" in result.output


def test_shell_help_mentions_auto_help_and_bare_ota_tip(monkeypatch, tmp_path):
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path))
    result = runner.invoke(app, ["shell", "--help"])
    assert result.exit_code == 0
    assert "自动显示" in result.output
    assert "回车" in result.output


# ----------------------------------------------------------- real Windows PowerShell integration

@pytest.mark.skipif(os.name != "nt", reason="Real Windows PowerShell integration test")
def test_real_windows_powershell_session_executes_ota_function_and_exits_cleanly(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    script = shell.build_session_script()
    argv = shell.build_powershell_argv(script)
    assert argv is not None

    # Pure-ASCII command stream so it is byte-identical under GBK and UTF-8 stdin decoding.
    input_lines = [
        "(Get-Command ota).CommandType.ToString()",
        # Keep marker on the same parsed statement: WinPS 5.1 may hand queued
        # redirected stdin lines to a native child process sharing the pipe handle.
        "ota; Write-Output ('BARE_OTA_RC=' + $LASTEXITCODE)",
        "ota devices --search \"Ace 3 Pro\" --json",
        'Write-Output ("OTATEST_RC=" + $LASTEXITCODE)',
        "exit",
        "",
    ]
    proc = subprocess.Popen(
        argv,
        cwd=str(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    raw_out, raw_err = proc.communicate(input="\n".join(input_lines).encode("ascii"), timeout=90)
    out = raw_out.decode("utf-8", errors="replace")
    err = raw_err.decode("utf-8", errors="replace")

    assert proc.returncode == 0, f"PowerShell failed to exit cleanly: {err}"
    assert "Function" in out
    assert "BARE_OTA_RC=0" in out, f"bare ota did not exit 0: out={out[-1500:]}, err={err[-1000:]}"
    assert "Commands" in out and "doctor" in out, f"help output missing from session: {out[:2000]}"
    assert "OTATEST_RC=0" in out, f"ota function failed: out={out[-1500:]}, err={err[-1000:]}"
    json_start = out.find("[\n")
    assert json_start != -1, f"JSON payload not found in output: {out[-1500:]}"
    payload = json.loads(out[json_start: out.find("\n]", json_start) + 2])
    assert any(item.get("codename") == "PJX110" for item in payload)
