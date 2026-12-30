"""Application settings: defaults + optional TOML file (config/config.toml)."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, Field

PROJECT_ROOT_MARKER = "pyproject.toml"


def default_root() -> Path:
    """Resolve the project root.

    Priority: ``OTA_ATLAS_HOME`` env var -> project root next to the package
    (editable install) -> current working directory. Nothing is written here.
    """
    env = os.environ.get("OTA_ATLAS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    candidate = Path(__file__).resolve().parents[3]
    if (candidate / PROJECT_ROOT_MARKER).exists():
        return candidate
    return Path.cwd()


def _contains_readonly_data(data_dir: Path) -> bool:
    """Return True when ``data_dir`` actually holds bundled read-only datasets."""
    if not data_dir.is_dir():
        return False
    if (data_dir / "xiaomi_devices.json").is_file():
        return True
    catalog = data_dir / "catalog"
    return catalog.is_dir() and any(catalog.glob("*.json"))


def default_data_dir() -> Path:
    """Resolve the read-only ``data/`` directory independently of writable runtime paths.

    Priority:
    1. ``<OTA_ATLAS_HOME>/data`` when it explicitly contains non-empty datasets
       (allows callers to override the bundled catalog via their runtime home);
    2. ``data/`` next to the package checkout root (works even when ``OTA_ATLAS_HOME``
       points to an empty runtime directory);
    3. ``<cwd>/data`` when it contains non-empty datasets (e.g. non-editable runs);
    4. Fallback to the package checkout ``data/`` path when no candidate is populated.

    This function is read-only and never creates directories.
    """
    env = os.environ.get("OTA_ATLAS_HOME")
    if env:
        home_data = Path(env).expanduser().resolve() / "data"
        if _contains_readonly_data(home_data):
            return home_data
    checkout_data = Path(__file__).resolve().parents[3] / "data"
    if _contains_readonly_data(checkout_data):
        return checkout_data
    cwd_data = Path.cwd() / "data"
    if _contains_readonly_data(cwd_data):
        return cwd_data
    return checkout_data


class HttpSettings(BaseModel):
    timeout_connect: float = 10.0
    timeout_read: float = 40.0
    api_min_interval: float = 3.0
    resolve_min_interval: float = 1.0
    jitter: float = 0.3
    max_retries: int = 3
    backoff_base: float = 1.5
    http2: bool = False
    user_agent: str = "OtaAtlas/0.1"


class CacheSettings(BaseModel):
    query_ttl_seconds: int = 21600
    negative_ttl_seconds: int = 300
    history_retention_days: int = 90


class QuerySettings(BaseModel):
    # Read zip metadata over HTTP Range to fill security_patch / publish_time.
    enrich_package_metadata: bool = True


class DownloadSettings(BaseModel):
    segments: int = 4
    chunk_size: int = 8 * 1024 * 1024
    retries: int = 3
    verify: bool = True
    # friendly: English device name + region; original: keep source filename.
    naming: str = "friendly"
    naming_template: str = "{device} ({codename})_{version}_{region}"
    naming_fallback: str = "original"


class ExtractSettings(BaseModel):
    output_dir: str = "extracted"


class LoggingSettings(BaseModel):
    level: str = "INFO"
    rotation: str = "5 MB"
    retention_days: int = 14


class PathsSettings(BaseModel):
    downloads_dir: str = "downloads"
    var_dir: str = "var"
    logs_dir: str = "logs"
    config_file: str = "config/config.toml"


class AppSettings(BaseModel):
    root: Path = Field(default_factory=default_root)
    http: HttpSettings = Field(default_factory=HttpSettings)
    cache: CacheSettings = Field(default_factory=CacheSettings)
    query: QuerySettings = Field(default_factory=QuerySettings)
    download: DownloadSettings = Field(default_factory=DownloadSettings)
    extract: ExtractSettings = Field(default_factory=ExtractSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    paths: PathsSettings = Field(default_factory=PathsSettings)

    def _resolve(self, value: str) -> Path:
        path = Path(value).expanduser()
        return path if path.is_absolute() else (self.root / path)

    @property
    def config_path(self) -> Path:
        return self._resolve(self.paths.config_file)

    @property
    def downloads_path(self) -> Path:
        return self._resolve(self.paths.downloads_dir)

    @property
    def var_path(self) -> Path:
        return self._resolve(self.paths.var_dir)

    @property
    def logs_path(self) -> Path:
        return self._resolve(self.paths.logs_dir)

    @property
    def extracted_path(self) -> Path:
        return self._resolve(self.extract.output_dir)

    @property
    def db_path(self) -> Path:
        return self.var_path / "ota.db"

    def ensure_dirs(self) -> None:
        for path in (self.downloads_path, self.var_path, self.logs_path, self.extracted_path):
            path.mkdir(parents=True, exist_ok=True)


def load_settings(root: Path | None = None, config_file: Path | None = None) -> AppSettings:
    """Load settings from ``config/config.toml`` when present, otherwise defaults."""
    base = (root or default_root()).expanduser().resolve()
    cfg_path = config_file or (base / "config" / "config.toml")
    data: dict = {}
    if cfg_path.exists():
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
    data["root"] = base
    return AppSettings.model_validate(data)
