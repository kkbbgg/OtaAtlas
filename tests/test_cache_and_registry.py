from __future__ import annotations

from datetime import timedelta

import pytest

from ota_atlas.adapters import build_default_registry
from ota_atlas.core.adapter import AdapterContext, BrandAdapter, ParsedLink
from ota_atlas.core.errors import ConfigError, InvalidQueryError, UnsupportedCapabilityError
from ota_atlas.core.models import Capability, DeviceQuery, ResolvedLink, utcnow
from ota_atlas.infra.cache import Store


def test_cache_roundtrip_expiry_and_clear(tmp_path):
    store = Store(tmp_path / "ota.db")
    store.set_cache("k", "xiaomi", {"packages": [{"id": "x"}]}, ttl_seconds=60)
    assert store.get_cache("k") == {"packages": [{"id": "x"}]}
    assert store.get_cache("k", now=utcnow() + timedelta(seconds=61)) is None
    stats = store.cache_stats()
    assert stats == {"total": 1, "valid": 1, "expired": 0}
    assert store.clear_cache() == 1
    assert store.get_cache("k") is None


def test_history_and_kv(tmp_path):
    store = Store(tmp_path / "ota.db")
    first = store.add_history(kind="query", summary="1 个全量包", brand="xiaomi", model="houji", region="cn", version="OS2.0.215.0.VNCCNXM", payload={"a": 1})
    store.add_history(kind="download", summary="fw.zip", brand="xiaomi", model="houji")
    assert first == 1
    rows = store.list_history(limit=10)
    assert [r["kind"] for r in rows] == ["download", "query"]
    assert len(store.list_history(limit=10, kind="query")) == 1
    assert store.clear_history() == 2
    store.set_kv("last_query", {"packages": []})
    assert store.get_kv("last_query") == {"packages": []}


def test_default_registry_covers_first_batch():
    registry = build_default_registry(load_plugins=False)
    assert {a.adapter_id for a in registry.all()} == {"oppo", "oneplus", "realme", "xiaomi", "redmi"}
    for brand in ("oppo", "oneplus", "realme", "xiaomi", "redmi"):
        adapter = registry.for_brand(brand)
        assert Capability.SEARCH in adapter.capabilities
        assert Capability.RESOLVE in adapter.capabilities
    assert registry.for_brand("Xiaomi").adapter_id == "xiaomi"
    with pytest.raises(InvalidQueryError):
        registry.for_brand("nonexistent")


def test_new_brand_plugin_needs_no_core_change():
    class VivoDemoAdapter(BrandAdapter):
        adapter_id = "vivo-demo"
        brands = ("vivo",)
        capabilities = frozenset({Capability.RESOLVE})
        display_name = "vivo（演示插件）"

        def parse_link(self, text: str):
            if "vivo.example" in text:
                return ParsedLink(adapter_id=self.adapter_id, kind="vivo_demo", url=text, dynamic=False, brand="vivo")
            return None

        def resolve(self, parsed, ctx):
            return ResolvedLink(url=parsed.url, source_link=parsed.url, resolved_at=utcnow(), status_code=200)

    registry = build_default_registry(load_plugins=False)
    registry.register(VivoDemoAdapter())

    adapter = registry.for_brand("vivo")
    assert adapter.adapter_id == "vivo-demo"
    found = registry.find_link("https://vivo.example/firmware.zip")
    assert found is not None and found[0].adapter_id == "vivo-demo"

    # A brand without a public query API simply raises a clear capability error.
    with pytest.raises(UnsupportedCapabilityError):
        adapter.search(DeviceQuery(brand="vivo", model="x100"), AdapterContext(http=None))  # type: ignore[arg-type]

    with pytest.raises(ConfigError):
        registry.register(VivoDemoAdapter())  # duplicate adapter_id


def test_adapter_api_version_is_checked():
    class OldAdapter(BrandAdapter):
        adapter_id = "old"
        api_version = 999
        brands = ("oldbrand",)

    registry = build_default_registry(load_plugins=False)
    with pytest.raises(ConfigError):
        registry.register(OldAdapter())
