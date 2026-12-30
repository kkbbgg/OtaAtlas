"""Built-in brand adapters and default registry wiring."""

from __future__ import annotations

from ..core.registry import AdapterRegistry
from .oplus.adapter import OnePlusAdapter, OppoAdapter, RealmeAdapter
from .xiaomi.adapter import RedmiAdapter, XiaomiAdapter


def build_default_registry(*, load_plugins: bool = True) -> AdapterRegistry:
    registry = AdapterRegistry()
    for adapter in (
        OppoAdapter(),
        OnePlusAdapter(),
        RealmeAdapter(),
        XiaomiAdapter(),
        RedmiAdapter(),
    ):
        registry.register(adapter)
    if load_plugins:
        registry.load_entry_points()
    return registry


__all__ = ["build_default_registry"]
