"""BrandAdapter plugin contract."""

from __future__ import annotations

from abc import ABC
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from pydantic import BaseModel, Field

from .errors import UnsupportedCapabilityError
from .models import Capability, DeviceInfo, DeviceQuery, OtaPackage, ResolvedLink, utcnow

ADAPTER_API_VERSION = 1


class ParsedLink(BaseModel):
    adapter_id: str
    kind: str
    url: str
    dynamic: bool = False
    brand: str | None = None
    params: dict[str, str] = Field(default_factory=dict)


@dataclass
class AdapterContext:
    """Everything an adapter may use to talk to the outside world.

    Adapters never create HTTP clients, never sleep and never write logs by
    themselves: rate limiting, retries and redaction live in ``http``.
    """

    http: object  # infra.http.HttpTransport (typed loosely to avoid import cycles)
    now: Callable[[], datetime] = field(default=utcnow)


class BrandAdapter(ABC):
    adapter_id: str = ""
    api_version: int = ADAPTER_API_VERSION
    brands: tuple[str, ...] = ()
    capabilities: frozenset[Capability] = frozenset()
    display_name: str = ""
    description: str = ""

    def supports(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def search(self, query: DeviceQuery, ctx: AdapterContext) -> list[OtaPackage]:
        raise UnsupportedCapabilityError(
            f"{self.display_name or self.adapter_id} 不支持在线查询（缺少公开且合规的查询接口）。",
            hint="请使用官方 downloadCheck / 直链，通过 `ota resolve <链接>` 或 `ota download <链接>` 处理。",
        )

    def parse_link(self, text: str) -> ParsedLink | None:
        return None

    def resolve(self, parsed: ParsedLink, ctx: AdapterContext) -> ResolvedLink:
        raise UnsupportedCapabilityError(
            f"{self.display_name or self.adapter_id} 不支持链接解析。",
        )

    def catalog(self) -> list[DeviceInfo]:
        return []
