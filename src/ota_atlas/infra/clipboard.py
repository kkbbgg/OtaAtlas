"""Cross-platform text clipboard helpers.

On Windows this calls the Win32 clipboard API directly via ``ctypes`` (no
``clip.exe`` subprocess, no PowerShell pipeline). Strings written this way keep
their exact characters and contain **no trailing newline**, so PowerShell /
PSReadLine never treats them as multi-line pastes.

On macOS / Linux it uses native command-line clipboard tools when present
(``pbcopy``/``pbpaste``, ``wl-copy``/``wl-paste``, ``xclip`` or ``xsel``) and raises
a clean :class:`ClipboardError` when none is available.
"""

from __future__ import annotations

import ctypes
import functools
from ctypes import wintypes
import shutil
import subprocess
import sys
import time

from ..core.errors import OtaError

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_OPEN_RETRIES = 12
_OPEN_RETRY_DELAY = 0.02
_CMD_TIMEOUT_SECONDS = 5


class ClipboardError(OtaError):
    code = "clipboard_error"
    default_hint = "Windows 下如提示剪贴板被占用可稍后重试；Linux/macOS 需系统装有 wl-clipboard、xclip、xsel 或 pbcopy。"


@functools.lru_cache(maxsize=1)
def _win32_lib():
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    return user32, kernel32


class _Win32ClipboardGuard:
    """Open the Windows clipboard with brief retry on transient lock, always close."""

    def __init__(self) -> None:
        self.user32 = None

    def __enter__(self):
        user32, _ = _win32_lib()
        self.user32 = user32
        for attempt in range(_OPEN_RETRIES):
            if user32.OpenClipboard(None):
                return user32
            if attempt + 1 < _OPEN_RETRIES:
                time.sleep(_OPEN_RETRY_DELAY)
        raise ClipboardError(
            "系统剪贴板正被其它程序占用，暂时无法打开",
            hint="请关闭正在复制内容的程序或稍后重试同一命令。",
        )

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.user32 is not None:
            self.user32.CloseClipboard()
            self.user32 = None


def _win32_read_text() -> str:
    _, kernel32 = _win32_lib()
    if not _win32_lib()[0].IsClipboardFormatAvailable(CF_UNICODETEXT):
        return ""
    with _Win32ClipboardGuard() as user32:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            raise ClipboardError("无法读取系统剪贴板内存块")
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)


def _win32_write_text(text: str) -> None:
    _, kernel32 = _win32_lib()
    payload = (text + "\x00").encode("utf-16-le")
    # Allocate and fill memory before EmptyClipboard so a failed allocation
    # never wipes what the user already had on the clipboard.
    with _Win32ClipboardGuard() as user32:
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
        if not handle:
            raise ClipboardError("为系统剪贴板分配内存失败")
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            kernel32.GlobalFree(handle)
            raise ClipboardError("锁定剪贴板内存块失败")
        try:
            ctypes.memmove(ptr, payload, len(payload))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.EmptyClipboard():
            kernel32.GlobalFree(handle)
            raise ClipboardError("清空系统剪贴板失败")
        # Ownership of ``handle`` transfers to the OS on success and survives
        # this process exiting; never GlobalFree after a successful SetClipboardData.
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise ClipboardError("写入系统剪贴板失败")


def _posix_read_cmd() -> list[str] | None:
    if sys.platform == "darwin" and shutil.which("pbpaste"):
        return ["pbpaste"]
    if shutil.which("wl-paste"):
        return ["wl-paste", "--no-newline"]
    if shutil.which("xclip"):
        return ["xclip", "-selection", "clipboard", "-out"]
    if shutil.which("xsel"):
        return ["xsel", "--clipboard", "--output"]
    return None


def _posix_write_cmd() -> list[str] | None:
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        return ["pbcopy"]
    if shutil.which("wl-copy"):
        return ["wl-copy"]
    if shutil.which("xclip"):
        return ["xclip", "-selection", "clipboard", "-in"]
    if shutil.which("xsel"):
        return ["xsel", "--clipboard", "--input"]
    return None


def read_clipboard_text() -> str:
    """Read plain text from the system clipboard (empty string if clipboard has no text)."""
    if sys.platform == "win32":
        return _win32_read_text()
    cmd = _posix_read_cmd()
    if cmd is None:
        raise ClipboardError(
            "当前系统未找到可用的剪贴板读取工具",
            hint="Linux 请安装 wl-clipboard、xclip 或 xsel（macOS 自带 pbpaste），或改用位置参数直接传入链接。",
        )
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=_CMD_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ClipboardError(f"读取系统剪贴板失败：{exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ClipboardError(f"读取系统剪贴板失败（退出码 {proc.returncode}）：{err or '无错误输出'}")
    return proc.stdout.decode("utf-8", errors="replace")


def set_clipboard_text(text: str) -> None:
    """Write exact text to the system clipboard without appending any newline."""
    if sys.platform == "win32":
        _win32_write_text(text)
        return
    cmd = _posix_write_cmd()
    if cmd is None:
        raise ClipboardError(
            "当前系统未找到可用的剪贴板写入工具",
            hint="Linux 请安装 wl-clipboard、xclip 或 xsel（macOS 自带 pbcopy），或加 --json / --save-links 获取链接。",
        )
    try:
        proc = subprocess.run(
            cmd,
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=_CMD_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ClipboardError(f"写入系统剪贴板失败：{exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ClipboardError(f"写入系统剪贴板失败（退出码 {proc.returncode}）：{err or '无错误输出'}")
