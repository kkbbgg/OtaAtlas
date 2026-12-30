"""Xiaomi / Redmi brand adapters backed by the public miotaV3 stable channel."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from ...core.adapter import AdapterContext, BrandAdapter, ParsedLink
from ...core.errors import InvalidQueryError, NotFoundError, UnsupportedCapabilityError, UpstreamError
from ...core.models import (
    Capability,
    DeviceInfo,
    DeviceQuery,
    OtaPackage,
    PackageFormat,
    ResolvedLink,
    SourceKind,
    make_package_id,
    normalize_android_version,
    utcnow,
)
from ...infra.config import default_root
from ...infra.range_source import HttpRangeSource
from ...infra.redact import redact_text
from ...infra.remote_zip import RemoteZipReader, parse_key_value_lines
from . import protocol

_CODENAME_SUFFIX_RE = re.compile(r"_(?:eea|in|id|ru|tr|tw|jp|kr|mx|cl|gt|za|lm)_global$|_global$")


def _catalog_path():
    return default_root() / "data" / "xiaomi_devices.json"


def _load_catalog() -> list[DeviceInfo]:
    path = _catalog_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    devices: list[DeviceInfo] = []
    for item in data.get("devices", []):
        codename = str(item.get("deviceCodeName", "")).strip()
        if not codename:
            continue
        devices.append(DeviceInfo(codename=codename, names=[str(item.get("deviceName", "")).strip()], regions=[]))
    return devices


def _os_version(rom: dict) -> str | None:
    osbig = str(rom.get("osbigversion") or "").strip()
    big = str(rom.get("bigversion") or "").strip()
    version = str(rom.get("version") or "").strip()
    if osbig and osbig not in {"0", "0.0", ".0"}:
        return f"HyperOS {osbig}"
    if big and "816" in big:
        return "HyperOS 1.0"
    if big and big != "0":
        return f"MIUI {big}"
    if version.upper().startswith("OS"):
        return "HyperOS"
    return None


class _XiaomiBaseAdapter(BrandAdapter):
    api_version = 1
    capabilities = frozenset({Capability.SEARCH, Capability.RESOLVE})
    display_name = "小米 / Redmi"
    description = "miotaV3 公开稳定版通道（s=1，免登录）；仅支持公开稳定版全量包查询与官方直链解析。"

    brand: str = "xiaomi"

    def __init__(self) -> None:
        self._catalog: list[DeviceInfo] | None = None
        self._catalog_index: dict[str, str] | None = None

    # ------------------------------------------------------------------ catalog
    def catalog(self) -> list[DeviceInfo]:
        if self._catalog is None:
            self._catalog = _load_catalog()
            index: dict[str, str] = {}
            for device in self._catalog:
                if device.names:
                    index[device.codename.lower()] = device.names[0]
            self._catalog_index = index
        return self._catalog

    def _device_name(self, codename: str) -> str | None:
        self.catalog()
        if not self._catalog_index:
            return None
        key = codename.lower()
        if key in self._catalog_index:
            return self._catalog_index[key]
        stripped = _CODENAME_SUFFIX_RE.sub("", key)
        return self._catalog_index.get(stripped)

    # ------------------------------------------------------------------- search
    def search(self, query: DeviceQuery, ctx: AdapterContext) -> list[OtaPackage]:
        if query.branch != "stable":
            raise UnsupportedCapabilityError(
                "小米适配器仅支持公开稳定版（stable）；开发版/内测版需要小米账号登录，本工具不实现登录通道。",
                hint="请使用稳定版版本串查询，例如 OS2.0.5.0.VNCCNXM。",
            )
        if not query.current_version:
            raise InvalidQueryError(
                "小米查询需要提供当前系统版本串（--version）",
                hint="例如 --version OS2.0.5.0.VNCCNXM；可在 设置 → 我的设备 → 系统版本 查看。",
            )
        profile = protocol.region_profile(query.region)
        android = query.android_version or protocol.infer_android_version(query.current_version)
        if not android:
            raise InvalidQueryError(
                "无法从版本串推断 Android 版本，请用 --android 指定（例如 15.0）",
                details={"version": query.current_version},
            )

        payload = protocol.build_payload(
            codename=query.model,
            profile=profile,
            rom_version=query.current_version,
            android_version=android,
        )
        url = profile.host + protocol.MIOTA_PATH
        response = ctx.http.request(  # type: ignore[attr-defined]
            "POST",
            url,
            data={"q": protocol.encrypt_payload(payload), "t": "", "s": "1"},
            bucket="api",
        )
        try:
            data = json.loads(protocol.decrypt_response(response.text))
        except Exception as exc:
            raise UpstreamError(
                "小米 OTA 响应解密或解析失败",
                status=response.status_code,
                snippet=redact_text(response.text[:160]),
                hint="接口可能已变更；请检查工具版本或稍后重试。",
            ) from exc

        auth_result = data.get("AuthResult")
        if auth_result not in (0, None, "0"):
            raise UpstreamError(
                f"小米 OTA 接口返回 AuthResult={auth_result}",
                raw_code=auth_result,
                hint="公开通道应返回 AuthResult=0；若接口策略变化，请改用官方直链下载。",
            )

        latest = data.get("LatestRom")
        if not isinstance(latest, dict) or not latest.get("version"):
            raise NotFoundError(
                "未查询到可用全量包",
                hint=(
                    "请确认机型代号、地区与当前版本串匹配（国际版版本后缀通常以 MIXM 等结尾）；"
                    "若已是最新版本或版本串不合法，接口可能不返回数据。"
                ),
                details={"region": profile.key, "auth_result": auth_result},
            )

        package = self._normalize(query, latest, profile)
        self._enrich_metadata(package, ctx)
        return [package]

    def _enrich_metadata(self, package: OtaPackage, ctx: AdapterContext) -> None:
        """Fill security_patch / publish_time from package metadata and CDN Last-Modified (best effort)."""
        settings = getattr(ctx.http, "settings", None)
        query_settings = getattr(settings, "query", None)
        if query_settings is not None and not query_settings.enrich_package_metadata:
            return
        client = getattr(ctx.http, "client", None)
        if client is None:
            return  # lightweight test transports without an httpx client

        source: HttpRangeSource | None = None
        try:
            source = HttpRangeSource(client, package.download_url, max_retries=2)
            last_modified = source.last_modified
            with RemoteZipReader(source, close_source=False) as reader:
                meta: dict[str, str] = {}
                if reader.entry("META-INF/com/android/metadata"):
                    meta = parse_key_value_lines(reader.read_text("META-INF/com/android/metadata"))
                patch = meta.get("post-security-patch-level") or meta.get("security_patch")
                if not patch and reader.entry("payload_properties.txt"):
                    patch = parse_key_value_lines(reader.read_text("payload_properties.txt")).get("security_patch")
                if patch:
                    package.security_patch = patch
                    package.extra["security_patch_source"] = "package_metadata"

                publish_time: str | None = None
                if last_modified:
                    try:
                        publish_time = parsedate_to_datetime(last_modified).astimezone(timezone.utc).isoformat(timespec="seconds")
                    except (TypeError, ValueError):
                        publish_time = None
                    if publish_time:
                        package.extra["publish_time_source"] = "cdn_last_modified"
                if not publish_time and meta.get("post-timestamp", "").isdigit():
                    publish_time = datetime.fromtimestamp(int(meta["post-timestamp"]), tz=timezone.utc).isoformat(timespec="seconds")
                    package.extra["publish_time_source"] = "package_build_timestamp"
                if publish_time:
                    package.publish_time = publish_time
                if meta.get("post-timestamp", "").isdigit():
                    package.extra["package_build_time"] = datetime.fromtimestamp(int(meta["post-timestamp"]), tz=timezone.utc).isoformat(timespec="seconds")
                if last_modified:
                    package.extra["cdn_last_modified"] = last_modified
        except Exception as exc:  # enrichment must never make a valid query fail
            package.extra["metadata_enrichment_error"] = type(exc).__name__
        finally:
            if source is not None:
                source.close()

    def _normalize(self, query: DeviceQuery, latest: dict, profile: protocol.XiaomiRegion) -> OtaPackage:
        version = str(latest.get("version", "")).strip()
        raw_filename = str(latest.get("filename", "")).strip()
        display_filename = protocol.filename_without_query(raw_filename)
        urls = protocol.build_download_urls(version, raw_filename) if raw_filename else []
        if not urls:
            raise UpstreamError("小米响应缺少下载文件名（filename）", hint="接口可能已变更。")
        expires = protocol.parse_expiry(urls[0])
        changelog = protocol.flatten_changelog(latest.get("changelog"))
        notes = changelog.splitlines()[0][:100] if changelog else None
        md5 = str(latest.get("md5") or "").strip().lower() or None
        codebase = normalize_android_version(str(latest.get("codebase") or "").strip() or None)
        extra = {
            "branch": latest.get("branch"),
            "codebase": latest.get("codebase"),
            "osbigversion": latest.get("osbigversion"),
            "bigversion": latest.get("bigversion"),
            "is_beta": latest.get("isBeta"),
            "is_gov": latest.get("isGov"),
            "changelog": changelog,
            "raw_filesize": latest.get("filesize"),
            "size_is_approximate": not str(latest.get("filesize") or "").strip().isdigit(),
            "query_region": profile.key,
            "api_region": profile.api_region,
        }
        return OtaPackage(
            id=make_package_id(self.brand, query.model, profile.key, version, display_filename),
            brand=self.brand,
            sub_brand=self.brand,
            model_code=query.model.lower(),
            device_name=self._device_name(query.model),
            region=profile.key,
            branch="stable",
            os_version=_os_version(latest),
            ota_version=version,
            android_version=codebase,
            security_patch=None,
            publish_time=None,
            size_bytes=protocol.parse_filesize(latest.get("filesize")),
            md5=md5,
            sha256=None,
            package_type="full",
            format=PackageFormat.ZIP,
            filename=display_filename,
            download_url=urls[0],
            mirror_urls=urls[1:],
            source=SourceKind.QUERY_API,
            fetched_at=utcnow(),
            expires_at=expires,
            notes=notes,
            extra=extra,
        )

    # -------------------------------------------------------------------- links
    def parse_link(self, text: str) -> ParsedLink | None:
        parsed = protocol.parse_link(text)
        if parsed is None:
            return None
        parsed.adapter_id = self.adapter_id
        parsed.brand = self.brand
        return parsed

    def resolve(self, parsed: ParsedLink, ctx: AdapterContext) -> ResolvedLink:
        if parsed.kind != "xiaomi_direct":
            raise UnsupportedCapabilityError("小米适配器仅支持解析官方直链（*.miui.com / miui OSS 域名）。")
        now = ctx.now()
        expires = protocol.parse_expiry(parsed.url)
        ttl = int((expires - now).total_seconds()) if expires else None
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return ResolvedLink(
            url=parsed.url,
            source_link=parsed.url,
            resolved_at=now,
            expires_at=expires,
            ttl_seconds=ttl,
            required_headers={},
            filename=parsed.params.get("filename"),
            status_code=200,
        )


class XiaomiAdapter(_XiaomiBaseAdapter):
    adapter_id = "xiaomi"
    brands = ("xiaomi",)
    display_name = "小米（Xiaomi）"
    brand = "xiaomi"


class RedmiAdapter(_XiaomiBaseAdapter):
    adapter_id = "redmi"
    brands = ("redmi",)
    display_name = "Redmi"
    brand = "redmi"
