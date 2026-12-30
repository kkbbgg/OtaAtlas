from __future__ import annotations

import json
from pathlib import Path

import pytest
from loguru import logger

from ota_atlas.infra.config import AppSettings

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolate_ambient_ota_atlas_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolate tests from any ambient OTA_ATLAS_HOME set in the calling shell.

    Simply deleting OTA_ATLAS_HOME makes ``default_root()`` fall back to the repository
    checkout (where pyproject.toml lives), so CLI callbacks (``load_settings`` ->
    ``setup_logging`` -> ``ensure_dirs``) would write ``var/`` and ``logs/ota.log`` into
    the repository itself during pytest runs. Point each test at its own ``tmp_path``
    instead. Individual tests may still override it via ``monkeypatch.setenv``.
    """
    monkeypatch.setenv("OTA_ATLAS_HOME", str(tmp_path / "ota_atlas_home"))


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
