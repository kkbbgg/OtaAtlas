"""Unified device catalog shared by naming, the CLI and future GUI clients.

Data lives in ``data/catalog/<brand>.json``. Each entry is a plain record with
provenance (``source`` / ``source_url``) so that the dataset can be reviewed and
extended without touching code.
"""

from __future__ import annotations

import json
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

from pydantic import BaseModel, Field

from ..infra.config import default_data_dir

_CODENAME_SUFFIX_RE = re.compile(r"_(?:eea|in|id|ru|tr|tw|jp|kr|mx|cl|gt|za|lm)_global$|_global$")


def default_catalog_dir() -> Path:
    return default_data_dir() / "catalog"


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


class DeviceCandidate(BaseModel):
    entry: CatalogEntry
    score: int
    tier: int
    exact: bool
    matched_text: str = ""


_BRAND_PAIRS = (
    ("oneplus", "一加"),
    ("xiaomi", "小米"),
    ("redmi", "红米"),
    ("realme", "真我"),
)
_SEPARATOR_RE = re.compile(r"[\s\-_.、,，/\\()（）\[\]【】]+")


def _norm_query_base(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    s = s.replace("1+", "一加").replace("1加", "一加").replace("１＋", "一加")
    s = _SEPARATOR_RE.sub("", s)
    return s


def _search_variants(text: str) -> set[str]:
    base = _norm_query_base(text)
    variants = {base} if base else set()
    if not base:
        return variants
    for en, zh in _BRAND_PAIRS:
        if en in base:
            variants.add(base.replace(en, zh))
        if zh in base:
            variants.add(base.replace(zh, en))
    return {v for v in variants if v}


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

    def find_candidates(
        self,
        query: str,
        *,
        brand: str | None = None,
        region: str | None = None,
        limit: int = 10,
    ) -> list[DeviceCandidate]:
        """Fuzzy device lookup tolerant to case, spaces, hyphens and brand language.

        Returns candidates ordered best-first with ``exact=True`` only when the
        input equals a codename (case-insensitive) or normalises to a full
        name/alias (e.g. ``一加Ace3Pro`` and ``一加ace3pro`` both equal the alias
        ``一加 Ace 3 Pro``). Partial or typo inputs return ``exact=False`` so the
        caller can ask for explicit user confirmation.
        """
        raw = (query or "").strip()
        if not raw:
            return []
        q_norm = _norm_query_base(raw)
        q_variants = _search_variants(raw)
        brand_key = brand.strip().lower() if brand else None
        region_key = region.strip().lower() if region else None
        tokens = [t for t in re.split(r"[\s\-_.、,，/\\]+", unicodedata.normalize("NFKC", raw).lower()) if t]

        best_per_code: dict[tuple[str, str], DeviceCandidate] = {}
        for entry in self.entries:
            eb = entry.brand.lower()
            if brand_key:
                if brand_key == "xiaomi":
                    if eb not in ("xiaomi", "redmi"):
                        continue
                elif brand_key == "redmi":
                    if eb != "redmi" and not (
                        eb == "xiaomi" and any("redmi" in s.lower() or "红米" in s for s in [entry.primary_name, *entry.names, *entry.aliases])
                    ):
                        continue
                elif eb != brand_key:
                    continue
            if region_key:
                regions = {r.lower() for r in entry.regions}
                if regions and region_key not in regions:
                    continue

            code_l = entry.codename.lower()
            if raw.lower() == code_l:
                cand = DeviceCandidate(entry=entry, score=0, tier=0, exact=True, matched_text=entry.codename)
            else:
                name_pool: list[str] = []
                for n in [entry.primary_name, *entry.names, *entry.aliases]:
                    if n and n not in name_pool:
                        name_pool.append(n)
                best_match: tuple[int, int, str] | None = None  # (score, tier, text)

                def _consider(score: int, tier: int, text: str) -> None:
                    nonlocal best_match
                    if best_match is None or (score, tier) < (best_match[0], best_match[1]):
                        best_match = (score, tier, text)

                for n in name_pool:
                    n_base = _norm_query_base(n)
                    if not n_base:
                        continue
                    n_vars = _search_variants(n)
                    overlap = q_variants & n_vars
                    if overlap and q_norm:
                        # Exact normalised match (e.g. 一加Ace3Pro == 一加 Ace 3 Pro).
                        extra = 0 if n_base == q_norm else 1
                        _consider(10 + extra, 1, n)
                        continue
                    if len(q_norm) >= 2:
                        if any(q_norm == v or (v.startswith(q_norm)) for v in n_vars if v) and len(n_base) > len(q_norm):
                            # Prefix: closer length ratio ranks higher.
                            ratio_bonus = int(100 * (1 - len(q_norm) / max(len(n_base), 1)))
                            _consider(100 + ratio_bonus, 2, n)
                        elif any(q_norm in v for v in n_vars) and len(q_norm) >= 3:
                            _consider(300 + len(n_base) - len(q_norm), 3, n)

                if best_match is None and len(tokens) >= 2:
                    name_texts = [_norm_query_base(x) for x in name_pool]
                    matched_by = None
                    for t in tokens:
                        t_vars = _search_variants(t)
                        hits = [i for i, nt in enumerate(name_texts) if any(tv in nt for tv in t_vars)]
                        if not hits:
                            matched_by = None
                            break
                        matched_by = hits[0]
                    if matched_by is not None:
                        _consider(500, 3, name_pool[matched_by])

                if best_match is None and len(q_norm) >= 4:
                    for n in name_pool:
                        nb = _norm_query_base(n)
                        if not nb or not (len(q_norm) * 0.7 <= len(nb) <= len(q_norm) * 1.35):
                            continue
                        r = max(
                            SequenceMatcher(None, qv, nb).ratio()
                            for qv in (q_variants or {q_norm})
                        )
                        if r >= 0.86:
                            _consider(int(800 - r * 100), 4, n)

                if best_match is None:
                    continue
                cand = DeviceCandidate(
                    entry=entry,
                    score=best_match[0],
                    tier=best_match[1],
                    exact=best_match[1] in (0, 1),
                    matched_text=best_match[2],
                )

            key = (entry.brand.lower(), entry.codename.lower())
            prev = best_per_code.get(key)
            if prev is None or (cand.score, cand.tier) < (prev.score, prev.tier):
                best_per_code[key] = cand

        eff_region = (region or "cn").strip().lower()

        def _region_rank(c: DeviceCandidate) -> int:
            regs = {r.lower() for r in c.entry.regions}
            if not regs:
                return 1  # unspecified region sits between explicit match and non-matching region
            return 0 if eff_region in regs else 2

        ordered = sorted(
            best_per_code.values(),
            key=lambda c: (c.score, _region_rank(c), c.tier, c.entry.brand.lower(), c.entry.primary_name.lower()),
        )
        return ordered[:limit] if limit and limit > 0 else ordered

    def chinese_name_for(self, entry: CatalogEntry) -> str | None:
        """Pick a concise Chinese display alias if one exists."""
        for n in [*entry.aliases, *entry.names]:
            if any("一" <= ch <= "鿿" for ch in n) and len(n.strip()) <= 28 and "版" not in n:
                return n.strip()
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
