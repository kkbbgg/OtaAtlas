"""Loguru setup: rotating file log with redaction + minimal console output."""

from __future__ import annotations

import sys

from loguru import logger

from .config import AppSettings
from .redact import redact_text


def _redact_filter(record: dict) -> bool:
    record["message"] = redact_text(str(record["message"]))
    return True


def setup_logging(settings: AppSettings, *, console_level: str = "WARNING"):
    settings.ensure_dirs()
    logger.remove()
    logger.add(
        sys.stderr,
        level=console_level,
        format="<level>{level}</level> {message}",
        filter=_redact_filter,
        backtrace=False,
        diagnose=False,
    )
    logger.add(
        settings.logs_path / "ota.log",
        level=settings.logging.level.upper(),
        rotation=settings.logging.rotation,
        retention=f"{settings.logging.retention_days} days",
        encoding="utf-8",
        filter=_redact_filter,
        format="{time:YYYY-MM-DD HH:mm:ss} | {level:<7} | {message}",
    )
    return logger
