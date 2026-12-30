"""Download filename planning: friendly English names with safe fallback to the original name.

Friendly template (default): ``{device} ({codename})_{version}_{region}`` + original extension,
e.g. ``OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip``.

Any naming problem (missing inputs, invalid/long name, existing target with different
content, rename failure) falls back to the original filename and records a reason so
the CLI/UI can tell the user. Verification never depends on the filename.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .models import OtaPackage

MAX_FILENAME_LENGTH = 160

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_EXT_RE = re.compile(r"(\.[A-Za-z0-9]{1,8})$")
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}

DEFAULT_TEMPLATE = "{device} ({codename})_{version}_{region}"


class NamingError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class NamingPlan:
    filename: str
    original_filename: str
    requested_filename: str | None = None
    mode: str = "friendly"  # friendly | original | fallback_original
    fallback: bool = False
    reason: str | None = None
    original_collision: bool = False

    @property
    def used_original(self) -> bool:
        return self.mode in ("original", "fallback_original")


def extension_of(filename: str | None) -> str:
    if not filename:
        return ""
    match = _EXT_RE.search(filename.split("?", 1)[0])
    return match.group(1).lower() if match else ""


def sanitize_filename(name: str | None, *, default: str = "download.bin", max_length: int = MAX_FILENAME_LENGTH) -> str:
    """Make a string safe as a Windows/Linux filename (never raises)."""
    raw = (name or "").split("?", 1)[0].strip()
    raw = _INVALID_FILENAME_RE.sub("_", raw)
    raw = _WHITESPACE_RE.sub(" ", raw).strip().rstrip(" .")
    if not raw:
        return default
    stem, dot, suffix = raw.rpartition(".")
    if not dot:
        stem, suffix = raw, ""
    if stem.upper() in _RESERVED_NAMES:
        stem = f"_{stem}"
    max_stem = max(1, max_length - (len(suffix) + 1 if suffix else 0))
    if len(stem) > max_stem:
        stem = stem[:max_stem].rstrip(" .")
        if not stem:
            stem = "_"
    return f"{stem}.{suffix}" if suffix else stem


def _clean_component(value: str | None) -> str:
    text = _INVALID_FILENAME_RE.sub("_", (value or "").strip())
    return _WHITESPACE_RE.sub(" ", text).strip().rstrip(" .")


def version_label_from_package(package: OtaPackage) -> str:
    """Version label used in friendly filenames.

    OPlus: strip the leading ``<MODEL>_`` from ``version_name``
    (``PJX110_17.0.1.200(CN01)`` -> ``17.0.1.200(CN01)``).
    Xiaomi: ``ota_version`` (e.g. ``OS2.0.215.0.VNCCNXM``).
    """
    version_name = str(package.extra.get("version_name") or "").strip()
    model = package.model_code.strip()
    if version_name:
        prefix = f"{model}_"
        if model and version_name.upper().startswith(prefix.upper()):
            return version_name[len(prefix) :]
        return version_name
    return package.ota_version


def build_friendly_filename(
    *,
    original_filename: str,
    device: str | None,
    codename: str | None,
    version: str | None,
    region: str | None,
    template: str = DEFAULT_TEMPLATE,
    max_length: int = MAX_FILENAME_LENGTH,
) -> str:
    device_c = _clean_component(device)
    codename_c = _clean_component(codename)
    version_c = _clean_component(version)
    region_c = _clean_component(region).upper()
    if not device_c:
        raise NamingError("missing_device_name")
    if not codename_c:
        raise NamingError("missing_codename")
    if not version_c:
        raise NamingError("missing_version")
    if not region_c:
        raise NamingError("missing_region")

    try:
        rendered = template.format(device=device_c, codename=codename_c, version=version_c, region=region_c)
    except (KeyError, IndexError, ValueError) as exc:
        raise NamingError(f"invalid_template: {type(exc).__name__}") from exc

    stem = _INVALID_FILENAME_RE.sub("_", rendered)
    stem = _WHITESPACE_RE.sub(" ", stem).strip().rstrip(" .")
    if not stem:
        raise NamingError("empty_name")
    if stem.split(".", 1)[0].upper() in _RESERVED_NAMES:
        raise NamingError("reserved_name")

    ext = extension_of(original_filename)
    filename = f"{stem}{ext}"
    if len(filename) > max_length:
        raise NamingError("name_too_long")
    return filename


def plan_original(
    original_filename: str | None,
    *,
    reason: str | None = None,
    requested_filename: str | None = None,
    fallback: bool = False,
) -> NamingPlan:
    safe_original = sanitize_filename(original_filename or "download.bin")
    return NamingPlan(
        filename=safe_original,
        original_filename=safe_original,
        requested_filename=requested_filename,
        mode="fallback_original" if fallback else "original",
        fallback=fallback,
        reason=reason,
    )


def plan_friendly(
    *,
    original_filename: str | None,
    device: str | None,
    codename: str | None,
    version: str | None,
    region: str | None,
    template: str = DEFAULT_TEMPLATE,
) -> NamingPlan:
    original = sanitize_filename(original_filename or "download.bin")
    try:
        friendly = build_friendly_filename(
            original_filename=original,
            device=device,
            codename=codename,
            version=version,
            region=region,
            template=template,
        )
    except NamingError as exc:
        return NamingPlan(
            filename=original,
            original_filename=original,
            requested_filename=None,
            mode="fallback_original",
            fallback=True,
            reason=exc.reason,
        )
    return NamingPlan(
        filename=friendly,
        original_filename=original,
        requested_filename=friendly,
        mode="friendly",
        fallback=False,
    )


def make_fallback_plan(plan: NamingPlan, reason: str) -> NamingPlan:
    """Return a plan that downloads to the original filename instead of the friendly one."""
    requested = plan.requested_filename or (plan.filename if plan.filename != plan.original_filename else None)
    return NamingPlan(
        filename=plan.original_filename,
        original_filename=plan.original_filename,
        requested_filename=requested,
        mode="fallback_original",
        fallback=True,
        reason=reason,
        original_collision=plan.original_collision,
    )


def with_suffix(filename: str, index: int) -> str:
    """``name.zip`` + 2 -> ``name_2.zip``."""
    stem, dot, suffix = filename.rpartition(".")
    if not dot:
        return f"{filename}_{index}"
    return f"{stem}_{index}.{suffix}"


def humanize_fallback_reason(reason: str | None) -> str:
    if not reason:
        return "未知原因"
    mapping = {
        "missing_device_name": "未找到该机型的英文市场名（机型目录未收录）",
        "missing_codename": "缺少机型代号",
        "missing_version": "缺少版本号",
        "missing_region": "无法确定地区",
        "empty_name": "命名模板生成的文件名为空",
        "reserved_name": "文件名是 Windows 保留名",
        "name_too_long": f"友好文件名超过 {MAX_FILENAME_LENGTH} 字符限制",
        "metadata_unavailable": "无法读取包内版本元数据",
        "metadata_invalid": "包内版本元数据缺少版本/机型信息",
        "conflict": "目标文件已存在且内容不同",
        "rename_failed": "重命名失败（文件被占用或路径不可写）",
        "original_collision": "原文件名也已存在且内容不同，已追加序号",
    }
    if reason in mapping:
        return mapping[reason]
    if reason.startswith("invalid_template"):
        return "命名模板包含未知占位符或语法错误"
    if reason.startswith("rename_failed:"):
        return f"重命名失败（{reason.split(':', 1)[1]}）"
    return reason


def ensure_parent(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
