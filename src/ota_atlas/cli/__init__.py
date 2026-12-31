"""CLI package bootstrap (encoding-safe stdio defaults for Windows pipes)."""

from __future__ import annotations

import os
import sys


def configure_stdio_utf8() -> None:
    """Keep redirected/piped stdio from crashing or mojibake-ing on non-UTF-8 locales.

    On Windows pipes ``sys.stdout.encoding`` defaults to the ANSI code page
    (``cp1252`` on English systems, ``gbk`` on Simplified Chinese systems), while
    CLI help/tables and ``[Console]::OutputEncoding`` in our PowerShell session use
    Chinese text and UTF-8. Encoding Chinese into ``cp1252`` raises
    ``UnicodeEncodeError`` unless reconfigured.

    - Non-TTY streams without an explicit ``PYTHONIOENCODING`` become UTF-8.
    - Streams with explicit ``PYTHONIOENCODING`` keep their requested encoding.
    - All stdio streams get ``errors="replace"`` so printing never raises.
    """
    raw_env = os.environ.get("PYTHONIOENCODING", "")
    explicit_enc = bool(raw_env.split(":", 1)[0].strip())
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            is_tty = bool(stream.isatty())
        except (OSError, ValueError):
            is_tty = False
        try:
            if not is_tty and not explicit_enc:
                reconfigure(encoding="utf-8", errors="replace")
            else:
                reconfigure(errors="replace")
        except (ValueError, OSError):
            # StringIO-like or already-closed streams may not support reconfigure.
            continue


configure_stdio_utf8()
