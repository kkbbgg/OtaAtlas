"""Build unified device catalog JSON from public source snapshots (offline).

Inputs (see data/sources/README.md):
- data/sources/mobilemodels/mm_*.md
- data/sources/arb_device_metadata.json
- data/sources/oplusrom_link_paths.txt
- data/xiaomi_devices.json (Xiaomi device-list)
- data/catalog_curated_seeds.json (manually verified priority seeds; keeps script idempotent)

Output: data/catalog/{xiaomi,oppo,oneplus,realme}.json
Usage: .venv\\Scripts\\python.exe scripts/build_catalog.py
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "data" / "sources"
CATALOG_DIR = ROOT / "data" / "catalog"
TODAY = "2026-12-30"

# For OPlus, query --model takes the model code (PJX110 / CPH2649IN / RMX3706), not the board codename.
MODEL_RE = re.compile(r"^[A-Z][A-Z0-9]{2,18}$")

SOURCE_URLS = {
    "mobilemodels": "https://github.com/KHwang9883/MobileModels/tree/master/brands",
    "arb": "https://github.com/Bartixxx32/OnePlus-antirollchecker/blob/main/config.py",
    "oplusrom": "https://github.com/chlink2025/oplusrom/tree/main/links",
    "xiaomi": "https://github.com/YuKongA/Updater-KMP/tree/device-list",
}

ZH_TERMS = [
    ("至尊版", "Ultra"),
    ("竞速版", "Racing"),
    ("青春版", "Lite"),
    ("活力版", "Lite"),
    ("探索版", "Explorer"),
    ("大师版", "Master"),
    ("标准版", ""),
    ("玩家版", "Gaming"),
    ("顶配版", ""),
    ("版", ""),
    ("系列", ""),
]


def clean_model_code(token: str) -> str | None:
    token = token.strip().upper()
    if not MODEL_RE.fullmatch(token) or not re.search(r"\d", token):
        return None
    return token


def is_ascii(text: str) -> bool:
    return bool(text) and all(ord(ch) < 128 for ch in text)


def clean_english_name(heading: str) -> str:
    name = heading.strip().rstrip(":：").strip()
    name = re.sub(r"\s*\(\s*`[^`]*`\s*\)$", "", name)
    return re.sub(r"\s+", " ", name).strip()


def translate_cn_heading(heading: str, code: str, brand: str) -> str:
    name = heading.strip().rstrip(":：").strip()
    name = re.sub(r"\s*\(\s*`[^`]*`\s*\)$", "", name)
    name = re.sub(r"（.*?）", "", name)
    name = name.replace("一加手机", "OnePlus").replace("一加", "OnePlus").replace("真我", "realme")
    for zh, en in ZH_TERMS:
        name = name.replace(zh, en)
    name = re.sub(r"\s+", " ", name).strip(" -_")
    if is_ascii(name):
        return name
    brand_prefix = {"oneplus": "OnePlus", "oppo": "OPPO", "realme": "realme"}[brand]
    return f"{brand_prefix} {code}"


def parse_mobilemodels(path: Path) -> list[dict]:
    records: list[dict] = []
    heading = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\*\*(.+?)\*\*$", line.strip())
        if m:
            heading = m.group(1)
            continue
        if "`" not in line or not heading:
            continue
        parts = re.split(r"[:：]", line, maxsplit=1)
        left = parts[0]
        desc = parts[1].strip() if len(parts) > 1 else ""
        # Skip backticked codename-only lines if not model codes; clean_model_code filters.
        codes = []
        for tok in re.findall(r"`([^`]+)`", left):
            code = clean_model_code(tok)
            if code and code not in codes:
                codes.append(code)
        if not codes:
            continue
        code_tag_match = re.search(r"\(\s*`([^`]+)`\s*\)$", heading.strip().rstrip(":："))
        board_codename = code_tag_match.group(1) if code_tag_match else None
        for code in codes:
            records.append({"heading": heading, "code": code, "desc": desc, "board_codename": board_codename})
    return records


def infer_series(primary: str, code: str) -> str:
    text = primary or ""
    for marker, series in (
        ("Ace", "Ace"), ("Nord", "Nord"), ("Pad", "Pad"), ("Find X", "Find X"), ("Find N", "Find N"),
        ("Reno", "Reno"), ("GT", "GT"), ("Neo", "Neo"), ("Turbo", "Turbo"),
    ):
        if marker.lower() in text.lower():
            return series
    if code.startswith("RMX"):
        return "Other"
    return text.split(" ")[0] if text else "Other"


class Merger:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict] = {}
        self.primary_priority: dict[tuple[str, str], int] = {}

    def add(
        self,
        *,
        brand: str,
        code: str,
        primary: str | None,
        names: list[str] | None = None,
        aliases: list[str] | None = None,
        regions: list[str] | None = None,
        series: str | None = None,
        year: int | None = None,
        source: str,
        source_url: str,
        priority: int = 1,
        source_list: list[str] | None = None,
    ) -> None:
        code_clean = clean_model_code(code) if brand != "xiaomi" else (code.strip().lower() if code.strip() else "")
        if not code_clean:
            return
        key = (brand, code_clean)
        existing = self.items.get(key)
        all_names = []
        for n in (names or []) + ([primary] if primary else []):
            n = n.strip()
            if n and "`" not in n and len(n) <= 80 and n not in all_names:
                all_names.append(n)
        all_aliases = []
        for a in (aliases or []) + (names or []):
            a = a.strip() if a else ""
            if a and "`" not in a and len(a) <= 80 and a not in all_aliases:
                all_aliases.append(a)
        reg_list = [r.strip().lower() for r in (regions or []) if r and r.strip()]

        if existing is None:
            chosen = primary if (primary and is_ascii(primary)) else f"{brand.title()} {code_clean}"
            if not is_ascii(chosen):
                chosen = f"{brand.title()} {code_clean}"
            self.items[key] = {
                "brand": brand,
                "codename": code_clean,
                "primary_name": chosen,
                "names": all_names[:14],
                "aliases": [a for a in all_aliases if a != chosen][:14],
                "series": series or infer_series(chosen, code_clean),
                "year": year,
                "regions": list(dict.fromkeys(reg_list)),
                "source": source,
                "source_url": source_url,
                "updated_at": TODAY,
                "_sources": list(dict.fromkeys(source_list or [source])),
            }
            self.primary_priority[key] = priority if (primary and is_ascii(primary)) else 0
            return

        for n in all_names:
            if n not in existing["names"] and len(existing["names"]) < 14:
                existing["names"].append(n)
        for a in all_aliases:
            if a != existing["primary_name"] and a not in existing["aliases"] and len(existing["aliases"]) < 14:
                existing["aliases"].append(a)
        for r in reg_list:
            if r not in existing["regions"]:
                existing["regions"].append(r)
        if year and not existing["year"]:
            existing["year"] = year
        if series and (not existing["series"] or existing["series"] == "Other"):
            existing["series"] = series
        for s in (source_list or [source]):
            if s not in existing["_sources"] and len(existing["_sources"]) < 6:
                existing["_sources"].append(s)
        existing["source"] = "; ".join(existing["_sources"][:4])
        if primary and is_ascii(primary) and priority > self.primary_priority.get(key, 0):
            old_primary = existing["primary_name"]
            if old_primary and old_primary not in existing["aliases"] and len(existing["aliases"]) < 14:
                existing["aliases"].append(old_primary)
            existing["primary_name"] = primary
            self.primary_priority[key] = priority
        # Keep primary out of aliases where possible
        if existing["primary_name"] in existing["aliases"]:
            existing["aliases"].remove(existing["primary_name"])


def _zh_aliases_for(brand: str, primary: str) -> list[str]:
    """Derive compact / spaced Chinese aliases from an ASCII market name."""
    out: list[str] = []
    for prefix, zh in (("OnePlus", "一加"), ("Xiaomi", "小米"), ("Redmi", "红米"), ("REDMI", "红米"), ("realme", "真我")):
        if primary.lower().startswith(prefix.lower()):
            rest = primary[len(prefix):].strip()
            spaced = f"{zh} {rest}".strip()
            compact = f"{zh}{rest.replace(' ', '')}".strip()
            out.extend([spaced, compact])
            break
    # Preserve given order while dropping duplicates and empties.
    return list(dict.fromkeys(x for x in out if x))


def build_xiaomi(seed_data: dict) -> list[dict]:
    src = json.loads((ROOT / "data" / "xiaomi_devices.json").read_text(encoding="utf-8"))
    seeds_by_code: dict[str, list[dict]] = {}
    for key in ("xiaomi", "redmi"):
        for entry in seed_data.get("seeds", {}).get(key, []):
            seeds_by_code.setdefault(entry["codename"].lower(), []).append(entry)

    entries = []
    seen = set()
    for item in src.get("devices", []):
        code = str(item.get("deviceCodeName", "")).strip().lower()
        name = str(item.get("deviceName", "")).strip()
        if not code or not name or code in seen:
            continue
        seen.add(code)
        parts = [p.strip() for p in name.split(" / ") if p.strip()]
        ascii_parts = [p for p in parts if is_ascii(p)]
        brand = "redmi" if parts[0].startswith(("Redmi", "POCO")) else "xiaomi"
        brand_label = "Redmi" if brand == "redmi" else "Xiaomi"
        primary = ascii_parts[0] if ascii_parts else f"{brand_label} {code}"
        zh_auto = _zh_aliases_for("redmi" if primary.lower().startswith("redmi") else "xiaomi", primary)
        extra_names: list[str] = []
        extra_aliases: list[str] = []
        for s in seeds_by_code.get(code, []):
            for n in s.get("names", []):
                if n not in extra_names:
                    extra_names.append(n)
            for a in s.get("aliases", []):
                if a not in extra_aliases:
                    extra_aliases.append(a)
        all_names = list(dict.fromkeys(parts + extra_names + zh_auto))
        all_aliases = list(dict.fromkeys(extra_aliases + zh_auto + parts[1:]))
        all_aliases = [a for a in all_aliases if a != primary][:14]
        entries.append({
            "brand": brand,
            "codename": code,
            "primary_name": primary,
            "names": all_names[:14],
            "aliases": all_aliases,
            "series": primary.split(" ")[0],
            "year": None,
            "regions": [],
            "source": "Updater-KMP device-list (Apache-2.0) + curated Chinese aliases",
            "source_url": SOURCE_URLS["xiaomi"],
            "updated_at": TODAY,
        })
    return entries


def main() -> None:
    merger = Merger()

    # 0) Curated seeds from data/catalog_curated_seeds.json (idempotent, not read from generated output)
    seed_primary: dict[str, str] = {}
    curated_path = ROOT / "data" / "catalog_curated_seeds.json"
    seed_data: dict = {"seeds": {}}
    if curated_path.exists():
        seed_data = json.loads(curated_path.read_text(encoding="utf-8"))
        for brand, entries in seed_data.get("seeds", {}).items():
            for entry in entries:
                seed_primary[entry["codename"]] = entry.get("primary_name") or ""
                merger.add(
                    brand=entry["brand"],
                    code=entry["codename"],
                    primary=entry.get("primary_name"),
                    names=entry.get("names"),
                    aliases=entry.get("aliases"),
                    regions=entry.get("regions"),
                    series=entry.get("series"),
                    year=entry.get("year"),
                    source="curated seed (verified public notes)",
                    source_url="",
                    priority=6,
                    source_list=["curated seed"],
                )

    # 1) MobileModels English first (high priority clean English names), then Chinese
    mm_specs = [
        ("mm_oneplus_en.md", "oneplus", ["global"], True, 5),
        ("mm_oppo_global_en.md", "oppo", ["global"], True, 5),
        ("mm_realme_global_en.md", "realme", ["global"], True, 5),
        ("mm_oneplus.md", "oneplus", ["cn"], False, 2),
        ("mm_oppo_cn.md", "oppo", ["cn"], False, 2),
        ("mm_realme_cn.md", "realme", ["cn"], False, 2),
    ]
    for filename, brand, regions, is_en, prio in mm_specs:
        records = parse_mobilemodels(SOURCES / "mobilemodels" / filename)
        for rec in records:
            code = rec["code"]
            if is_en:
                primary = clean_english_name(rec["heading"])
            else:
                primary = translate_cn_heading(rec["heading"], code, brand)
            # Prefer curated English seed if we already have one for this code.
            if code in seed_primary and is_ascii(seed_primary[code]) and prio < 6:
                primary_use = seed_primary[code]
                prio_use = 6
            else:
                primary_use = primary
                prio_use = prio
            raw_aliases: list[str] = []
            if rec["desc"]:
                raw_aliases.append(rec["desc"])
            if rec["board_codename"]:
                raw_aliases.append(rec["board_codename"])
            raw_aliases.extend(_zh_aliases_for(brand, primary_use))
            aliases = list(dict.fromkeys(raw_aliases))
            clean_h = clean_english_name(rec["heading"]) if is_en else rec["heading"].rstrip(":：").strip()
            merger.add(
                brand=brand,
                code=code,
                primary=primary_use,
                names=[clean_h, rec["desc"]],
                aliases=aliases,
                regions=regions,
                source=f"MobileModels ({filename})",
                source_url=SOURCE_URLS["mobilemodels"],
                priority=prio_use,
                source_list=[f"MobileModels:{filename}"],
            )

    # 2) ARB DEVICE_METADATA (adds Nord/OPPO region model codes)
    arb = json.loads((SOURCES / "arb_device_metadata.json").read_text(encoding="utf-8"))
    region_map = {"CN": "cn", "GLO": "global", "EU": "eu", "IN": "in", "NA": "na", "SG": "sg"}
    for _key, meta in arb.items():
        name = (meta.get("name") or "").strip()
        brand = "oppo" if name.lower().startswith("oppo") else "oneplus"
        for reg_code, model in (meta.get("models") or {}).items():
            for model_part in str(model).split("/"):
                model_clean = clean_model_code(model_part)
                if not model_clean:
                    continue
                primary = name if brand == "oneplus" else (seed_primary.get(model_clean) or f"OPPO {name.split(' ', 1)[-1]}" if name.lower().startswith("oppo ") else name)
                if primary.lower().startswith("oppo "):
                    primary = "OPPO " + primary[5:]
                merger.add(
                    brand=brand,
                    code=model_clean,
                    primary=primary,
                    names=[name],
                    aliases=[f"{name} ({reg_code})"],
                    regions=[region_map.get(reg_code, reg_code.lower())],
                    source=f"ARB DEVICE_METADATA ({reg_code})",
                    source_url=SOURCE_URLS["arb"],
                    priority=4,
                    source_list=[f"ARB:{reg_code}"],
                )

    # 3) oplusrom link filename prefixes (confirms OTA model codes and regions)
    dir_name_map = {
        "一加10Pro": "OnePlus 10 Pro", "一加11": "OnePlus 11", "一加12": "OnePlus 12", "一加13": "OnePlus 13",
        "一加13T": "OnePlus 13T", "一加15": "OnePlus 15", "一加ACE3": "OnePlus Ace 3", "一加ACE3PRO": "OnePlus Ace 3 Pro",
        "一加ACE5": "OnePlus Ace 5", "一加ACE5Pro": "OnePlus Ace 5 Pro", "一加ACE5竞速版": "OnePlus Ace 5 Racing",
        "一加ACE5至尊版": "OnePlus Ace 5 Ultra", "一加Ace2": "OnePlus Ace 2", "一加Ace2Pro": "OnePlus Ace 2 Pro",
        "一加Ace2V": "OnePlus Ace 2V", "一加Ace6": "OnePlus Ace 6", "一加Ace6T": "OnePlus Ace 6T",
        "一加AcePro": "OnePlus Ace Pro", "一加Turbo6": "OnePlus Turbo 6", "一加Turbo6v": "OnePlus Turbo 6V",
        "一加ace3v": "OnePlus Ace 3V", "OPPOFINDX7Ultra": "OPPO Find X7 Ultra", "OPPOFindN3": "OPPO Find N3",
        "OPPOFindX6Pro": "OPPO Find X6 Pro", "真我GT8Pro": "realme GT8 Pro",
    }
    for line in (SOURCES / "oplusrom_link_paths.txt").read_text(encoding="utf-8").splitlines():
        parts = line.strip().split("/")
        if len(parts) != 3 or not parts[2].endswith(".txt"):
            continue
        directory, filename = parts[1], parts[2]
        stem = filename[:-4]
        if " " in stem or "_" not in stem:
            continue
        code = clean_model_code(stem.split("_", 1)[0])
        if not code:
            continue
        base_dir = directory.split(" (")[0].replace("(", " (").strip()
        region = "cn"
        if "(GLO)" in directory:
            region = "global"
        elif "(IN)" in directory:
            region = "in"
        elif "(EU)" in directory:
            region = "eu"
        brand = "oppo" if directory.lower().startswith("oppo") else ("realme" if directory.startswith("真我") or directory.lower().startswith("realme") else "oneplus")
        en_base = dir_name_map.get(base_dir)
        if en_base is None:
            if brand == "oneplus" and base_dir.startswith("OnePlus"):
                en_base = base_dir
            else:
                en_base = f"{brand.title()} {code}"
        merger.add(
            brand=brand,
            code=code,
            primary=en_base,
            names=[en_base],
            aliases=[code],
            regions=[region],
            source="oplusrom links",
            source_url=SOURCE_URLS["oplusrom"],
            priority=1,
            source_list=["oplusrom:links"],
        )

    # Clean primary names that accidentally contain non-ASCII / duplicates
    by_brand: dict[str, list[dict]] = {}
    for (brand, _code), entry in merger.items.items():
        entry.pop("_sources", None)
        entry["names"] = [n for n in entry["names"] if n]
        entry["aliases"] = [a for a in entry["aliases"] if a and a != entry["primary_name"]]
        by_brand.setdefault(brand, []).append(entry)

    CATALOG_DIR.mkdir(parents=True, exist_ok=True)
    xiaomi_entries = build_xiaomi(seed_data)
    (CATALOG_DIR / "xiaomi.json").write_text(
        json.dumps({"brand": "xiaomi", "version": 1, "updated_at": TODAY, "source": "Updater-KMP device-list + curated Chinese aliases", "entries": xiaomi_entries}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    for brand in ("oppo", "oneplus", "realme"):
        items = sorted(by_brand.get(brand, []), key=lambda e: (e["codename"].lower(), e["primary_name"]))
        payload = {
            "brand": brand,
            "version": 1,
            "updated_at": TODAY,
            "source": "Merged public sources (KHwang9883 MobileModels, ARB metadata, oplusrom links, curated seeds)",
            "entries": items,
        }
        (CATALOG_DIR / f"{brand}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    total_oplus = sum(len(by_brand.get(b, [])) for b in ("oppo", "oneplus", "realme"))
    print("xiaomi entries (incl. redmi):", len(xiaomi_entries))
    for brand in ("oppo", "oneplus", "realme"):
        items = by_brand.get(brand, [])
        ascii_primary = sum(1 for e in items if is_ascii(e["primary_name"]))
        print(f"{brand}: {len(items)} entries ({ascii_primary} ASCII primary names)")


if __name__ == "__main__":
    main()
