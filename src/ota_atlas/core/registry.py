"""Adapter registry: brand lookup, link matching and optional entry-point plugins."""

from __future__ import annotations

from importlib.metadata import entry_points

from loguru import logger

from .adapter import ADAPTER_API_VERSION, BrandAdapter, ParsedLink
from .errors import ConfigError, InvalidQueryError
from .models import Brand

ENTRY_POINT_GROUP = "ota_atlas.adapters"


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, BrandAdapter] = {}
        self._by_brand: dict[str, BrandAdapter] = {}

    def register(self, adapter: BrandAdapter) -> None:
        if not adapter.adapter_id:
            raise ConfigError("Adapter 缺少 adapter_id")
        if adapter.api_version != ADAPTER_API_VERSION:
            raise ConfigError(
                f"Adapter {adapter.adapter_id} 的 api_version={adapter.api_version} 与核心 {ADAPTER_API_VERSION} 不兼容"
            )
        if adapter.adapter_id in self._adapters:
            raise ConfigError(f"Adapter 重复注册：{adapter.adapter_id}")
        self._adapters[adapter.adapter_id] = adapter
        for brand in adapter.brands:
            key = brand.value if isinstance(brand, Brand) else str(brand).strip().lower()
            if key in self._by_brand:
                raise ConfigError(f"品牌 {key} 被多个 adapter 注册")
            self._by_brand[key] = adapter

    def load_entry_points(self, group: str = ENTRY_POINT_GROUP) -> None:
        """Load third-party adapters registered via ``[project.entry-points]``."""
        for ep in entry_points(group=group):
            try:
                factory = ep.load()
                adapter = factory() if callable(factory) else factory
                self.register(adapter)
                logger.info("loaded adapter plugin {} from {}", adapter.adapter_id, ep.name)
            except Exception as exc:  # pragma: no cover - defensive plugin isolation
                logger.warning("failed to load adapter plugin {}: {}", ep.name, exc)

    def for_brand(self, brand: Brand | str) -> BrandAdapter:
        key = brand.value if isinstance(brand, Brand) else str(brand).strip().lower()
        adapter = self._by_brand.get(key)
        if adapter is None:
            registered = ", ".join(sorted(self._by_brand))
            raise InvalidQueryError(f"品牌 {key!r} 尚未注册 adapter", hint=f"已注册品牌：{registered}")
        return adapter

    def all(self) -> list[BrandAdapter]:
        return list(self._adapters.values())

    def find_link(self, text: str) -> tuple[BrandAdapter, ParsedLink] | None:
        for adapter in self._adapters.values():
            parsed = adapter.parse_link(text)
            if parsed is not None:
                return adapter, parsed
        return None
