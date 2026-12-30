from __future__ import annotations

import json
from pathlib import Path

import pytest
from loguru import logger

from ota_atlas.infra.config import AppSettings

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _close_loguru_handlers():
    """Close file log handlers after each test so Windows temp dirs can be deleted cleanly."""
    yield
    logger.remove()


@pytest.fixture
def settings(tmp_path: Path) -> AppSettings:
    s = AppSettings(root=tmp_path)
    s.ensure_dirs()
    return s


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))
