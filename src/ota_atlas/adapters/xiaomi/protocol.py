"""Xiaomi / Redmi public OTA protocol (miotaV3, public stable channel only).

Protocol facts verified on 2026-12-28 against the official endpoint:
- POST form ``q`` (AES-CBC/PKCS7 encrypted JSON, URL-safe base64), ``t`` (empty
  for the public channel) and ``s=1`` (public release; ``s=2`` requires a
  Xiaomi account and is intentionally not implemented).
- AES-128-CBC, key ``miuiotavalided11``, IV ``0102030405060708``. This fixed
  protocol key is used by public open-source clients for the no-login channel.
- The decrypted response contains ``CurrentRom`` / ``LatestRom`` / ``IncrementRom``
  with fields version, filename, md5, filesize, codebase, osbigversion, changelog...
- Download links live under ``superota.d.miui.com`` (primary) and ``ultimateota.d.miui.com``
  (mirror 1); ``cdnorg.d.miui.com`` is kept as last fallback mirror because it stalled on
  multi-MB Range downloads during 2026-12-28 verification (HEAD/small reads worked).
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ...core.errors import InvalidQueryError
from ...core.adapter import ParsedLink

PROTOCOL_KEY = b"miuiotavalided11"
PROTOCOL_IV = b"0102030405060708"

HOST_CN = "https://update.miui.com"
HOST_INTL = "https://update.intl.miui.com"
MIOTA_PATH = "/updates/miotaV3.php"

DOWNLOAD_HOSTS = (
    # Verified 2026-12-28: cdnorg returned 206 then stalled (0 bytes / ReadTimeout on multi-MB ranges)
    # from this network, while superota & ultimateota sustained ~10 MiB/s on a single stream.
    "https://superota.d.miui.com",
    "https://ultimateota.d.miui.com",
    "https://cdnorg.d.miui.com",
)

# Android letter -> version (Xiaomi version suffix, e.g. OS2.0.5.0.VNCCNXM -> V)
_ANDROID_LETTERS: dict[str, str] = {
    "X": "17.0",
    "W": "16.0",
    "V": "15.0",
    "U": "14.0",
    "T": "13.0",
    "S": "12.0",
    "R": "11.0",
    "Q": "10.0",
    "P": "9.0",
    "O": "8.1",
    "N": "7.1",
    "M": "6.0",
    "L": "5.1",
    "K": "4.4",
}
_VERSION_LETTER_RE = re.compile(r"\.([A-Z])[A-Z0-9]{3,}$")


@dataclass(frozen=True)
class XiaomiRegion:
    key: str
    api_region: str
    suffix: str  # appended to the codename to build codeNameExt
    lang: str
    host: str


REGIONS: dict[str, XiaomiRegion] = {
    "cn": XiaomiRegion("cn", "CN", "", "zh_CN", HOST_CN),
    "global": XiaomiRegion("global", "MI", "_global", "en_US", HOST_INTL),
    "mi": XiaomiRegion("global", "MI", "_global", "en_US", HOST_INTL),
    "gl": XiaomiRegion("global", "MI", "_global", "en_US", HOST_INTL),
    "eea": XiaomiRegion("eea", "EU", "_eea_global", "en_US", HOST_INTL),
    "eu": XiaomiRegion("eea", "EU", "_eea_global", "en_US", HOST_INTL),
    "in": XiaomiRegion("in", "IN", "_in_global", "en_US", HOST_INTL),
    "india": XiaomiRegion("in", "IN", "_in_global", "en_US", HOST_INTL),
    "id": XiaomiRegion("id", "ID", "_id_global", "en_US", HOST_INTL),
    "ru": XiaomiRegion("ru", "RU", "_ru_global", "en_US", HOST_INTL),
    "tr": XiaomiRegion("tr", "TR", "_tr_global", "en_US", HOST_INTL),
    "tw": XiaomiRegion("tw", "TW", "_tw_global", "en_US", HOST_INTL),
    "jp": XiaomiRegion("jp", "JP", "_jp_global", "en_US", HOST_INTL),
    "kr": XiaomiRegion("kr", "KR", "_kr_global", "en_US", HOST_INTL),
    "mx": XiaomiRegion("mx", "MX", "_mx_global", "en_US", HOST_INTL),
    "cl": XiaomiRegion("cl", "CL", "_cl_global", "en_US", HOST_INTL),
    "gt": XiaomiRegion("gt", "GT", "_gt_global", "en_US", HOST_INTL),
    "za": XiaomiRegion("za", "ZA", "_za_global", "en_US", HOST_INTL),
    "lm": XiaomiRegion("lm", "LM", "_lm_global", "en_US", HOST_INTL),
}


def region_profile(region: str) -> XiaomiRegion:
    profile = REGIONS.get(region.strip().lower())
    if profile is None:
        supported = ", ".join(sorted({r.key for r in REGIONS.values()}))
        raise InvalidQueryError(f"小米适配器不支持地区 {region!r}", hint=f"可用地区：{supported}")
    return profile


def code_name_ext(codename: str, profile: XiaomiRegion) -> str:
    base = codename.strip().lower()
    if profile.key == "cn":
        return base
    return f"{base}{profile.suffix}"


def infer_android_version(version: str) -> str | None:
    match = _VERSION_LETTER_RE.search(version.strip().upper())
    if not match:
        return None
    return _ANDROID_LETTERS.get(match.group(1))


def encrypt_payload(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    encryptor = Cipher(algorithms.AES(PROTOCOL_KEY), modes.CBC(PROTOCOL_IV)).encryptor()
    cipher = encryptor.update(padded) + encryptor.finalize()
    return base64.urlsafe_b64encode(cipher).decode("ascii")


def decrypt_response(text: str) -> str:
    raw = base64.b64decode(text.strip())
    decryptor = Cipher(algorithms.AES(PROTOCOL_KEY), modes.CBC(PROTOCOL_IV)).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    return plain.decode("utf-8")


def build_payload(
    *,
    codename: str,
    profile: XiaomiRegion,
    rom_version: str,
    android_version: str,
) -> dict:
    code_ext = code_name_ext(codename, profile)
    version = rom_version.strip().upper()
    payload: dict = {
        "b": "F",  # public release branch only
        "c": android_version,
        "d": code_ext,
        "f": "1",
        "id": "",
        "l": profile.lang,
        "ov": version,
        "p": code_ext,
        "pn": code_ext,
        "r": profile.api_region,
        "security": "",
        "token": "",
        "unlock": "0",
        "v": f"MIUI-{version}",
    }
    try:
        if float(android_version) >= 15.0:
            payload["options"] = {"av": "9.3.7"}
    except ValueError:
        pass
    return payload


def parse_filesize(value: str | int | None) -> int | None:
    """Parse Xiaomi's human readable ``filesize`` (e.g. ``6.0G``) into bytes."""
    if value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().upper().replace("IB", "").replace("B", "")
    if not text:
        return None
    units = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    multiplier = 1
    if text[-1] in units:
        multiplier = units[text[-1]]
        text = text[:-1]
    try:
        return int(float(text) * multiplier)
    except ValueError:
        return None


def filename_without_query(filename: str | None) -> str | None:
    if not filename:
        return None
    return filename.split("?", 1)[0]


def build_download_urls(version: str, filename: str) -> list[str]:
    """Build primary + mirror URLs. ``filename`` keeps its signed query string."""
    return [f"{host}/{version}/{filename}" for host in DOWNLOAD_HOSTS]


def parse_expiry(url: str) -> datetime | None:
    """Return a known expiry for a Xiaomi download URL.

    Verified 2026-12-28: ``?t=<epoch>&s=<hex>`` has ``t`` equal to the request/signing
    timestamp (``t`` was 2 seconds before ``now``), and links still work well after it.
    So ``t`` is NOT an expiry timestamp; expiry is unknown -> return ``None``.
    """
    return None


def flatten_changelog(changelog: object, limit: int = 2000) -> str:
    lines: list[str] = []
    if isinstance(changelog, dict):
        for category, items in changelog.items():
            if category:
                lines.append(str(category))
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("txt"):
                        lines.append(str(item["txt"]).strip())
    text = "\n".join(line for line in lines if line)
    return text[:limit]


def is_xiaomi_download_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https"):
        return False
    if host.endswith(".miui.com") or host == "miui.com":
        return True
    if host.endswith(".aliyuncs.com") and "miui" in host:
        return True
    return False


def parse_link(text: str) -> ParsedLink | None:
    candidate = text.strip()
    if not candidate.lower().startswith(("http://", "https://")):
        return None
    if not is_xiaomi_download_url(candidate):
        return None
    parts = urlsplit(candidate)
    if not parts.path.lower().endswith((".zip", ".tgz", ".ozip")):
        return None
    filename = parts.path.rsplit("/", 1)[-1]
    return ParsedLink(
        adapter_id="xiaomi",
        kind="xiaomi_direct",
        url=candidate,
        dynamic=False,
        params={"filename": filename, "host": parts.hostname or ""},
    )
