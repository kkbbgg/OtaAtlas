from __future__ import annotations

from pathlib import Path

import pytest

from ota_atlas.core.catalog import CatalogService

CATALOG_DIR = Path(__file__).resolve().parents[1] / "data" / "catalog"


@pytest.fixture(scope="module")
def catalog() -> CatalogService:
    return CatalogService(CATALOG_DIR)


@pytest.mark.parametrize(
    "query,expected_code",
    [
        ("一加 Ace 3 Pro", "PJX110"),
        ("一加Ace3Pro", "PJX110"),
        ("一加ace3pro", "PJX110"),
        ("一加ACE-3_PRO", "PJX110"),
        ("1+ Ace3 Pro", "PJX110"),
        ("1加ace3pro", "PJX110"),
        ("OnePlus Ace 3 Pro", "PJX110"),
        ("oneplusace3pro", "PJX110"),
        ("PJX110", "PJX110"),
        ("pjx110", "PJX110"),
        ("一加Ace7Pro", "PMS110"),
        ("一加 ace7pro", "PMS110"),
        ("Ace 7 Pro", "PMS110"),
        ("一加16", "PYB110"),
        ("oneplus 16", "PYB110"),
        ("OPPO Find X9 Pro", "PLG110"),
        ("findx9pro", "PLG110"),
        ("真我GT8", "RMX6699"),
        ("真我 gt8", "RMX6699"),
        ("realmeGT8", "RMX6699"),
        ("小米18", "venice"),
        ("小米 18", "venice"),
        ("xiaomi 18", "venice"),
        ("红米K90", "annibale"),
        ("红米 K90", "annibale"),
        ("Redmi K90", "annibale"),
        ("redmik90", "annibale"),
    ],
)
def test_fuzzy_exact_variants_resolve_to_expected_top(catalog: CatalogService, query: str, expected_code: str) -> None:
    cands = catalog.find_candidates(query, region="cn")
    assert cands, f"no candidates for {query!r}"
    assert cands[0].entry.codename == expected_code, (
        f"{query!r} -> {[(c.entry.primary_name, c.entry.codename) for c in cands[:3]]}"
    )
    assert cands[0].exact is True


def test_typo_fuzzy_returns_non_exact_candidates(catalog: CatalogService) -> None:
    cands = catalog.find_candidates("一加ace3pro手滑", region="cn")
    assert cands
    assert cands[0].entry.codename == "PJX110"
    assert cands[0].exact is False


def test_codename_exact_beats_similar_names(catalog: CatalogService) -> None:
    cands = catalog.find_candidates("PJX110")
    assert cands and cands[0].entry.codename == "PJX110"
    assert cands[0].score == 0 and cands[0].tier == 0


def test_tied_exact_cn_prefers_cn_region_first(catalog: CatalogService) -> None:
    cands = catalog.find_candidates("真我gt8pro", region="cn")
    assert cands and cands[0].exact
    assert cands[0].entry.codename == "RMX5200"


def test_brand_filter_limits_results(catalog: CatalogService) -> None:
    cands = catalog.find_candidates("一加16", brand="oneplus")
    assert cands and all(c.entry.brand == "oneplus" for c in cands)


def test_unrelated_garbage_returns_empty(catalog: CatalogService) -> None:
    assert catalog.find_candidates("不存在的手机XYZ987654321") == []
    assert catalog.find_candidates("") == []
    assert catalog.find_candidates("   ") == []


def test_latest_models_present_with_chinese_aliases(catalog: CatalogService) -> None:
    required_codes = {
        "PMS110",
        "PYB110",
        "PYF110",
        "RMX6699",
        "PJX110",
        "PLG110",
        "venice",
        "pudding",
        "annibale",
    }
    entries_by_code = {e.codename.lower(): e for e in catalog.entries}
    for code in required_codes:
        assert code.lower() in entries_by_code, f"missing latest model code {code} in catalog"
    assert len(catalog.entries) >= 1300
    assert catalog.chinese_name_for(entries_by_code["pms110"]) is not None