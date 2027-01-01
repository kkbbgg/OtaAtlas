"""Common exception hierarchy shared by adapters, services and the CLI."""

from __future__ import annotations

from typing import Any


class OtaError(Exception):
    code = "ota_error"
    default_hint: str | None = None

    def __init__(self, message: str, *, hint: str | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint if hint is not None else self.default_hint
        self.details = details or {}

    def __str__(self) -> str:
        return self.message

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "hint": self.hint, "details": self.details}


class ConfigError(OtaError):
    code = "config_error"


class InvalidQueryError(OtaError):
    code = "invalid_query"


class UnsupportedCapabilityError(OtaError):
    code = "unsupported_capability"
    default_hint = "该品牌/通道暂不支持此能力；可使用 resolve/download 处理官方链接。"


class NotFoundError(OtaError):
    code = "not_found"


class UpstreamError(OtaError):
    code = "upstream_error"

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        url: str | None = None,
        snippet: str | None = None,
        raw_code: str | int | None = None,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        if status is not None:
            merged["status"] = status
        if url is not None:
            merged["url"] = url
        if snippet is not None:
            merged["snippet"] = snippet
        if raw_code is not None:
            merged["raw_code"] = raw_code
        super().__init__(message, hint=hint, details=merged)
        self.status = status
        self.raw_code = raw_code


class NetworkError(OtaError):
    code = "network_error"
    default_hint = "检查网络连接或系统代理后重试。"


class RateLimitedError(OtaError):
    code = "rate_limited"
    default_hint = "请求过于频繁，请稍后再试；工具已内置按域名限速。"


class ResolveError(OtaError):
    code = "resolve_error"
    default_hint = "确认链接来自官方 OTA 域名且未过期；必要时重新获取官方链接。"


class LinkExpiredError(OtaError):
    code = "link_expired"
    default_hint = "直链已过期；请重新执行解析，或让下载器自动重新解析。"


class DownloadError(OtaError):
    code = "download_error"


class InsufficientSpaceError(OtaError):
    code = "insufficient_space"


class ChecksumMismatchError(OtaError):
    code = "checksum_mismatch"


class RangeNotSupportedError(DownloadError):
    code = "range_not_supported"


class ConcurrentDownloadError(OtaError):
    code = "concurrent_download"
    default_hint = "另一个窗口/进程正在下载同一目标文件；请等待其完成、关闭该窗口，或改用其他输出目录。"
