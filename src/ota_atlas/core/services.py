"""Application services that orchestrate adapters, cache and history."""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlsplit

from loguru import logger

from ..adapters import build_default_registry
from ..infra.cache import Store
from ..infra.config import AppSettings
from ..infra.http import HttpTransport
from ..infra.range_source import HttpRangeSource
from ..infra.remote_zip import RemoteZipReader, parse_key_value_lines
from .adapter import AdapterContext, ParsedLink
from .catalog import CatalogService
from .errors import InvalidQueryError, NotFoundError
from .link_input import normalize_link_input
from .models import (
    Brand,
    DeviceQuery,
    OtaPackage,
    QueryResult,
    ResolveResult,
    ResolvedLink,
    utcnow,
)
from .naming import NamingPlan, plan_friendly, plan_original, version_label_from_package
from .registry import AdapterRegistry

LAST_QUERY_KEY = "last_query"


def _query_warnings(packages: list[OtaPackage], query: DeviceQuery) -> list[str]:
    if (
        packages
        and query.current_version
        and all(pkg.ota_version and pkg.ota_version.strip().upper() == query.current_version.strip().upper() for pkg in packages)
    ):
        return [
            f"官方接口本次返回的版本与输入的当前版本一致（{query.current_version}），"
            "通常表示当前已处于该分支可推送的最新状态，或官方仅下发同版本完整包（非跨版本升级，可用于本地完整包刷入）。"
        ]
    return []


class QueryService:
    def __init__(self, registry: AdapterRegistry, store: Store, settings: AppSettings, http: HttpTransport) -> None:
        self.registry = registry
        self.store = store
        self.settings = settings
        self.http = http

    @staticmethod
    def _cache_key(adapter_id: str, query: DeviceQuery) -> str:
        return "|".join(
            [
                "query",
                adapter_id,
                query.brand,
                query.model.lower(),
                query.region.lower(),
                query.branch.lower(),
                query.current_version.upper(),
                (query.android_version or "").lower(),
                (query.carrier or "").lower(),
            ]
        )

    def search(self, query: DeviceQuery, *, use_cache: bool = True, refresh: bool = False) -> QueryResult:
        adapter = self.registry.for_brand(query.brand)
        key = self._cache_key(adapter.adapter_id, query)

        if use_cache and not refresh:
            cached = self.store.get_cache(key)
            if cached is not None:
                packages = [OtaPackage.model_validate(item) for item in cached.get("packages", [])]
                fetched_at = datetime.fromisoformat(cached["fetched_at"])
                self.store.set_kv(
                    LAST_QUERY_KEY,
                    {
                        "packages": cached.get("packages", []),
                        "adapter_id": adapter.adapter_id,
                        "at": fetched_at.isoformat(),
                    },
                )
                return QueryResult(
                    packages=packages,
                    cached=True,
                    fetched_at=fetched_at,
                    adapter_id=adapter.adapter_id,
                    warnings=_query_warnings(packages, query),
                )

        ctx = AdapterContext(http=self.http, now=utcnow)
        packages = adapter.search(query, ctx)
        fetched_at = utcnow()
        serialized = [pkg.model_dump(mode="json") for pkg in packages]
        if packages:
            self.store.set_cache(
                key,
                adapter.adapter_id,
                {"packages": serialized, "fetched_at": fetched_at.isoformat()},
                self.settings.cache.query_ttl_seconds,
            )
        self.store.set_kv(
            LAST_QUERY_KEY,
            {"packages": serialized, "adapter_id": adapter.adapter_id, "at": fetched_at.isoformat()},
        )
        self.store.add_history(
            kind="query",
            brand=query.brand,
            model=query.model,
            region=query.region,
            branch=query.branch,
            version=packages[0].ota_version if packages else query.current_version,
            summary=f"{len(packages)} 个全量包",
            payload={"query": query.model_dump(mode="json"), "package_ids": [pkg.id for pkg in packages]},
        )
        return QueryResult(
            packages=packages,
            cached=False,
            fetched_at=fetched_at,
            adapter_id=adapter.adapter_id,
            warnings=_query_warnings(packages, query),
        )

    # --------------------------------------------------------- last query data
    def last_packages(self) -> list[OtaPackage]:
        data = self.store.get_kv(LAST_QUERY_KEY)
        if not data:
            return []
        return [OtaPackage.model_validate(item) for item in data.get("packages", [])]

    def last_package(self, package_id: str) -> OtaPackage:
        for pkg in self.last_packages():
            if pkg.id == package_id:
                return pkg
        raise NotFoundError(
            f"未找到 package-id={package_id} 的查询结果",
            hint="请先执行 `ota query ...`，再从输出表格中复制 package id（或使用 --json 查看）。",
        )


class ResolveService:
    def __init__(self, registry: AdapterRegistry, http: HttpTransport) -> None:
        self.registry = registry
        self.http = http

    def resolve_text(self, text: str) -> ResolveResult:
        cleaned_text, _ = normalize_link_input(text)
        found = self.registry.find_link(cleaned_text)
        if found is None:
            raise InvalidQueryError(
                "无法识别的链接：仅支持官方 OTA 域名",
                hint="欧加：*.allawntech.com / *.allawnos.com / *.allawnfs.com；小米：*.miui.com / miui OSS 域名。",
            )
        adapter, parsed = found
        resolved = adapter.resolve(parsed, AdapterContext(http=self.http, now=utcnow))
        return ResolveResult(
            resolved=resolved,
            adapter_id=adapter.adapter_id,
            brand=parsed.brand,
            kind=parsed.kind,
        )

    def resolve_package(self, package: OtaPackage) -> ResolveResult:
        adapter = self.registry.for_brand(package.brand)
        parsed: ParsedLink | None = adapter.parse_link(package.download_url)
        now = utcnow()
        if parsed is None:
            resolved = ResolvedLink(
                url=package.download_url,
                source_link=package.download_url,
                resolved_at=now,
                expires_at=package.expires_at,
                ttl_seconds=None,
                filename=package.filename,
                status_code=200,
            )
            return ResolveResult(resolved=resolved, adapter_id=adapter.adapter_id, brand=package.brand, kind="direct")
        resolved = adapter.resolve(parsed, AdapterContext(http=self.http, now=utcnow))
        return ResolveResult(
            resolved=resolved,
            adapter_id=adapter.adapter_id,
            brand=package.brand,
            kind=parsed.kind,
        )


def default_registry() -> AdapterRegistry:
    return build_default_registry()


_XIAOMI_URL_RE = re.compile(r"/([A-Za-z0-9._]+)/([^/]+\.(?:zip|tgz|ozip))$", re.IGNORECASE)
_XIAOMI_REGION_SUFFIXES = (
    ("CNXM", "CN"),
    ("MIXM", "GLOBAL"),
    ("EUXM", "EEA"),
    ("INXM", "IN"),
    ("IDXM", "ID"),
    ("RUXM", "RU"),
    ("TRXM", "TR"),
    ("TWXM", "TW"),
    ("JPXM", "JP"),
    ("KRXM", "KR"),
    ("ZAXM", "ZA"),
)


def _is_ascii(text: str | None) -> bool:
    return bool(text) and all(ord(ch) < 128 for ch in text)


def _region_from_host(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    parts = host.split(".")
    if not parts:
        return None
    tokens = parts[0].split("-")
    for token, region in (("cn", "CN"), ("eu", "EU"), ("in", "IN"), ("sg", "SG"), ("ru", "RU"), ("tr", "TR"), ("th", "TH"), ("id", "ID")):
        if token in tokens:
            return region
    return None


class NamingService:
    """Resolve friendly download names from package metadata, catalog or zip metadata."""

    def __init__(
        self,
        settings: AppSettings,
        catalog: CatalogService,
        http: HttpTransport,
    ) -> None:
        self.settings = settings
        self.catalog = catalog
        self.http = http

    @property
    def _template(self) -> str:
        return self.settings.download.naming_template

    @property
    def _friendly_enabled(self) -> bool:
        return self.settings.download.naming.lower() == "friendly"

    def plan_original(self, original_filename: str | None) -> NamingPlan:
        return plan_original(original_filename or "download.bin")

    def plan_for_package(self, package: OtaPackage) -> NamingPlan:
        original = package.filename or "download.bin"
        if not self._friendly_enabled:
            return plan_original(original)
        device = self.catalog.display_name(package.brand, package.model_code)
        if not device and _is_ascii(package.device_name):
            device = package.device_name
        version = version_label_from_package(package)
        region = package.region.upper() if package.region else None
        return plan_friendly(
            original_filename=original,
            device=device,
            codename=package.model_code,
            version=version,
            region=region,
            template=self._template,
        )

    def plan_for_link(self, resolved: ResolvedLink, *, source_link: str, re_resolve) -> NamingPlan:
        original = resolved.filename or "download.bin"
        if not self._friendly_enabled:
            return plan_original(original)

        inputs = self._inputs_from_xiaomi_url(resolved.url)
        if inputs is None:
            try:
                inputs = self._inputs_from_oplus_metadata(resolved, source_link=source_link, re_resolve=re_resolve)
            except Exception as exc:  # naming must never break a download
                logger.warning("metadata read for naming failed: {}: {}", type(exc).__name__, exc)
                return plan_original(original, reason="metadata_unavailable", fallback=True)
        if inputs is None:
            return plan_original(original, reason="metadata_unavailable", fallback=True)

        device, codename, version, region = inputs
        if not device and codename:
            device = self.catalog.display_name(None, codename)
        return plan_friendly(
            original_filename=original,
            device=device,
            codename=codename,
            version=version,
            region=region,
            template=self._template,
        )

    # ------------------------------------------------------------------ helpers
    def _inputs_from_xiaomi_url(self, url: str) -> tuple[str | None, str, str, str] | None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if not (host.endswith(".miui.com") or host == "miui.com" or (host.endswith(".aliyuncs.com") and "miui" in host)):
            return None
        match = _XIAOMI_URL_RE.search(parts.path)
        if not match:
            return None
        version, filename = match.group(1), match.group(2)
        if not (version.upper().startswith(("OS", "V"))):
            return None
        codename = re.split(r"[-_]", filename, maxsplit=1)[0].lower()
        if not codename:
            return None
        upper = version.upper()
        region = next((r for suffix, r in _XIAOMI_REGION_SUFFIXES if upper.endswith(suffix)), None)
        if region is None:
            return None
        device = self.catalog.display_name(None, codename)
        return device, codename, version, region

    def _inputs_from_oplus_metadata(self, resolved: ResolvedLink, *, source_link: str, re_resolve) -> tuple[str | None, str, str, str] | None:
        region = _region_from_host(resolved.url) or _region_from_host(source_link)
        source = HttpRangeSource(
            self.http.client,
            resolved.url,
            headers=resolved.required_headers,
            re_resolve=re_resolve,
        )
        try:
            with RemoteZipReader(source) as reader:
                metadata = parse_key_value_lines(reader.read_text("META-INF/com/android/metadata"))
        finally:
            source.close()
        version_name = metadata.get("version_name") or metadata.get("version_name_show") or ""
        codename = (metadata.get("product_name") or metadata.get("pre-device") or "").strip()
        if not version_name or not codename:
            return None
        if "_" in version_name:
            prefix, rest = version_name.split("_", 1)
            if prefix.upper() == codename.upper():
                version_name = rest
        return None, codename, version_name, region or ""
