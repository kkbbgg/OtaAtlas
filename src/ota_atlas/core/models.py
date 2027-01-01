"""Public data models shared by all brand adapters."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Brand(str, Enum):
    """Built-in brand ids.

    Brand ids are plain strings in every model so that third-party adapters can
    introduce new brands (e.g. ``vivo`` / ``honor``) without touching the core.
    """

    OPPO = "oppo"
    ONEPLUS = "oneplus"
    REALME = "realme"
    XIAOMI = "xiaomi"
    REDMI = "redmi"


BRAND_LABELS: dict[str, str] = {
    "oppo": "OPPO",
    "oneplus": "一加",
    "realme": "realme",
    "xiaomi": "小米",
    "redmi": "Redmi",
}


def brand_label(brand: str) -> str:
    return BRAND_LABELS.get(brand, brand)


class Capability(str, Enum):
    SEARCH = "search"
    RESOLVE = "resolve"
    PACKAGE_INSPECT = "package_inspect"


class PackageFormat(str, Enum):
    ZIP = "zip"
    OZIP = "ozip"
    TGZ = "tgz"
    UNKNOWN = "unknown"


class SourceKind(str, Enum):
    QUERY_API = "query_api"
    USER_LINK = "user_link"


class DeviceQuery(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    brand: str
    model: str = Field(min_length=1, description="Device codename, e.g. houji / PJZ110 / RMX3706")
    region: str = "cn"
    branch: str = "stable"
    current_version: str = ""
    android_version: str | None = None
    carrier: str | None = None

    @field_validator("brand", mode="before")
    @classmethod
    def _brand(cls, value: Any) -> Any:
        if isinstance(value, Brand):
            return value.value
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("region", "branch", mode="before")
    @classmethod
    def _lower(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("branch", mode="before")
    @classmethod
    def _branch(cls, value: Any) -> Any:
        if isinstance(value, str):
            normalized = value.strip().lower()
            aliases = {"release": "stable", "f": "stable", "formal": "stable", "dev": "beta", "x": "beta"}
            return aliases.get(normalized, normalized)
        return value


class OtaPackage(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    id: str
    brand: str
    sub_brand: str | None = None
    model_code: str
    device_name: str | None = None
    region: str
    branch: str = "stable"
    os_version: str | None = None
    ota_version: str
    android_version: str | None = None
    security_patch: str | None = None
    publish_time: str | None = None
    size_bytes: int | None = None
    md5: str | None = None
    sha256: str | None = None
    package_type: str = "full"
    format: PackageFormat = PackageFormat.UNKNOWN
    filename: str | None = None
    download_url: str
    mirror_urls: list[str] = Field(default_factory=list)
    source: SourceKind = SourceKind.QUERY_API
    fetched_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime | None = None
    notes: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class ResolvedLink(BaseModel):
    url: str
    source_link: str
    resolved_at: datetime
    expires_at: datetime | None = None
    ttl_seconds: int | None = None
    required_headers: dict[str, str] = Field(default_factory=dict)
    filename: str | None = None
    size_bytes: int | None = None
    status_code: int = 302

    def is_expired(self, now: datetime | None = None, margin_seconds: int = 30) -> bool:
        if self.expires_at is None:
            return False
        current = now or utcnow()
        return (self.expires_at - current).total_seconds() <= margin_seconds


class VerifyResult(BaseModel):
    path: str
    size_bytes: int
    md5: str | None = None
    sha256: str | None = None
    expected_md5: str | None = None
    expected_sha256: str | None = None
    ok: bool | None = None
    mismatches: list[str] = Field(default_factory=list)


class DownloadResult(BaseModel):
    path: str
    filename: str
    bytes_downloaded: int
    total_bytes: int
    md5: str | None = None
    sha256: str | None = None
    verified: bool | None = None
    resumed: bool = False
    attempts: int = 1
    elapsed_seconds: float = 0.0
    url: str
    original_filename: str | None = None
    requested_filename: str | None = None
    naming_mode: str = "original"
    naming_fallback: bool = False
    naming_fallback_reason: str | None = None
    downloaded_from_host: str | None = None


class PartitionInfo(BaseModel):
    name: str
    size: int
    sha256: str | None = None
    ops_count: int = 0
    op_types: dict[str, int] = Field(default_factory=dict)
    extractable: bool = True
    reason: str | None = None


class ExtractResult(BaseModel):
    partition: str
    path: str
    size_bytes: int
    sha256: str | None = None
    verified: bool | None = None
    skipped: bool = False
    source_mode: str = "remote"
    elapsed_seconds: float = 0.0


class QueryResult(BaseModel):
    packages: list[OtaPackage]
    cached: bool = False
    fetched_at: datetime = Field(default_factory=utcnow)
    adapter_id: str
    warnings: list[str] = Field(default_factory=list)


class ResolveResult(BaseModel):
    resolved: ResolvedLink
    adapter_id: str
    brand: str | None = None
    kind: str


class DeviceInfo(BaseModel):
    codename: str
    names: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=list)


def make_package_id(brand: Brand | str, model_code: str, region: str, ota_version: str, filename: str | None) -> str:
    brand_value = brand.value if isinstance(brand, Brand) else str(brand)
    raw = "|".join([brand_value, model_code, region, ota_version, filename or ""]).lower()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def normalize_android_version(value: str | None) -> str | None:
    """Normalize 'Android 13' / '13' / '15.0' to a comparable short form."""
    if not value:
        return None
    text = value.strip()
    if text.lower().startswith("android"):
        text = text[7:].strip()
    if not text:
        return None
    try:
        parts = text.split(".")
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
        return f"{major}.{minor}"
    except (ValueError, IndexError):
        return text
