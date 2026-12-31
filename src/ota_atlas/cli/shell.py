"""Interactive PowerShell session launcher with an `ota` command ready to use.

When the frozen Windows executable is launched with no arguments on a real
terminal (for example by double-clicking it in Explorer), it starts a persistent
child PowerShell session in which `ota` is already defined as a function bound to
this program, and waits until the user types ``exit`` or closes the window.

Onefile child processes inherit PyInstaller's own environment variables from the
parent main process and therefore run as worker sub-processes that reuse the
already-extracted ``_MEIPASS`` directory instead of unpacking on every command.
Only the outer onefile parent process deletes that directory, after this host
process exits. We deliberately do not modify PyInstaller's private ``_PYI_*``
variables.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from rich.console import Console

from .. import __version__
from ..infra.config import default_root

_session_console = Console()
_session_err_console = Console(stderr=True)


def _is_interactive_terminal() -> bool:
    """Return True only when both stdin and stdout are attached to a real console."""
    for stream in (sys.stdin, sys.stdout):
        if stream is None or not hasattr(stream, "isatty"):
            return False
        try:
            if not stream.isatty():
                return False
        except (OSError, ValueError):
            return False
    return True


def _quote_ps(value: str) -> str:
    """Quote a literal string for PowerShell using single quotes."""
    return "'" + value.replace("'", "''") + "'"


def ota_invocation_parts() -> list[str]:
    """Command tokens invoked by `ota` inside the session (before `@args`).

    Frozen builds invoke the exact same executable path string tracked by the
    PyInstaller bootloader (`_PYI_ARCHIVE_FILE`), so child processes match the
    session's archive path verbatim and reuse its unpacked directory even if the
    executable was renamed. Non-frozen runs invoke this Python interpreter with
    ``-m ota_atlas`` so the command works regardless of PATH or current directory.
    """
    if getattr(sys, "frozen", False):
        archive_file = os.environ.get("_PYI_ARCHIVE_FILE")
        exe_path = archive_file if archive_file else str(Path(sys.executable).resolve())
        return [exe_path]
    return [str(Path(sys.executable).resolve()), "-m", "ota_atlas"]


def build_session_script() -> str:
    """Return the PowerShell startup script executed via ``-EncodedCommand``.

    After defining the `ota` function and prompt, immediately invoke ``ota --help``
    once so a newly opened window shows the full help screen before the first prompt.
    Calling ``ota`` with no arguments inside the session also maps to ``ota --help``
    so help is printed with exit code 0 in both frozen and source installations.
    """
    invoke_expr = " ".join(_quote_ps(part) for part in ota_invocation_parts())
    return "\n".join(
        [
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
            "$env:PYTHONIOENCODING = 'utf-8'",
            "$env:OTA_ATLAS_SESSION = '1'",
            f"function global:ota {{ if ($args.Count -eq 0) {{ & {invoke_expr} '--help' }} else {{ & {invoke_expr} @args }} }}",
            'function global:prompt { "[OtaAtlas] PS $((Get-Location).Path)> " }',
            "ota --help",
        ]
    )


def build_powershell_argv(script: str) -> list[str] | None:
    """Build ``powershell.exe -NoLogo -NoProfile -NoExit -EncodedCommand ...`` argv."""
    ps_exe = _powershell_executable()
    if not ps_exe:
        return None
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    # Deliberately do not pass -ExecutionPolicy Bypass: interactive commands and
    # -EncodedCommand are not script files and do not require overriding policy.
    return [ps_exe, "-NoLogo", "-NoProfile", "-NoExit", "-EncodedCommand", encoded]


def _powershell_executable() -> str | None:
    system_root = os.environ.get("SystemRoot") or os.environ.get("windir")
    candidates: list[str] = []
    if system_root:
        candidates.append(str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"))
    found = shutil.which("powershell.exe") or shutil.which("powershell")
    if found:
        candidates.append(found)
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return shutil.which("pwsh")


def shell_support_error(*, require_tty: bool) -> str | None:
    """Return a human-readable reason why an interactive session cannot start, or None."""
    if sys.platform != "win32":
        return "交互式 PowerShell 会话仅支持 Windows；请直接运行 `ota <子命令>` 或 `python -m ota_atlas <子命令>`。"
    if _powershell_executable() is None:
        return "未找到系统自带的 powershell.exe，无法启动交互会话。"
    if require_tty and not _is_interactive_terminal():
        return "交互会话需要在真实终端窗口中运行，不能在重定向或管道环境中启动。"
    return None


def _print_welcome_banner(work_dir: Path) -> None:
    try:
        data_root = default_root()
    except (OSError, RuntimeError, ValueError):
        data_root = work_dir
    lines = [
        f"[bold cyan]OtaAtlas {__version__} 交互终端（PowerShell）[/bold cyan]",
        "  提示：直接输入 ota 后按回车即可随时查看帮助（help），也可在 ota 后接子命令与参数",
        "  常用示例：ota doctor    |    ota devices -s \"Ace 3 Pro\"    |    ota download -d \"ace3pro\" --list-versions",
        "  退出会话：输入 exit 或直接关闭窗口（会话临时运行文件会自动清理）",
        f"  当前目录：{work_dir}",
        f"  数据目录：{data_root}（downloads / extracted / var / logs 默认位置）",
        "  以下为自动显示的完整帮助（之后输入 ota 回车可再次查看）：",
    ]
    for idx, line in enumerate(lines):
        _session_console.print(line, markup=(idx == 0), highlight=False)
    _session_console.print("")


def launch_interactive_shell(*, cwd: Path | None = None, inherit_ota_session_guard: bool = True) -> int:
    """Start a persistent PowerShell session with `ota` defined and wait for it to exit.

    The caller's process blocks on ``proc.wait()`` so that, in a onefile build, the
    outer bootloader parent keeps the shared temporary extraction directory alive
    until this PowerShell session terminates. Ctrl+C pressed while a foreground
    `ota` command runs is left to that command and PowerShell to handle; this host
    loop absorbs ``KeyboardInterrupt`` so it does not tear down the shared session.
    """
    err = shell_support_error(require_tty=True)
    if err:
        _session_err_console.print(f"无法启动交互会话：{err}", markup=False, highlight=False)
        return 1

    work_dir = (cwd if cwd is not None else Path.cwd()).expanduser().resolve()
    if not work_dir.is_dir():
        _session_err_console.print(f"交互会话初始目录不存在：{work_dir}", markup=False, highlight=False)
        return 2

    argv = build_powershell_argv(build_session_script())
    if argv is None:
        _session_err_console.print("未找到 powershell.exe，无法启动交互会话。", markup=False, highlight=False)
        return 1

    env = os.environ.copy()
    # Never force a fresh unpack for children of this session; leave all `_PYI_*`
    # variables untouched so worker sub-process inheritance works natively.
    env.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
    if inherit_ota_session_guard:
        env["OTA_ATLAS_SESSION"] = "1"

    _print_welcome_banner(work_dir)
    try:
        proc = subprocess.Popen(argv, cwd=str(work_dir), env=env)
    except OSError as exc:
        _session_err_console.print(f"启动 PowerShell 失败：{exc}", markup=False, highlight=False)
        return 1

    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            continue


def _print_help_and_exit_cleanly() -> None:
    """Print top-level CLI help and exit with code 0 without entering a shell."""
    from .main import main

    orig_argv = list(sys.argv)
    try:
        sys.argv = [orig_argv[0] if orig_argv else "OtaAtlas", "--help"]
        try:
            main()
        except SystemExit as exc:
            code = exc.code
            if code in (None, 0):
                return
            raise SystemExit(code) from None
    finally:
        sys.argv = orig_argv


def run_frozen_entry(argv: Sequence[str] | None = None) -> None:
    """PyInstaller launcher entry point.

    - With arguments: run normal Typer CLI.
    - Without arguments, on Windows, on a real TTY, and outside an OtaAtlas session:
      open the persistent interactive PowerShell session and exit with its code.
    - Otherwise (piped/redirected no-arg invocation, or bare `ota` inside an existing
      session): print `--help` and exit 0 without blocking or nesting shells.
    """
    from .main import main

    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        main()
        return

    in_session = os.environ.get("OTA_ATLAS_SESSION") == "1"
    if sys.platform == "win32" and not in_session and _is_interactive_terminal():
        exe_dir = Path(sys.executable).resolve().parent
        raise SystemExit(launch_interactive_shell(cwd=exe_dir))

    _print_help_and_exit_cleanly()
