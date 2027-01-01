"""Runtime wiring shared by the CLI and tests."""

from __future__ import annotations

from dataclasses import dataclass

from ..adapters import build_default_registry
from ..infra.cache import Store
from ..infra.config import AppSettings, load_settings
from ..infra.http import HttpTransport
from .catalog import CatalogService
from .registry import AdapterRegistry
from .services import NamingService, QueryService, ResolveService


@dataclass
class Runtime:
    settings: AppSettings
    store: Store
    http: HttpTransport
    registry: AdapterRegistry
    catalog: CatalogService
    query: QueryService
    resolver: ResolveService
    naming: NamingService

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> "Runtime":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def build_runtime(settings: AppSettings | None = None) -> Runtime:
    settings = settings or load_settings()
    settings.ensure_dirs()
    store = Store(settings.db_path, history_retention_days=settings.cache.history_retention_days)
    http = HttpTransport(settings)
    registry = build_default_registry()
    catalog = CatalogService()
    query = QueryService(registry, store, settings, http)
    resolver = ResolveService(registry, http)
    naming = NamingService(settings, catalog, http)
    return Runtime(
        settings=settings,
        store=store,
        http=http,
        registry=registry,
        catalog=catalog,
        query=query,
        resolver=resolver,
        naming=naming,
    )
