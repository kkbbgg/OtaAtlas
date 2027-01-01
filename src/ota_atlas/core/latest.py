"""Locate the latest official full OTA package for a device model.

Tier B strategy:
1. Query a community index in real time (with mirror failover and local caching).
2. Verify the candidate link against official servers (redirect resolution and
   zip ``metadata`` inspection for OPLUS, official CDN Range probe for Xiaomi).
3. If the live index fails / times out / lacks the model, fall back to local
   verified history and the bundled official snapshot, then **automatically
   query the vendor's official OTA API** for a newer build. Whichever version is
   genuinely newer (snapshot vs. official API) is used, and the decision is
   reported explicitly to the caller.

No historical-by-name downloader is implemented: older versions are listed
read-only for use with ``ota download <link>`` or ``ota extract <link>``.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import ssl
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

from ..infra.config import default_data_dir
from ..infra.range_source import HttpRangeSource
from ..infra.remote_zip import RemoteZipReader, parse_key_value_lines
from ..adapters.xiaomi.protocol import is_xiaomi_download_url
from .errors import OtaError
from .models import DeviceQuery, utcnow

# Community index defaults (override repo via env vars if a community project moves).
DEFAULT_OPLUS_INDEX_REPO = "chlink2025/oplusrom"
DEFAULT_OPLUS_INDEX_BRANCH = "main"
DEFAULT_XIAOMI_INDEX_REPO = "XiaomiFirmwareUpdater/miui-updates-tracker"
DEFAULT_XIAOMI_INDEX_BRANCH = "master"
DEFAULT_XIAOMI_INDEX_FILE = "data/latest.yml"

# Cache keys stored in the project SQLite Store (respects OTA_ATLAS_HOME isolation).
_KV_OPLUS_TREE_LAST_GOOD = "index_oplus_tree:last_good"
_KV_XIAOMI_YML_LAST_GOOD = "index_xiaomi_yml:last_good"
_CACHE_XIAOMI_YML_HOT = "index:xiaomi:latest_yml:v1"
_CACHE_OPLUS_TREE_HOT = "index:oplus:tree:v1"
_CACHE_TTL_SECONDS = 1800  # 30 minutes hot cache for parsed index payloads

_DOWNLOADCHECK_RE = re.compile(r"https://[^\s\"'<>\\]+downloadCheck\?[^\s\"'<>\\]+")
_OPLUS_OFFICIAL_ZIP_RE = re.compile(
    r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:allawnfs|allawnos|allawnofs)\.com/[^\s\"'<>\\]+?\.zip(?:\?[^\s\"'<>\\]*)?",
    re.IGNORECASE,
)


def _extract_oplus_links(text: str) -> list[str]:
    """Extract official OTA links from community txt files.

    Prefers long-lived ``downloadCheck`` entry links. Falls back to official
    ``*.allawnfs.com`` / ``*.allawnos.com`` / ``*.allawnofs.com`` direct ``.zip`` links
    that do NOT carry short-TTL signature/expiry parameters (some older community
    entries only store such direct official URLs).
    """
    cleaned = html.unescape(text or "")
    dc = _DOWNLOADCHECK_RE.findall(cleaned)
    if dc:
        return list(dict.fromkeys(dc))
    out: list[str] = []
    for m in _OPLUS_OFFICIAL_ZIP_RE.findall(cleaned):
        u = m.rstrip(").,;，。；")
        low = u.lower()
        if "?" in low and ("expires=" in low or "signature=" in low or "sign=" in low):
            continue
        if u not in out:
            out.append(u)
    return out
_OPLUS_MODEL_PREFIX_RE = re.compile(r"^([A-Z]{1,5}[0-9A-Z]{3,9})_(.+)$")
_REGION_TAG_MAP = {"(GLO)": "global", "(IN)": "in", "(EU)": "eu", "(CN)": "cn"}
_REGION_SUFFIX_MAP = {
    "cn": ("CNXM",),
    "global": ("MIXM", "GLO"),
    "gl": ("MIXM", "GLO"),
    "eea": ("EUXM",),
    "eu": ("EUXM",),
    "in": ("INXM",),
}


# --------------------------------------------------------------------- models
class PackageCandidate(BaseModel):
    url: str
    version_label: str
    ota_version: str | None = None
    size_bytes: int | None = None
    md5: str | None = None
    region: str = "cn"
    origin: str = "unknown"  # oplus-index / miui-index / snapshot / verified-cache
    snapshot_date: str | None = None
    meta_path: str | None = None  # index-internal locator (e.g. txt path in repo), never a private link


class LocatedPackage(BaseModel):
    brand: str
    adapter_id: str
    model_code: str
    display_name: str
    chinese_name: str | None = None
    region: str = "cn"

    source_url: str
    version_label: str
    ota_version: str | None = None
    size_bytes: int | None = None
    md5: str | None = None

    origin_type: str
    origin_detail: str
    index_attempted: bool = False
    index_status: str | None = None
    official_refresh_attempted: bool = False
    official_refresh_status: str | None = None
    notes: list[str] = Field(default_factory=list)

    def headline_name(self) -> str:
        if self.chinese_name and self.chinese_name.lower() not in self.display_name.lower():
            return f"{self.display_name}（{self.chinese_name}）"
        return self.display_name


class VersionListItem(BaseModel):
    version_label: str
    url: str
    size_bytes: int | None = None
    region: str = "cn"
    source: str
    recommended: bool = False


class LatestLookupError(OtaError):
    """Raised when neither live indexes nor verified snapshots yield a valid package."""

    code = "latest_lookup_failed"


# -------------------------------------------------------------- pure helpers
def version_sort_key(label: str | None) -> tuple[int, ...]:
    """Numeric tuple key for comparing dotted OTA / MIUI versions safely.

    ``16.0.5.1301`` > ``16.0.5.701`` (unlike lexicographic string sorting), and
    ``OS4.0.2.0`` > ``OS2.0.215.0``. Strips model prefixes, parenthesised region
    tags (e.g. ``(CN01)``), and trailing ``_xxxx_YYYYMMDDHHMM`` internal stamps.
    """
    s = (label or "").strip()
    if not s:
        return (0,) * 8
    s = re.sub(r"^\S+?_(?=\d)", "", s) if re.match(r"^[A-Z]{1,5}\d{3,5}_", s) else s
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"_\d{3,}_\d{10,}$", "", s)
    s = re.sub(r"^\s*(?:OS|V)", "", s, flags=re.IGNORECASE)
    nums = [int(n) for n in re.findall(r"\d+", s)]
    if not nums:
        return (0,) * 8
    return tuple((nums + [0] * 8)[:8])


def parse_miui_tracker_yml(text: str) -> list[dict[str, str]]:
    """Parse the flat list-of-mappings format used by miui-updates-tracker latest.yml.

    Implemented with stdlib only so OtaAtlas does not need to add PyYAML.
    """
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        stripped = raw_line.strip()
        if stripped.startswith("- "):
            if current:
                entries.append(current)
            current = {}
            stripped = stripped[2:].strip()
        if current is None or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if value in ("null", "Null", "NULL", "~"):
            value = ""
        current[key.strip()] = value
    if current:
        entries.append(current)
    return entries


def _is_oplus_model_code(text: str) -> bool:
    return bool(re.match(r"^[A-Z]{2,5}[0-9A-Z]{3,9}$", text.strip().upper()))


_XIAOMI_VERSION_REGION_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("CNXM", "cn"),
    ("MIXM", "global"),
    ("EUXM", "eu"),
    ("INXM", "in"),
    ("IDXM", "id"),
    ("RUXM", "ru"),
    ("TRXM", "tr"),
    ("TWXM", "tw"),
    ("JPXM", "jp"),
    ("KRXM", "kr"),
)


def _xiaomi_entry_region(entry: dict[str, str], default_region: str) -> str:
    """Infer the actual region tag of a miui-updates-tracker entry.

    Used so that cross-region fallback listings label each package with its real
    region (e.g. ``global``) instead of the requested region or a literal "other".
    """
    ver = (entry.get("version") or "").strip().upper()
    for suffix, region_code in _XIAOMI_VERSION_REGION_SUFFIXES:
        if ver.endswith(suffix):
            return region_code
    raw_reg = (entry.get("region") or "").strip().lower()
    if raw_reg:
        aliases = {"china": "cn", "global": "global", "eea": "eu", "europe": "eu", "india": "in"}
        return aliases.get(raw_reg, raw_reg)
    return default_region


def _size_str_to_bytes(text: str | None) -> int | None:
    if not text:
        return None
    m = re.search(r"([\d.]+)\s*(GB|MB|TB|B)", text, flags=re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).upper()
    factor = {"B": 1, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}.get(unit, 1)
    return int(val * factor)


def _ota_downloadcheck_url(pkg: Any) -> str | None:
    """Prefer long-lived ``downloadCheck`` entry links over short-lived CDN URLs."""
    candidates = list(getattr(pkg, "mirror_urls", None) or []) + [getattr(pkg, "download_url", "") or ""]
    for u in candidates:
        if u and "downloadcheck" in u.lower():
            return u
    for u in candidates:
        if u and "allawnfs.com" in u.lower() and "expires" not in u.lower():
            return u
    return None


def _region_from_entry_region_tag(dir_part: str) -> str:
    for tag, reg in _REGION_TAG_MAP.items():
        if tag.lower() in dir_part.lower():
            return reg
    return "cn"


# ------------------------------------------------------------------ service
class LatestPackageResolver:
    """Find and verify the latest official full package URL for a device."""

    def __init__(
        self,
        rt: Any,
        *,
        snapshot_path: Path | None = None,
        oplus_index_repo: str | None = None,
        xiaomi_index_repo: str | None = None,
        connect_timeout: float = 6.0,
        index_read_timeout: float = 15.0,
        yml_read_timeout: float = 20.0,
        sleep_fn: Any = time.sleep,
        client: httpx.Client | None = None,
    ) -> None:
        self.rt = rt
        self.snapshot_path = Path(snapshot_path) if snapshot_path else (default_data_dir() / "latest_snapshot.json")
        self.oplus_index_repo = oplus_index_repo or os.environ.get("OTA_ATLAS_OPLUS_INDEX_REPO") or DEFAULT_OPLUS_INDEX_REPO
        self.oplus_index_branch = os.environ.get("OTA_ATLAS_OPLUS_INDEX_BRANCH") or DEFAULT_OPLUS_INDEX_BRANCH
        self.xiaomi_index_repo = xiaomi_index_repo or os.environ.get("OTA_ATLAS_XIAOMI_INDEX_REPO") or DEFAULT_XIAOMI_INDEX_REPO
        self.xiaomi_index_branch = os.environ.get("OTA_ATLAS_XIAOMI_INDEX_BRANCH") or DEFAULT_XIAOMI_INDEX_BRANCH
        self.connect_timeout = connect_timeout
        self.index_read_timeout = index_read_timeout
        self.yml_read_timeout = yml_read_timeout
        self._sleep = sleep_fn
        self._owns_client = client is None
        # Use OS-trusted root CAs (ssl.create_default_context) for community index fetches:
        # on Windows this honours user-installed root certificates (e.g. local accelerator
        # tools such as Watt Toolkit) while keeping strict certificate verification on.
        self._index_client = client or httpx.Client(verify=ssl.create_default_context(), follow_redirects=True)

    def close(self) -> None:
        if self._owns_client and self._index_client is not None:
            self._index_client.close()

    # --------------------------------------------------------- low-level HTTP
    def _http_get(self, url: str, *, read_timeout: float | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
        client: httpx.Client = self._index_client
        timeout = httpx.Timeout(read_timeout or self.index_read_timeout, connect=self.connect_timeout)
        hdrs = {"User-Agent": "OtaAtlas-latest-resolver"}
        if headers:
            hdrs.update(headers)
        resp = client.get(url, timeout=timeout, follow_redirects=True, headers=hdrs)
        if resp.status_code >= 400:
            raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
        return resp

    def _fetch_github_file_text(self, repo: str, branch: str, repo_path: str, *, read_timeout: float | None = None) -> tuple[str, str]:
        """Fetch a file from a GitHub repo trying jsDelivr CDN, GitHub Raw and Contents API in order.

        jsDelivr is tried first because raw.githubusercontent.com often suffers high
        latency or multi-second stalls on residential networks, which previously
        caused every cold index lookup to wait for a slow Raw download/timeout first.
        Falls back automatically to GitHub Raw and then the GitHub Contents API.
        """
        quoted = quote(repo_path, safe="/")
        attempts: list[str] = []
        urls = [
            ("jsDelivr CDN", f"https://cdn.jsdelivr.net/gh/{repo}@{branch}/{quoted}"),
            ("GitHub Raw", f"https://raw.githubusercontent.com/{repo}/{branch}/{quoted}"),
            ("GitHub Contents API", f"https://api.github.com/repos/{repo}/contents/{quoted}?ref={quote(branch, safe='')}"),
        ]
        for label, url in urls:
            try:
                resp = self._http_get(url, read_timeout=read_timeout)
                if label == "GitHub Contents API":
                    payload = resp.json()
                    raw_b64 = str(payload.get("content") or "").replace("\n", "")
                    if not raw_b64 and payload.get("encoding") != "base64":
                        raise ValueError("Contents API response has no inline content")
                    text = base64.b64decode(raw_b64).decode("utf-8", "replace")
                else:
                    text = resp.text
                if not text.strip():
                    raise ValueError("empty response body")
                return text, f"{label} ({repo})"
            except Exception as exc:
                attempts.append(f"{label}: {type(exc).__name__}")
        raise LatestLookupError(f"社区索引拉取失败（{'；'.join(attempts)}）")

    # ----------------------------------------------------- cached index access
    def _oplus_index_paths(self) -> tuple[list[str], bool]:
        """Return all links/*.txt paths in the oplus index; (paths, from_persistent_cache)."""
        cache_key = _CACHE_OPLUS_TREE_HOT
        cached = self.rt.store.get_cache(cache_key)
        if cached and isinstance(cached.get("paths"), list):
            return list(cached["paths"]), False

        repo = self.oplus_index_repo
        branch = self.oplus_index_branch
        url = f"https://api.github.com/repos/{repo}/git/trees/{quote(branch, safe='')}?recursive=1"
        try:
            resp = self._http_get(url, read_timeout=self.index_read_timeout)
            data = resp.json()
            paths = [
                str(item["path"])
                for item in data.get("tree", [])
                if item.get("type") == "blob"
                and str(item.get("path", "")).startswith("links/")
                and str(item.get("path", "")).endswith(".txt")
            ]
            if not paths:
                raise ValueError("tree returned 0 links/*.txt paths")
            self.rt.store.set_cache(cache_key, "index", {"paths": paths}, _CACHE_TTL_SECONDS)
            self.rt.store.set_kv(_KV_OPLUS_TREE_LAST_GOOD, {"paths": paths, "saved_at": utcnow().isoformat()})
            return paths, False
        except Exception:
            last_good = self.rt.store.get_kv(_KV_OPLUS_TREE_LAST_GOOD)
            if last_good and isinstance(last_good.get("paths"), list) and last_good["paths"]:
                return list(last_good["paths"]), True
            # Final offline directory fallback: bundled public oplusrom path snapshot.
            bundled_paths = default_data_dir() / "sources" / "oplusrom_link_paths.txt"
            if bundled_paths.exists():
                lines = [ln.strip() for ln in bundled_paths.read_text(encoding="utf-8").splitlines() if ln.strip().startswith("links/")]
                if lines:
                    return lines, True
            raise

    def _xiaomi_index_entries(self) -> tuple[list[dict[str, str]], str, bool]:
        """Return (entries, status_note, from_stale_cache)."""
        hot = self.rt.store.get_cache(_CACHE_XIAOMI_YML_HOT)
        if hot and isinstance(hot.get("entries"), list):
            return list(hot["entries"]), "社区索引本地热缓存（30 分钟内）", False

        try:
            text, transport = self._fetch_github_file_text(
                self.xiaomi_index_repo,
                self.xiaomi_index_branch,
                DEFAULT_XIAOMI_INDEX_FILE,
                read_timeout=self.yml_read_timeout,
            )
            entries = parse_miui_tracker_yml(text)
            if not entries:
                raise ValueError("latest.yml parsed to 0 entries")
            self.rt.store.set_cache(_CACHE_XIAOMI_YML_HOT, "index", {"entries": entries}, _CACHE_TTL_SECONDS)
            self.rt.store.set_kv(
                _KV_XIAOMI_YML_LAST_GOOD,
                {"entries": entries, "saved_at": utcnow().isoformat(), "transport": transport},
            )
            return entries, f"实时社区索引（{transport}）", False
        except Exception as exc:
            last_good = self.rt.store.get_kv(_KV_XIAOMI_YML_LAST_GOOD)
            if last_good and isinstance(last_good.get("entries"), list) and last_good["entries"]:
                saved_at = str(last_good.get("saved_at") or "未知时间")
                return (
                    list(last_good["entries"]),
                    f"社区索引在线拉取失败（{type(exc).__name__}），已使用本机上次成功缓存的索引（保存于 {saved_at}）",
                    True,
                )
            raise

    # ----------------------------------------------------------- live queries
    def _live_oplus_candidates(
        self, model_code: str, region: str, *, max_txt_fetch: int | None = 3
    ) -> tuple[list[PackageCandidate], str, list[dict[str, str]]]:
        """Return (candidates_for_latest, status_note, all_version_entries_for_listing)."""
        paths, from_cache = self._oplus_index_paths()
        wanted_model = model_code.strip().upper()
        region_key = region.strip().lower()

        matched: list[tuple[tuple[int, ...], str, str, str]] = []
        for p in paths:
            parts = p.split("/")
            filename = parts[-1]
            stem = filename[:-4]
            m = _OPLUS_MODEL_PREFIX_RE.match(stem)
            if not m:
                continue
            mcode, ver = m.group(1).upper(), m.group(2).strip()
            if mcode != wanted_model:
                continue
            dir_part = parts[1] if len(parts) >= 3 else ""
            entry_region = _region_from_entry_region_tag(dir_part)
            matched.append((version_sort_key(ver), p, ver, entry_region))

        # Region preference: match requested region first (CN -> cn).
        region_matched = [m for m in matched if m[3] == region_key]
        chosen_pool = region_matched if region_matched else matched
        chosen_pool.sort(key=lambda x: x[0], reverse=True)

        status = (
            f"实时社区索引 oplusrom（使用本机缓存的文件目录，共匹配 {len(chosen_pool)} 个版本）"
            if from_cache
            else f"实时社区索引 oplusrom（匹配到 {len(chosen_pool)} 个版本）"
        )

        listing: list[dict[str, str]] = []
        for _vk, p, ver, reg in chosen_pool:
            listing.append({"version_label": ver, "meta_path": p, "region": reg})

        candidates: list[PackageCandidate] = []
        errors: list[str] = []
        to_fetch = listing if (max_txt_fetch is None or max_txt_fetch <= 0) else listing[:max_txt_fetch]
        for item in to_fetch:
            try:
                text, transport = self._fetch_github_file_text(
                    self.oplus_index_repo, self.oplus_index_branch, item["meta_path"]
                )
                found = _extract_oplus_links(text)
                if found:
                    item["url"] = found[0]
                    candidates.append(
                        PackageCandidate(
                            url=found[0],
                            version_label=item["version_label"],
                            region=item["region"],
                            origin="oplus-index",
                            meta_path=item["meta_path"],
                        )
                    )
                    status = f"实时社区索引 oplusrom（{transport}，共匹配 {len(listing)} 个版本）"
            except Exception as exc:
                errors.append(f"{item['version_label']}: {type(exc).__name__}")
        if not candidates and errors:
            status += f"；链接文件拉取失败（{errors[0]}）"
        return candidates, status, listing

    def _live_xiaomi_candidates(
        self, codename: str, region: str
    ) -> tuple[list[PackageCandidate], str, list[dict[str, str]]]:
        entries, status, _stale = self._xiaomi_index_entries()
        code = codename.strip().lower()
        region_key = region.strip().lower()

        pool: list[dict[str, str]] = []
        for e in entries:
            if e.get("codename", "").strip().lower() != code:
                continue
            if e.get("branch", "").strip().lower() != "stable":
                continue
            if e.get("method", "").strip().lower() != "recovery":
                continue
            link = e.get("link", "").strip()
            if not link.lower().endswith(".zip") or not is_xiaomi_download_url(link):
                continue
            pool.append(e)

        suffixes = _REGION_SUFFIX_MAP.get(region_key, ())
        if suffixes:
            region_pool = [e for e in pool if e.get("version", "").upper().endswith(tuple(s for s in suffixes if " " not in s))]
        else:
            region_pool = pool
        note = status
        if suffixes and not region_pool and pool:
            note += "（未找到该地区后缀版本，展示全部官方稳定版区域）"
        use_pool = region_pool or pool

        use_pool.sort(
            key=lambda e: (version_sort_key(e.get("version", "")), e.get("date", "")),
            reverse=True,
        )
        listing = [
            {
                "version_label": e.get("version", ""),
                "url": e.get("link", ""),
                "region": _xiaomi_entry_region(e, region_key),
            }
            for e in use_pool
        ]
        candidates = [
            PackageCandidate(
                url=e.get("link", ""),
                version_label=e.get("version", ""),
                ota_version=e.get("version", ""),
                size_bytes=_size_str_to_bytes(e.get("size")),
                md5=e.get("md5") or None,
                region=region_key,
                origin="miui-index",
            )
            for e in use_pool[:10]
        ]
        return candidates, note, listing

    # ------------------------------------------------------ candidate verify
    def _verify_candidate(
        self, cand: PackageCandidate, *, expected_model: str, adapter_id: str
    ) -> PackageCandidate:
        """Verify link resolves on official domains and belongs to the requested model.

        Returns an enriched copy (accurate ``size_bytes`` and in-package version label).
        Raises on any mismatch or unreachable official URL.
        """
        resolved_result = self.rt.resolver.resolve_text(cand.url)
        resolved = resolved_result.resolved
        url = resolved.url
        size_bytes = cand.size_bytes or resolved.size_bytes

        if adapter_id in ("oneplus", "oppo", "realme"):
            def _re_resolve() -> Any:
                return self.rt.resolver.resolve_text(cand.url).resolved

            source = HttpRangeSource(
                self.rt.http.client,
                url,
                headers=resolved.required_headers,
                re_resolve=_re_resolve,
            )
            try:
                with RemoteZipReader(source) as reader:
                    metadata = parse_key_value_lines(reader.read_text("META-INF/com/android/metadata"))
                    total = source.size
            finally:
                source.close()
            pn_raw = (metadata.get("product_name") or "").strip()
            pre_dev = (metadata.get("pre-device") or "").strip()
            pkg_version_name = (metadata.get("version_name") or metadata.get("version_name_show") or "").strip()
            expected_up = expected_model.upper()
            tokens = {
                tok.strip().upper()
                for field_val in (pn_raw, pre_dev)
                for tok in field_val.split(",")
                if tok.strip()
            }
            ver_ok = pkg_version_name.upper().startswith(expected_up + "_") or (
                "_" not in pkg_version_name and pkg_version_name.upper().startswith(expected_up)
            )
            if expected_up not in tokens and not ver_ok:
                raise LatestLookupError(
                    f"包内型号核验不一致：期望 {expected_model}，包内 product_name={pn_raw or '-'}，pre-device={pre_dev or '-'}，已拒绝使用该链接"
                )
            label = pkg_version_name or cand.version_label
            return cand.model_copy(
                update={
                    "version_label": label,
                    "size_bytes": total or size_bytes,
                    "ota_version": cand.ota_version,
                }
            )

        # Xiaomi / Redmi official CDN: verify with a 1-byte Range GET and path version consistency.
        if not is_xiaomi_download_url(url):
            raise LatestLookupError("小米包链接未通过官方域名白名单")
        label = cand.version_label
        if label and label not in url:
            raise LatestLookupError(f"链接路径版本号与索引声明不一致（{label}）")
        headers = dict(resolved.required_headers or {})
        headers["Range"] = "bytes=0-0"
        resp: httpx.Response | None = None
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = self.rt.http.client.get(
                    url, headers=headers, timeout=httpx.Timeout(20.0, connect=10.0), follow_redirects=True
                )
                if resp.status_code in (200, 206):
                    break
            except httpx.TransportError as exc:
                last_exc = exc
                resp = None
            self._sleep(0.8 * (attempt + 1))
        if resp is None:
            raise LatestLookupError(f"官方 CDN 探测网络异常（{type(last_exc).__name__ if last_exc else 'timeout'}）")
        if resp.status_code not in (200, 206):
            raise LatestLookupError(f"官方 CDN 探测返回 HTTP {resp.status_code}")
        content_range = resp.headers.get("content-range") or ""
        m = re.search(r"/(\d+)$", content_range)
        if m:
            size_bytes = int(m.group(1))
        elif resp.headers.get("content-length") and resp.status_code == 200:
            size_bytes = int(resp.headers["content-length"])
        return cand.model_copy(update={"size_bytes": size_bytes})

    # ------------------------------------------------------ bundled snapshot
    def _load_snapshot_data(self) -> dict[str, Any]:
        path = self.snapshot_path
        if not path.exists():
            fallback = default_data_dir() / "latest_snapshot.json"
            if fallback.exists():
                path = fallback
        if not path.exists():
            return {"version": 1, "generated_at": None, "oplus": {}, "xiaomi": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {"version": 1, "generated_at": None, "oplus": {}, "xiaomi": {}}
        data.setdefault("oplus", {})
        data.setdefault("xiaomi", {})
        return data

    def _verified_cache_key(self, adapter_id: str, model_code: str) -> str:
        family = "oplus" if adapter_id in ("oneplus", "oppo", "realme") else "xiaomi"
        return f"latest_verified:{family}:{model_code.strip().lower()}"

    def _save_verified_to_local_cache(self, located: LocatedPackage) -> None:
        payload = {
            "brand": located.brand,
            "adapter_id": located.adapter_id,
            "model_code": located.model_code,
            "region": located.region,
            "url": located.source_url,
            "version_label": located.version_label,
            "ota_version": located.ota_version,
            "size_bytes": located.size_bytes,
            "md5": located.md5,
            "verified_at": utcnow().isoformat(),
        }
        self.rt.store.set_kv(self._verified_cache_key(located.adapter_id, located.model_code), payload)

    # ---------------------------------------------------- official API query
    def _official_packages_for(
        self,
        *,
        adapter_id: str,
        brand: str,
        model_code: str,
        region: str,
        current_version: str,
    ) -> list[Any]:
        q = DeviceQuery(
            brand=brand if adapter_id in ("oppo", "oneplus", "realme") else "xiaomi",
            model=model_code,
            region=region or "cn",
            branch="stable",
            current_version=current_version,
        )
        res = self.rt.query.search(q, use_cache=False, refresh=True)
        return list(res.packages or [])

    def _candidate_from_package(self, pkg: Any, adapter_id: str, region: str) -> PackageCandidate | None:
        if adapter_id in ("oppo", "oneplus", "realme"):
            url = _ota_downloadcheck_url(pkg)
            if not url:
                return None
            label = (pkg.extra or {}).get("version_name") or pkg.ota_version
            return PackageCandidate(
                url=url,
                version_label=label,
                ota_version=pkg.ota_version,
                size_bytes=pkg.size_bytes,
                region=region,
                origin="official-api",
            )
        url = pkg.download_url
        if not url or not is_xiaomi_download_url(url):
            return None
        label = pkg.ota_version
        return PackageCandidate(
            url=url,
            version_label=label,
            ota_version=pkg.ota_version,
            size_bytes=pkg.size_bytes,
            md5=pkg.md5,
            region=region,
            origin="official-api",
        )

    def _refresh_snapshot_via_official(
        self,
        *,
        base_candidate: PackageCandidate,
        adapter_id: str,
        brand: str,
        model_code: str,
        region: str,
        max_hops: int = 4,
    ) -> tuple[PackageCandidate | None, str]:
        """Try to fetch a newer official package starting from the snapshot's OTA version.

        Returns ``(better_verified_candidate_or_None, human_readable_status)``.
        Never returns a version lower than ``base_candidate`` as an upgrade.
        """
        base_key = version_sort_key(base_candidate.version_label)
        cur_ver = (base_candidate.ota_version or "").strip()
        if not cur_ver:
            cur_ver = (
                f"{model_code}_11.A.1_0001_202501010000"
                if adapter_id in ("oneplus", "oppo", "realme")
                else base_candidate.version_label
            )

        has_real_ota_seed = bool((base_candidate.ota_version or "").strip())
        base_ota = cur_ver
        m_code = model_code.strip().upper()
        used_seeds: set[str] = set()
        # Only fall back to branch-entry blind seeds when the snapshot row lacks an internal ota_version.
        seed_pool = (
            [base_ota]
            if has_real_ota_seed
            else (
                [base_ota, f"{m_code}_11.F.1_0001_202501010000", f"{m_code}_11.C.1_0001_202501010000"]
                if adapter_id in ("oneplus", "oppo", "realme")
                else [base_ota]
            )
        )
        max_hops = max(1, min(max_hops, 8))

        for seed_idx, seed in enumerate(seed_pool):
            if seed in used_seeds:
                continue
            used_seeds.add(seed)
            best, msg = self._run_refresh_chain(
                adapter_id=adapter_id,
                brand=brand,
                model_code=model_code,
                region=region,
                base_candidate=base_candidate,
                cur_ver=seed,
                base_key=base_key,
                max_hops=max_hops,
            )
            if best is not None:
                return best, msg
            # If chain already walked >=2 hops (reached some package), its conclusion is authoritative; stop trying seeds.
            if (not has_real_ota_seed) and ("（共 1 跳）" in msg) and seed_idx + 1 < len(seed_pool):
                continue
            if has_real_ota_seed and "官方接口返回 2004" in msg and "（共 1 跳）" in msg:
                base_v = base_candidate.version_label
                return None, (
                    f"已通过厂商官方接口实时补查：当前版本 {base_v} 在官方普通升级通道已是最新"
                    f"（官方返回 2004，无更高版本推送），最终采用版本 {base_v}"
                )
            return None, msg

        base_v = base_candidate.version_label
        return None, f"已尝试官方接口补查更新，但未发现高于 {base_v} 的版本，最终采用版本 {base_v}"

    def _run_refresh_chain(
        self,
        *,
        adapter_id: str,
        brand: str,
        model_code: str,
        region: str,
        base_candidate: PackageCandidate,
        cur_ver: str,
        base_key: tuple[int, ...],
        max_hops: int,
    ) -> tuple[PackageCandidate | None, str]:
        max_steps = max_hops + 2
        best: PackageCandidate | None = None
        best_key = base_key
        chain_top_label: str = ""
        chain_top_key: tuple[int, ...] = (0,)
        seen = {cur_ver}
        steps_tried = 0
        last_note = ""

        for _hop in range(max_steps):
            if _hop >= max_hops and best is not None:
                break
            steps_tried += 1
            try:
                pkgs = self._official_packages_for(
                    adapter_id=adapter_id,
                    brand=brand,
                    model_code=model_code,
                    region=region,
                    current_version=cur_ver,
                )
            except Exception as exc:
                details = getattr(exc, "details", None) or {}
                code = details.get("response_code") or details.get("raw_code") or type(exc).__name__
                exc_low = str(exc).lower()
                if str(code) == "2004" or "responsecode=2004" in exc_low or '"responsecode":2004' in exc_low or "responsecode: 2004" in exc_low:
                    last_note = (
                        "沿普通升级通道已查询到最新（后续探测返回 2004 无更高版本）"
                        if chain_top_label
                        else "官方接口返回 2004（沿普通升级通道无可用包）"
                    )
                else:
                    last_note = f"官方接口返回 {code}"
                break

            hop_candidates: list[PackageCandidate] = []
            next_ota_versions: list[str] = []
            for pkg in pkgs[:2]:
                cand = self._candidate_from_package(pkg, adapter_id, region)
                if cand is None:
                    continue
                try:
                    verified = self._verify_candidate(cand, expected_model=model_code, adapter_id=adapter_id)
                    hop_candidates.append(verified)
                    next_ota_versions.append((pkg.ota_version or "").strip())
                except Exception as exc:
                    last_note = f"官方返回包核验未通过（{exc}）"

            hop_best: PackageCandidate | None = None
            hop_best_key: tuple[int, ...] = (0,)
            for vc in hop_candidates:
                vk = version_sort_key(vc.version_label)
                if vk > hop_best_key:
                    hop_best, hop_best_key = vc, vk

            if hop_best is not None:
                last_note = f"官方返回 {hop_best.version_label}"
                if hop_best_key > chain_top_key:
                    chain_top_key = hop_best_key
                    chain_top_label = hop_best.version_label
                if hop_best_key > best_key:
                    best = hop_best
                    best_key = hop_best_key

            next_ver = ""
            if hop_best is not None and next_ota_versions:
                next_ver = next_ota_versions[0]
            if adapter_id not in ("oneplus", "oppo", "realme"):
                break
            if not next_ver or next_ver in seen or next_ver == cur_ver or hop_best is None:
                break
            seen.add(next_ver)
            cur_ver = next_ver
            self._sleep(0.6)

        if best is not None:
            return best, f"已通过官方接口自动补查到更高版本 {best.version_label}（尝试 {steps_tried} 跳），已自动采用更新版"

        base_v = base_candidate.version_label
        if chain_top_label:
            return None, (
                f"已沿厂商官方普通升级通道补查至最新版本 {chain_top_label}（共 {steps_tried} 跳），"
                f"与快照收录的 {base_v} 相比无更高版本（部分尝鲜/手动全量包不在普通推送通道），最终采用版本 {base_v}"
            )
        if last_note:
            return None, (
                f"已尝试用官方接口补查更新版（{last_note}）（共 {steps_tried} 跳），未获得高于快照 {base_v} 的可验证全量包；"
                f"最终仍采用版本 {base_v}"
            )
        return None, f"已尝试官方接口补查更新（共 {steps_tried} 跳），但未发现高于 {base_v} 的版本，最终采用版本 {base_v}"

    # ----------------------------------------------------------- public APIs
    def resolve_latest(
        self,
        *,
        brand: str,
        adapter_id: str,
        model_code: str,
        display_name: str,
        chinese_name: str | None = None,
        region: str = "cn",
        allow_index: bool = True,
        allow_official_refresh: bool = True,
        max_official_hops: int = 6,
    ) -> LocatedPackage:
        """Locate and verify the latest official full package for ``model_code``."""
        brand_l = brand.strip().lower()
        adapter_l = adapter_id.strip().lower()
        model_clean = model_code.strip()
        region_l = (region or "cn").strip().lower()
        is_oplus = adapter_l in ("oneplus", "oppo", "realme")

        def _make_located(
            cand: PackageCandidate,
            *,
            origin_type: str,
            origin_detail: str,
            index_attempted: bool,
            index_status: str | None,
            refresh_attempted: bool = False,
            refresh_status: str | None = None,
            notes: list[str] | None = None,
        ) -> LocatedPackage:
            loc = LocatedPackage(
                brand=brand_l,
                adapter_id=adapter_l,
                model_code=model_clean,
                display_name=display_name,
                chinese_name=chinese_name,
                region=cand.region or region_l,
                source_url=cand.url,
                version_label=cand.version_label,
                ota_version=cand.ota_version,
                size_bytes=cand.size_bytes,
                md5=cand.md5,
                origin_type=origin_type,
                origin_detail=origin_detail,
                index_attempted=index_attempted,
                index_status=index_status,
                official_refresh_attempted=refresh_attempted,
                official_refresh_status=refresh_status,
                notes=list(notes or []),
            )
            try:
                self._save_verified_to_local_cache(loc)
            except Exception:
                pass
            return loc

        # ---------------------------------------------------- 1. Live index
        index_attempted = False
        index_status: str | None = "未尝试（--no-index 已关闭实时社区索引）"
        index_candidates: list[PackageCandidate] = []
        if allow_index:
            index_attempted = True
            try:
                if is_oplus:
                    index_candidates, index_status, _ = self._live_oplus_candidates(model_clean, region_l)
                else:
                    index_candidates, index_status, _ = self._live_xiaomi_candidates(model_clean, region_l)
            except Exception as exc:
                index_status = f"实时社区索引拉取异常（{type(exc).__name__}: {exc}）"
                index_candidates = []

            verify_errors: list[str] = []
            for cand in index_candidates[:3]:
                try:
                    verified = self._verify_candidate(cand, expected_model=model_clean, adapter_id=adapter_l)
                    extra_notes: list[str] = []
                    if "本机上次成功缓存" in (index_status or "") or "本机缓存" in (index_status or ""):
                        extra_notes.append(index_status or "")
                    return _make_located(
                        verified,
                        origin_type="社区实时索引",
                        origin_detail=index_status or "社区实时索引",
                        index_attempted=True,
                        index_status=index_status,
                        notes=extra_notes,
                    )
                except Exception as exc:
                    verify_errors.append(f"{cand.version_label}: {exc}")

            if index_candidates and verify_errors:
                index_status = f"{index_status}；但前 {len(verify_errors)} 个候选链接官方核验未通过（{verify_errors[0]}）"
            elif not index_candidates and allow_index:
                index_status = f"{index_status}（未返回可用候选链接）"

        # --------------------------------------- 2. Snapshot / local verified
        snap_data = self._load_snapshot_data()
        snap_generated_at = str(snap_data.get("generated_at") or "")[:10] or "未知日期"
        family_key = "oplus" if is_oplus else "xiaomi"
        snap_map = snap_data.get(family_key) or {}
        raw_snap_items = []
        for key_name, val in snap_map.items():
            if str(key_name).strip().lower() == model_clean.lower() and isinstance(val, list):
                raw_snap_items = val
                break

        snapshot_pool: list[PackageCandidate] = []
        for item in raw_snap_items:
            try:
                c = PackageCandidate.model_validate({**item, "origin": "snapshot", "snapshot_date": snap_generated_at})
            except Exception:
                continue
            # Prefer matching region when explicitly present on snapshot rows.
            if region_l and c.region and c.region.lower() != region_l:
                if any(
                    (x.get("region") or region_l).lower() == region_l
                    for x in raw_snap_items
                    if isinstance(x, dict)
                ):
                    continue
            snapshot_pool.append(c)

        cached_pool: list[PackageCandidate] = []
        try:
            kv_val = self.rt.store.get_kv(self._verified_cache_key(adapter_l, model_clean))
            if kv_val and isinstance(kv_val, dict) and kv_val.get("url") and kv_val.get("version_label"):
                cached_pool.append(
                    PackageCandidate(
                        url=kv_val["url"],
                        version_label=kv_val["version_label"],
                        ota_version=kv_val.get("ota_version"),
                        size_bytes=kv_val.get("size_bytes"),
                        md5=kv_val.get("md5"),
                        region=kv_val.get("region") or region_l,
                        origin="verified-cache",
                        snapshot_date=str(kv_val.get("verified_at") or "")[:10],
                    )
                )
        except Exception:
            cached_pool = []

        combined_pool = sorted(
            snapshot_pool + cached_pool,
            key=lambda c: version_sort_key(c.version_label),
            reverse=True,
        )
        # Deduplicate identical (version, url) pairs keeping first (snapshot origin priority on ties).
        dedup_pool: list[PackageCandidate] = []
        seen_keys: set[tuple[str, str]] = set()
        for c in combined_pool:
            k = (c.version_label, c.url)
            if k not in seen_keys:
                seen_keys.add(k)
                dedup_pool.append(c)
        # Snapshot items sort before local cache items of equal version; keep snapshot first on equal version.
        dedup_pool.sort(key=lambda c: (version_sort_key(c.version_label), 1 if c.origin == "snapshot" else 0), reverse=True)

        base_verified: PackageCandidate | None = None
        base_is_from_snapshot = False
        snap_verify_err = ""
        for cand in dedup_pool[:3]:
            try:
                base_verified = self._verify_candidate(cand, expected_model=model_clean, adapter_id=adapter_l)
                base_is_from_snapshot = cand.origin == "snapshot"
                break
            except Exception as exc:
                snap_verify_err = str(exc)
                continue

        if base_verified is not None:
            origin_type = "内置官方快照" if base_is_from_snapshot else "本地已验证快照"
            origin_detail = (
                f"内置官方快照库（生成/核验日期 {snap_generated_at}）"
                if base_is_from_snapshot
                else f"本机此前验证成功的官方包缓存（验证日期 {base_verified.snapshot_date or '近期'}）"
            )
            refresh_attempted = False
            refresh_status: str | None = None
            final_cand = base_verified
            notes = [f"实时社区索引未提供可用结果：{index_status}"] if allow_index else []

            if allow_official_refresh:
                refresh_attempted = True
                better, status_msg = self._refresh_snapshot_via_official(
                    base_candidate=base_verified,
                    adapter_id=adapter_l,
                    brand=brand_l,
                    model_code=model_clean,
                    region=region_l,
                    max_hops=max_official_hops,
                )
                refresh_status = status_msg
                if better is not None and version_sort_key(better.version_label) > version_sort_key(base_verified.version_label):
                    final_cand = better
                    origin_type = "内置快照 + 官方接口补查更新" if base_is_from_snapshot else "本地快照 + 官方接口补查更新"
                    origin_detail = f"{origin_detail}，并经官方接口自动补查升级"
                elif not base_is_from_snapshot:
                    origin_detail = f"{origin_detail}（版本号与内置快照并列参考）"
            else:
                notes.append("已按参数跳过官方接口自动补查（--no-official-refresh）")

            return _make_located(
                final_cand,
                origin_type=origin_type,
                origin_detail=origin_detail,
                index_attempted=index_attempted,
                index_status=index_status,
                refresh_attempted=refresh_attempted,
                refresh_status=refresh_status,
                notes=notes,
            )

        # 3. Last resort: official API probe even if no snapshot link resolved (still honest reporting).
        refresh_status = None
        if allow_official_refresh:
            # Only reach here when snapshot list is empty or all snapshot links failed verification.
            seed_ota_ver = f"{model_clean}_11.A.1_0001_202501010000" if is_oplus else ""
            try:
                pkgs = self._official_packages_for(
                    adapter_id=adapter_l,
                    brand=brand_l,
                    model_code=model_clean,
                    region=region_l,
                    current_version=seed_ota_ver,
                )
                for pkg in pkgs[:2]:
                    cand = self._candidate_from_package(pkg, adapter_l, region_l)
                    if not cand:
                        continue
                    try:
                        verified = self._verify_candidate(cand, expected_model=model_clean, adapter_id=adapter_l)
                        refresh_status = f"内置快照暂无记录，已通过官方 OTA 接口直接查到版本 {verified.version_label}"
                        return _make_located(
                            verified,
                            origin_type="官方 OTA 接口直查",
                            origin_detail="厂商官方公开 OTA 接口（实时补查）",
                            index_attempted=index_attempted,
                            index_status=index_status,
                            refresh_attempted=True,
                            refresh_status=refresh_status,
                            notes=[f"社区索引不可用/未收录：{index_status}；内置快照未收录该型号，已直接通过官方接口定位"],
                        )
                    except Exception as exc:
                        snap_verify_err = str(exc)
            except Exception as exc:
                refresh_status = f"官方接口补查同样失败（{type(exc).__name__}: {exc}）"

        raise LatestLookupError(
            f"未能为型号 {model_clean} 定位到可用官方全量包。原因："
            f"① 实时社区索引：{index_status or '无可用结果'}；"
            f"② 内置官方快照/本地缓存：{'无收录记录' if not dedup_pool else f'候选链接核验失败（{snap_verify_err}）'}；"
            f"③ {refresh_status or '官方接口未直接返回该型号包'}。"
            "可稍后重试、切换网络，或改用 ota download <官方链接> / ota extract <官方链接> 指定包链接。"
        )

    def _official_list_items_readonly(
        self,
        *,
        adapter_id: str,
        brand: str | None,
        model_code: str,
        region: str,
    ) -> list[VersionListItem]:
        """Query vendor official OTA API without touching last_query or history tables."""
        from ..adapters import build_default_registry
        from .adapter import AdapterContext

        is_oplus = adapter_id in ("oppo", "oneplus", "realme")
        q_brand = (brand or adapter_id) if is_oplus else "xiaomi"
        seed_ota_ver = f"{model_code.strip()}_11.A.1_0001_202501010000" if is_oplus else ""
        q = DeviceQuery(
            brand=q_brand,
            model=model_code.strip(),
            region=region or "cn",
            branch="stable",
            current_version=seed_ota_ver,
        )
        registry = getattr(self.rt, "registry", None) or build_default_registry()
        adapter = registry.for_brand(q_brand)
        pkgs = adapter.search(q, AdapterContext(http=self.rt.http, now=utcnow))
        items: list[VersionListItem] = []
        seen_labels: set[str] = set()
        for pkg in pkgs:
            cand = self._candidate_from_package(pkg, adapter_id, region)
            if not cand or cand.version_label in seen_labels:
                continue
            seen_labels.add(cand.version_label)
            items.append(
                VersionListItem(
                    version_label=cand.version_label,
                    url=cand.url,
                    size_bytes=cand.size_bytes,
                    region=cand.region,
                    source="官方 OTA 接口直查",
                )
            )
        items.sort(key=lambda x: version_sort_key(x.version_label), reverse=True)
        return items

    def list_versions(
        self,
        *,
        adapter_id: str,
        model_code: str,
        region: str = "cn",
        allow_index: bool = True,
        limit: int = 20,
        brand: str | None = None,
        allow_official_fallback: bool = True,
    ) -> tuple[list[VersionListItem], list[str]]:
        """Read-only listing of known versions + official links (never downloads ROM).

        ``limit <= 0`` lists every known version without truncation.
        """
        unlimited = limit <= 0
        max_fetch = None if unlimited else limit
        is_oplus = adapter_id in ("oneplus", "oppo", "realme")
        items: list[VersionListItem] = []
        notes: list[str] = []

        if allow_index:
            try:
                if is_oplus:
                    cands, status, listing = self._live_oplus_candidates(model_code, region, max_txt_fetch=max_fetch)
                    url_by_path = {c.meta_path: c for c in cands if c.meta_path}
                    # Paths already fetched during _live_oplus_candidates pre-fetch:
                    # never download the same txt twice if it yielded no link.
                    to_fetch_prefetched = listing if (max_fetch is None or max_fetch <= 0) else listing[:max_fetch]
                    prefetched_paths = {row["meta_path"] for row in to_fetch_prefetched}
                    notes.append(status)
                    # Fetch links lazily up to limit (or all when unlimited).
                    fetched = 0
                    seen_keys: set[tuple[int, ...]] = set()
                    for row in listing:
                        if not unlimited and fetched >= limit:
                            break
                        ver = row["version_label"]
                        reg = row.get("region") or region
                        url = row.get("url")
                        if not url:
                            cached_cand = url_by_path.get(row["meta_path"])
                            url = cached_cand.url if cached_cand else None
                        if not url:
                            if row["meta_path"] in prefetched_paths:
                                continue
                            try:
                                text, _ = self._fetch_github_file_text(
                                    self.oplus_index_repo, self.oplus_index_branch, row["meta_path"]
                                )
                                found = _extract_oplus_links(text)
                                if found:
                                    url = found[0]
                            except Exception:
                                continue
                        if not url:
                            continue
                        full_label = ver if ver.upper().startswith(model_code.strip().upper() + "_") else f"{model_code.strip()}_{ver}"
                        vkey = version_sort_key(full_label)
                        if vkey in seen_keys or any(x.version_label == full_label for x in items):
                            continue
                        seen_keys.add(vkey)
                        items.append(
                            VersionListItem(
                                version_label=full_label,
                                url=url,
                                region=reg,
                                source="实时社区索引 (oplusrom)",
                            )
                        )
                        fetched += 1
                else:
                    _cands, status, listing = self._live_xiaomi_candidates(model_code, region)
                    notes.append(status)
                    notes.append("说明：小米实时社区索引 latest.yml 仅收录各区域当前最新版本，历史旧版本不会出现在该索引中")
                    seen_ver: set[str] = set()
                    for row in listing:
                        if not unlimited and len(items) >= limit:
                            break
                        ver = row["version_label"]
                        if ver in seen_ver:
                            continue
                        seen_ver.add(ver)
                        items.append(
                            VersionListItem(
                                version_label=ver,
                                url=row["url"],
                                region=row.get("region") or region,
                                source="实时社区索引 (miui-updates-tracker)",
                            )
                        )
            except Exception as exc:
                notes.append(f"实时社区索引暂时不可用（{type(exc).__name__}: {exc}），以下仅展示快照收录版本")
        else:
            notes.append("已通过 --no-index 跳过实时社区索引")

        snap_data = self._load_snapshot_data()
        snap_generated_at = str(snap_data.get("generated_at") or "")[:10] or "未知日期"
        family_key = "oplus" if is_oplus else "xiaomi"
        snap_map = snap_data.get(family_key) or {}
        snap_items: list[VersionListItem] = []
        for key_name, val in snap_map.items():
            if str(key_name).strip().lower() != model_code.strip().lower() or not isinstance(val, list):
                continue
            for raw in val:
                try:
                    c = PackageCandidate.model_validate(raw)
                except Exception:
                    continue
                snap_items.append(
                    VersionListItem(
                        version_label=c.version_label,
                        url=c.url,
                        size_bytes=c.size_bytes,
                        region=c.region,
                        source=f"内置官方快照（{snap_generated_at}）",
                    )
                )
            break

        snap_items.sort(key=lambda x: version_sort_key(x.version_label), reverse=True)
        existing_keys = {version_sort_key(x.version_label) for x in items} if is_oplus else set()
        for s in snap_items:
            if any(x.version_label == s.version_label or x.url == s.url for x in items):
                continue
            if is_oplus:
                skey = version_sort_key(s.version_label)
                if skey in existing_keys:
                    # Same numeric version already listed from live index (e.g. one label
                    # carries (CN01) and the other does not); keep the live entry only.
                    continue
                existing_keys.add(skey)
            items.append(s)

        if not items and allow_official_fallback:
            # Align read-only listing with download/parts/extract: when neither community
            # indexes nor the bundled snapshot cover a model, fall back to vendor OTA API.
            try:
                official_items = self._official_list_items_readonly(
                    adapter_id=adapter_id,
                    brand=brand,
                    model_code=model_code,
                    region=region,
                )
                if official_items:
                    items.extend(official_items)
                    notes.append("社区索引与内置快照均未收录该型号，已自动通过官方 OTA 接口直查到当前可用版本（只读，不下载）")
                else:
                    notes.append("社区索引与内置快照均未收录该型号，官方 OTA 接口本次也未返回可用版本")
            except Exception as exc:
                notes.append(f"社区索引与内置快照均未收录该型号；官方 OTA 接口直查未成功（{type(exc).__name__}）")

        # Sort all listed versions newest-first by numeric version tuple before recommending.
        items.sort(key=lambda x: version_sort_key(x.version_label), reverse=True)
        if not unlimited:
            items = items[:limit]

        # Mark highest numeric version as recommended (prefer real-time entry on ties).
        best_idx = -1
        best_key: tuple[int, ...] = (-1,)
        for i, it in enumerate(items):
            k = version_sort_key(it.version_label)
            if k > best_key:
                best_key = k
                best_idx = i
        if best_idx >= 0:
            items[best_idx].recommended = True
        return items, notes
