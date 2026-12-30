"""Unified device catalog shared by naming, the CLI and future GUI clients.

Data lives in ``data/catalog/<brand>.json``. Each entry is a plain record with
provenance (``source`` / ``source_url``) so that the dataset can be reviewed and
extended without touching code.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from ..infra.config import default_root

_CODENAME_SUFFIX_RE = re.compile(r"_(?:eea|in|id|ru|tr|tw|jp|kr|mx|cl|gt|za|lm)_global$|_global$")


def default_catalog_dir() -> Path:
    return default_root() / "data" / "catalog"


class CatalogEntry(BaseModel):
    brand: str
    codename: str
    primary_name: str
    names: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    series: str | None = None
    year: int | None = None
    regions: list[str] = Field(default_factory=list)
    source: str | None = None
    source_url: str | None = None
    updated_at: str | None = None


class CatalogService:
    def __init__(self, catalog_dir: Path | None = None) -> None:
        self.catalog_dir = Path(catalog_dir) if catalog_dir else default_catalog_dir()
        self._entries: list[CatalogEntry] | None = None
        self._by_brand_code: dict[tuple[str, str], CatalogEntry] = {}
        self._by_code: dict[str, list[CatalogEntry]] = {}

    # ------------------------------------------------------------------ loading
    def _load(self) -> None:
        if self._entries is not None:
            return
        entries: list[CatalogEntry] = []
        if self.catalog_dir.exists():
            for path in sorted(self.catalog_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                for raw in data.get("entries", []):
                    try:
                        entry = CatalogEntry.model_validate(raw)
                    except Exception:
                        continue
                    if not entry.codename or not entry.primary_name:
                        continue
                    entries.append(entry)
        self._entries = entries
        self._by_brand_code = {}
        self._by_code = {}
        for entry in entries:
            code = entry.codename.lower()
            self._by_brand_code.setdefault((entry.brand.lower(), code), entry)
            self._by_code.setdefault(code, []).append(entry)

    def reload(self) -> None:
        self._entries = None
        self._load()

    @property
    def entries(self) -> list[CatalogEntry]:
        self._load()
        return self._entries or []

    def counts(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for entry in self.entries:
            result[entry.brand] = result.get(entry.brand, 0) + 1
        return result

    # ------------------------------------------------------------------ queries
    def search(
        self,
        query: str | None = None,
        *,
        brand: str | None = None,
        region: str | None = None,
        series: str | None = None,
        limit: int | None = None,
    ) -> list[CatalogEntry]:
        phrase = (query or "").strip().lower()
        tokens = [t for t in phrase.split() if t]
        brand_key = brand.strip().lower() if brand else None
        region_key = region.strip().lower() if region else None
        series_key = series.strip().lower() if series else None

        scored: list[tuple[int, str, str, str, CatalogEntry]] = []
        for entry in self.entries:
            if brand_key and entry.brand.lower() != brand_key:
                continue
            if region_key:
                regions = {r.lower() for r in entry.regions}
                # Empty regions means "not specified / multi-region" and is not filtered out.
                if regions and region_key not in regions:
                    continue
            if series_key and (entry.series or "").lower() != series_key:
                continue
            score = self._match_score(entry, phrase, tokens)
            if score is None:
                continue
            scored.append((score, entry.brand, (entry.primary_name or "").lower(), entry.codename.lower(), entry))

        scored.sort(key=lambda item: item[:4])
        results = [item[4] for item in scored]
        if limit is not None and limit > 0:
            results = results[:limit]
        return results

    @staticmethod
    def _match_score(entry: CatalogEntry, phrase: str, tokens: list[str]) -> int | None:
        if not phrase:
            return 0
        code = entry.codename.lower()
        primary = entry.primary_name.lower()
        names = [n.lower() for n in entry.names if n]
        aliases = [a.lower() for a in entry.aliases if a]
        if phrase == code or phrase == primary:
            return 0
        if phrase in aliases or phrase in names:
            return 1
        # Whole phrase appearing in an English primary/name/alias beats token-only matches.
        name_blob = " | ".join([primary, *names, *aliases])
        if phrase in name_blob:
            return 2
        if primary.startswith(phrase):
            return 2
        # Generic token matching on names first; codename-only token matches rank last.
        name_text = " ".join([primary, *names, *aliases])
        if all(t in name_text for t in tokens):
            return 3
        if all(t in (code + " " + name_text) for t in tokens):
            return 4
        return None

    def by_codename(self, codename: str, brand: str | None = None) -> CatalogEntry | None:
        self._load()
        code = (codename or "").strip().lower()
        if not code:
            return None
        candidates = [code]
        stripped = _CODENAME_SUFFIX_RE.sub("", code)
        if stripped != code:
            candidates.append(stripped)

        if brand:
            brand_key = brand.strip().lower()
            for candidate in candidates:
                entry = self._by_brand_code.get((brand_key, candidate))
                if entry is not None:
                    return entry
        for candidate in candidates:
            matches = self._by_code.get(candidate)
            if matches:
                return matches[0]
        return None

    def display_name(self, brand: str | None, codename: str) -> str | None:
        entry = self.by_codename(codename, brand)
        return entry.primary_name if entry else None
