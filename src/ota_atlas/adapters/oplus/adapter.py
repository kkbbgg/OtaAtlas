"""OPPO / OnePlus / realme adapters backed by the OPlus public OTA protocol."""

from __future__ import annotations

from datetime import datetime, timezone

from ...core.adapter import AdapterContext, BrandAdapter, ParsedLink
from ...core.errors import InvalidQueryError, NotFoundError, UnsupportedCapabilityError
from ...core.models import (
    Capability,
    DeviceQuery,
    OtaPackage,
    PackageFormat,
    ResolvedLink,
    SourceKind,
    make_package_id,
    normalize_android_version,
    utcnow,
)
from . import protocol


def _format_of(filename: str | None) -> PackageFormat:
    if not filename:
        return PackageFormat.UNKNOWN
    lower = filename.lower()
    if lower.endswith(".ozip"):
        return PackageFormat.OZIP
    if lower.endswith(".zip"):
        return PackageFormat.ZIP
    if lower.endswith(".tgz"):
        return PackageFormat.TGZ
    return PackageFormat.UNKNOWN


def _iso_from_ms(value: object) -> str | None:
    try:
        millis = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if millis <= 0:
        return None
    return datetime.fromtimestamp(millis / 1000, tz=timezone.utc).isoformat(timespec="seconds")


def _payload_header_map(component_packets: dict) -> dict[str, str]:
    vab = component_packets.get("vabInfo") or {}
    data = vab.get("data") if isinstance(vab, dict) else None
    if not isinstance(data, dict):
        return {}
    headers = data.get("header")
    result: dict[str, str] = {}
    if isinstance(headers, list):
        for line in headers:
            if isinstance(line, str) and "=" in line:
                key, value = line.split("=", 1)
                result[key.strip()] = value.strip()
    return result


class _OplusBaseAdapter(BrandAdapter):
    api_version = 1
    capabilities = frozenset({Capability.SEARCH, Capability.RESOLVE})
    display_name = "欧加（OPPO / 一加 / realme）"
    description = (
        "欧加公开 OTA：update/v6 查询（CN 实测可用；IN/GL 非 CN 实测可用，EU/SG 为内置配置）+ downloadCheck 302 直链解析。"
    )

    brand: str = "oppo"

    def search(self, query: DeviceQuery, ctx: AdapterContext) -> list[OtaPackage]:
        if query.branch != "stable":
            raise UnsupportedCapabilityError(
                "欧加适配器仅支持公开稳定版（stable）；内测/招募/灰度通道未实现。",
                hint="请使用稳定版 OTA 版本串查询，或改用官方 downloadCheck 链接解析。",
            )
        if not query.current_version:
            raise InvalidQueryError(
                "欧加查询需要提供当前 OTA 版本串（--version）",
                hint="例如 RMX3706_11.A.36_0360_202305152136；可在设备上读取 ro.build.version.ota（设置 → 关于手机 → 版本信息）。",
            )
        profile = protocol.resolve_region_profile(query.region)
        data, query_meta = protocol.query_ota_with_meta(
            ctx.http,
            model=query.model,
            ota_version=query.current_version,
            region=profile.key,
            nv_carrier=query.carrier,
        )
        packages = self._normalize(query, data, query_meta)
        if not packages:
            raise NotFoundError(
                "欧加接口未返回可下载的组件",
                hint="该版本可能没有全量包或接口结构已变化；可改用官方 downloadCheck 链接解析。",
            )
        return packages

    def _normalize(self, query: DeviceQuery, data: dict, query_meta: dict | None = None) -> list[OtaPackage]:
        query_meta = query_meta or {}
        profile_key = query_meta.get("query_profile") or query.region
        display_region = protocol.DISPLAY_REGION.get(profile_key, profile_key)
        components = data.get("components")
        if not isinstance(components, list):
            return []
        published = _iso_from_ms(data.get("publishedTime"))
        description = data.get("description") if isinstance(data.get("description"), dict) else {}
        first_title = str(description.get("firstTitle") or "").strip()
        packages: list[OtaPackage] = []
        seen: set[str] = set()

        for component in components:
            if not isinstance(component, dict):
                continue
            packets = component.get("componentPackets")
            if not isinstance(packets, dict):
                continue
            url = str(packets.get("url") or packets.get("manualUrl") or "").strip()
            if not url:
                continue
            manual_url = str(packets.get("manualUrl") or "").strip()
            filename = protocol.filename_from_url(url)
            if not filename or filename in seen:
                continue
            seen.add(filename)

            version = str(data.get("realOtaVersion") or data.get("otaVersion") or data.get("versionName") or "").strip()
            version_name = str(data.get("versionName") or data.get("realVersionName") or version).strip()
            header = _payload_header_map(packets)
            try:
                size_bytes = int(packets.get("size")) if packets.get("size") not in (None, "") else None
            except (TypeError, ValueError):
                size_bytes = None
            expires = protocol.parse_expiry(url)
            mirrors = [manual_url] if manual_url and manual_url != url else []
            extra = {
                "version_name": version_name,
                "component_id": component.get("componentId"),
                "component_version": component.get("componentVersion"),
                "vab_package_hash": packets.get("md5"),
                "payload_file_hash": header.get("FILE_HASH"),
                "payload_size": header.get("FILE_SIZE"),
                "payload_security_patch": header.get("security_patch"),
                "payload_target_version": header.get("ota_target_version"),
                "payload_properties": header,
                "ota_version": data.get("otaVersion"),
                "real_os_version": data.get("realOsVersion"),
                "ota_id": data.get("id"),
                "published_time_ms": data.get("publishedTime"),
                "description_title": first_title[:300] if first_title else None,
                "query_profile": query_meta.get("query_profile"),
                "query_model": query_meta.get("query_model"),
                "nv_carrier": query_meta.get("nv_carrier"),
            }
            packages.append(
                OtaPackage(
                    id=make_package_id(self.brand, query.model, display_region, version, filename),
                    brand=self.brand,
                    sub_brand=self.brand,
                    model_code=query.model,
                    device_name=None,
                    region=display_region,
                    branch="stable",
                    os_version=str(data.get("realOsVersion") or data.get("osVersion") or "").strip() or None,
                    ota_version=version,
                    android_version=normalize_android_version(
                        str(data.get("androidVersion") or data.get("realAndroidVersion") or "") or None
                    ),
                    security_patch=str(data.get("securityPatch") or "").strip() or None,
                    publish_time=published,
                    size_bytes=size_bytes,
                    md5=None,  # official API exposes only the payload hash (vab_package_hash), not a whole-zip MD5
                    sha256=None,
                    package_type="full",
                    format=_format_of(filename),
                    filename=filename,
                    download_url=url,
                    mirror_urls=mirrors,
                    source=SourceKind.QUERY_API,
                    fetched_at=utcnow(),
                    expires_at=expires,
                    notes=first_title[:100] if first_title else None,
                    extra=extra,
                )
            )
        return packages

    def parse_link(self, text: str) -> ParsedLink | None:
        parsed = protocol.parse_link(text)
        if parsed is None:
            return None
        parsed.adapter_id = self.adapter_id
        # Links are shared across OPPO / OnePlus / realme, so the brand stays unknown.
        parsed.brand = None
        return parsed

    def resolve(self, parsed: ParsedLink, ctx: AdapterContext) -> ResolvedLink:
        return protocol.resolve_link(ctx.http, parsed, ctx.now())


class OppoAdapter(_OplusBaseAdapter):
    adapter_id = "oppo"
    brands = ("oppo",)
    display_name = "OPPO"
    brand = "oppo"


class OnePlusAdapter(_OplusBaseAdapter):
    adapter_id = "oneplus"
    brands = ("oneplus",)
    display_name = "一加（OnePlus）"
    brand = "oneplus"


class RealmeAdapter(_OplusBaseAdapter):
    adapter_id = "realme"
    brands = ("realme",)
    display_name = "realme"
    brand = "realme"
