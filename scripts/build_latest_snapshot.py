#!/usr/bin/env python3
"""Build ``data/latest_snapshot.json`` from verified public / official sources.

How candidates are collected (no fabricated links, everything verified live):
- Xiaomi / Redmi: ``miui-updates-tracker`` ``data/latest.yml`` -> Stable Recovery
  ``.zip`` packages on official ``*.miui.com`` hosts, preferring CN (``CNXM``)
  builds, each verified with an HTTP Range probe on the official CDN.
- OPPO / OnePlus / realme: combines public ``oplusrom`` manual-package index links
  and packages returned by the vendor's public OTA API, keeping only long-lived
  ``downloadCheck`` entry URLs that pass 302 resolution and in-package
  ``META-INF/com/android/metadata`` model-name verification.

Only models present in ``data/catalog/`` are included so that every snapshot
entry is reachable via ``--device`` fuzzy lookup.

Usage (from repo root):
    .venv/Scripts/python.exe scripts/build_latest_snapshot.py
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from loguru import logger  # noqa: E402

from ota_atlas.core.latest import (  # noqa: E402
    LatestPackageResolver,
    PackageCandidate,
    _DOWNLOADCHECK_RE,
    _OPLUS_MODEL_PREFIX_RE,
    _region_from_entry_region_tag,
    _size_str_to_bytes,
    _ota_downloadcheck_url,
    version_sort_key,
)
from ota_atlas.core.models import DeviceQuery, utcnow  # noqa: E402
from ota_atlas.core.runtime import build_runtime  # noqa: E402


def _log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _load_extra_oplus_model_pool(catalog: Any) -> set[str]:
    pool: set[str] = set()
    seeds_path = ROOT / "data" / "catalog_curated_seeds.json"
    if seeds_path.exists():
        seeds = json.loads(seeds_path.read_text(encoding="utf-8")).get("seeds", {})
        for b in ("oneplus", "oppo", "realme"):
            for s in seeds.get(b, []):
                pool.add(s["codename"].upper())

    for e in catalog.entries:
        if e.brand not in ("oneplus", "oppo", "realme"):
            continue
        code = e.codename.upper()
        # Keep mainstream CN model series only (flagship / Find / Reno recent / Ace / GT),
        # excluding operator-specific or very old niche codes.
        if re.match(r"^P(J|K|L|M|Y)[A-Z0-9]{3}$", code) and code[:3] in (
            "PJA", "PJE", "PJF", "PJZ", "PKR", "PKG", "PKX", "PLA", "PLC", "PLF", "PLG", "PLJ", "PLK", "PMA", "PME", "PMS", "PYB", "PYF",
        ):
            pool.add(code)

    try:
        import urllib.request

        req = urllib.request.Request(
            "https://raw.githubusercontent.com/VeryPond/oplus-rom-links/main/_ref/oplus_models.json",
            headers={"User-Agent": "OtaAtlas-snapshot-builder"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            for m in json.loads(r.read().decode("utf-8")):
                if isinstance(m, str):
                    pool.add(m.strip().upper())
    except Exception as exc:
        _log(f"warn: could not fetch extra oplus_models.json ({exc}); continuing with local pool")
    return pool


def build_xiaomi_entries(
    resolver: LatestPackageResolver,
    catalog: Any,
    *,
    local_yml: Path | None = None,
    workers: int = 8,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    if local_yml and local_yml.exists():
        text = local_yml.read_text(encoding="utf-8")
        source_label = str(local_yml)
    else:
        text, transport = resolver._fetch_github_file_text(
            resolver.xiaomi_index_repo,
            resolver.xiaomi_index_branch,
            "data/latest.yml",
            read_timeout=resolver.yml_read_timeout,
        )
        source_label = transport

    from ota_atlas.core.latest import parse_miui_tracker_yml
    from ota_atlas.adapters.xiaomi.protocol import is_xiaomi_download_url

    raw_entries = parse_miui_tracker_yml(text)
    known_codes = {e.codename.lower(): e for e in catalog.entries if e.brand in ("xiaomi", "redmi")}

    best_cn_by_code: dict[str, dict[str, str]] = {}
    for e in raw_entries:
        code = e.get("codename", "").strip().lower()
        if code not in known_codes:
            continue
        if e.get("branch") != "Stable" or e.get("method") != "Recovery":
            continue
        ver = e.get("version", "")
        link = e.get("link", "")
        if not ver.upper().endswith("CNXM") or not link.lower().endswith(".zip") or not is_xiaomi_download_url(link):
            continue
        prev = best_cn_by_code.get(code)
        if prev is None or (version_sort_key(ver), e.get("date", "")) > (
            version_sort_key(prev["version"]),
            prev.get("date", ""),
        ):
            best_cn_by_code[code] = e

    _log(f"Xiaomi CN Stable Recovery candidates: {len(best_cn_by_code)} (from {source_label})")
    verified_map: dict[str, list[dict[str, Any]]] = {}
    failed = 0

    def _verify_one(item: tuple[str, dict[str, str]]) -> tuple[str, dict[str, Any] | None]:
        code, row = item
        entry = known_codes[code]
        cand = PackageCandidate(
            url=row["link"],
            version_label=row["version"],
            ota_version=row["version"],
            size_bytes=_size_str_to_bytes(row.get("size")),
            md5=row.get("md5") or None,
            region="cn",
            origin="snapshot",
        )
        try:
            v = resolver._verify_candidate(cand, expected_model=code, adapter_id="xiaomi")
            return code, {
                "brand": entry.brand if entry.brand in ("xiaomi", "redmi") else "xiaomi",
                "model": code,
                "region": "cn",
                "version_label": v.version_label,
                "ota_version": row["version"],
                "url": v.url,
                "size_bytes": v.size_bytes,
                "md5": v.md5 or row.get("md5") or None,
                "origin": "miui-updates-tracker (official CDN verified)",
                "verified_at": utcnow().isoformat(),
            }
        except Exception as exc:
            _log(f"  [xiaomi skip] {code} {row['version']}: {exc}")
            return code, None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_verify_one, kv) for kv in best_cn_by_code.items()]
        done_count = 0
        for fut in as_completed(futures):
            code, payload = fut.result()
            done_count += 1
            if payload is not None:
                verified_map[code] = [payload]
            else:
                failed += 1
            if done_count % 25 == 0:
                _log(f"  Xiaomi verification progress: {done_count}/{len(best_cn_by_code)} (ok={len(verified_map)})")

    _log(f"Xiaomi verified snapshot models: {len(verified_map)} (failed={failed})")
    return verified_map, {"candidates": len(best_cn_by_code), "verified": len(verified_map), "failed": failed}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "latest_snapshot.json")
    parser.add_argument("--miui-yml-file", type=Path, default=None, help="Optional local copy of miui latest.yml")
    parser.add_argument("--skip-official-query", action="store_true", help="Only use index txt links for OPLUS")
    parser.add_argument(
        "--stage",
        choices=["all", "xiaomi", "oplus-prepare", "oplus-verify"],
        default="all",
        help="Run only one resumable stage (use --work-dir for checkpoints).",
    )
    parser.add_argument("--work-dir", type=Path, default=None, help="Directory for stage checkpoint JSON files")
    parser.add_argument("--max-seconds", type=float, default=0.0, help="Soft time budget for resumable stages")
    args = parser.parse_args()

    logger.remove()
    rt = build_runtime()
    rt.settings.http.api_min_interval = 0.7
    rt.settings.http.resolve_min_interval = 0.5
    rt.settings.http.timeout_connect = 8.0
    rt.settings.http.timeout_read = 20.0
    rt.settings.http.max_retries = 2

    work_dir = args.work_dir
    if work_dir is not None:
        work_dir.mkdir(parents=True, exist_ok=True)

    def _ckpt_load(name: str, default: Any) -> Any:
        if work_dir is None:
            return default
        p = work_dir / name
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return default

    def _ckpt_save(name: str, data: Any) -> None:
        if work_dir is None:
            return
        p = work_dir / name
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)

    try:
        resolver = LatestPackageResolver(rt, connect_timeout=8.0, index_read_timeout=18.0, yml_read_timeout=90.0)
        t0 = time.time()
        budget_exceeded = False

        def _over_budget() -> bool:
            return args.max_seconds > 0 and (time.time() - t0) >= args.max_seconds

        xm_map = _ckpt_load("xiaomi_done.json", None)
        oplus_map = _ckpt_load("oplus_done.json", None)

        if args.stage in ("all", "xiaomi") and xm_map is None:
            xm_map, xm_stats = build_xiaomi_entries(resolver, rt.catalog, local_yml=args.miui_yml_file)
            _ckpt_save("xiaomi_done.json", xm_map)
            _ckpt_save("xiaomi_stats.json", xm_stats)
            if args.stage == "xiaomi":
                _log("Stage xiaomi complete.")
                return 0

        if args.stage in ("all", "oplus-prepare", "oplus-verify") and oplus_map is None:
            known_brand_by_model: dict[str, str] = {}
            for e in rt.catalog.entries:
                if e.brand in ("oneplus", "oppo", "realme"):
                    known_brand_by_model.setdefault(e.codename.upper(), e.brand)

            prepared_cands = _ckpt_load("oplus_prepared_cands.json", None)
            if prepared_cands is None:
                paths, _from_cache = resolver._oplus_index_paths()
                grouped_paths: dict[str, list[tuple[tuple[int, ...], str, str, str]]] = {}
                for p in paths:
                    parts = p.split("/")
                    stem = parts[-1][:-4]
                    m = _OPLUS_MODEL_PREFIX_RE.match(stem)
                    if not m:
                        continue
                    mcode, ver = m.group(1).upper(), m.group(2).strip()
                    if mcode not in known_brand_by_model:
                        continue
                    dir_part = parts[1] if len(parts) >= 3 else ""
                    reg = _region_from_entry_region_tag(dir_part)
                    grouped_paths.setdefault(mcode, []).append((version_sort_key(ver), p, ver, reg))

                top_txt_tasks: list[tuple[str, str, str, str]] = []
                for mcode, rows in grouped_paths.items():
                    rows.sort(key=lambda x: x[0], reverse=True)
                    cn_rows = [r for r in rows if r[3] == "cn"] or rows
                    for _vk, path_str, ver, reg in cn_rows[:2]:
                        top_txt_tasks.append((mcode, path_str, ver, reg))

                index_cands_by_model: dict[str, list[dict[str, Any]]] = {}
                _log(f"Fetching {len(top_txt_tasks)} candidate txt files from oplusrom...")

                def _fetch_txt(task: tuple[str, str, str, str]) -> tuple[str, dict[str, Any] | None]:
                    mcode, path_str, ver, reg = task
                    try:
                        text, _ = resolver._fetch_github_file_text(
                            resolver.oplus_index_repo, resolver.oplus_index_branch, path_str
                        )
                        urls = _DOWNLOADCHECK_RE.findall(html.unescape(text))
                        if not urls:
                            return mcode, None
                        return mcode, {
                            "url": urls[0],
                            "version_label": ver,
                            "ota_version": None,
                            "region": reg,
                        }
                    except Exception:
                        return mcode, None

                with ThreadPoolExecutor(max_workers=6) as pool:
                    for fut in as_completed([pool.submit(_fetch_txt, t) for t in top_txt_tasks]):
                        mcode, item = fut.result()
                        if item is not None:
                            index_cands_by_model.setdefault(mcode, []).append(item)

                extra_pool = _load_extra_oplus_model_pool(rt.catalog)
                target_models = sorted(m for m in extra_pool if m in known_brand_by_model and not m.startswith("OPD"))
                _log(f"Total OPLUS candidate model codes to query via official API: {len(target_models)}")

                prepared_cands = {
                    "index": index_cands_by_model,
                    "api": {},
                    "targets": target_models,
                    "finished_query": False,
                }
                _ckpt_save("oplus_prepared_cands.json", prepared_cands)

            # Continue API queries incrementally with soft time budget.
            if not prepared_cands.get("finished_query") and not args.skip_official_query and args.stage in ("all", "oplus-prepare"):
                api_map: dict[str, list[dict[str, Any]]] = prepared_cands.setdefault("api", {})
                done_set = set(api_map.keys()) | set(_ckpt_load("oplus_api_done_models.json", []))
                remaining = [m for m in prepared_cands["targets"] if m not in done_set]
                done_models_list: list[str] = list(done_set)
                _log(f"Resuming official API queries: {len(done_set)} done, {len(remaining)} remaining")

                def _query_one_model(mcode: str) -> tuple[str, list[dict[str, Any]]]:
                    b = known_brand_by_model[mcode]
                    cur = f"{mcode}_11.A.1_0001_202501010000"
                    seen = {cur}
                    collected_pkgs: list[Any] = []
                    for _hop in range(3):
                        if _over_budget():
                            break
                        try:
                            res = rt.query.search(
                                DeviceQuery(brand=b, model=mcode, region="cn", branch="stable", current_version=cur),
                                use_cache=False,
                                refresh=True,
                            )
                            if not res.packages:
                                break
                            pkg = res.packages[0]
                            collected_pkgs.append(pkg)
                            next_ver = (pkg.ota_version or "").strip()
                            if not next_ver or next_ver in seen:
                                break
                            seen.add(next_ver)
                            cur = next_ver
                        except Exception:
                            break

                    def _pkg_label(p: Any) -> str:
                        return str((p.extra or {}).get("version_name") or p.ota_version or "")

                    collected_pkgs.sort(key=lambda p: version_sort_key(_pkg_label(p)), reverse=True)
                    out: list[dict[str, Any]] = []
                    seen_urls: set[str] = set()
                    for pkg in collected_pkgs[:2]:
                        u = _ota_downloadcheck_url(pkg)
                        if not u or u in seen_urls:
                            continue
                        seen_urls.add(u)
                        out.append(
                            {
                                "url": u,
                                "version_label": _pkg_label(pkg),
                                "ota_version": pkg.ota_version,
                                "size_bytes": pkg.size_bytes,
                                "region": "cn",
                            }
                        )
                    return mcode, out

                pending: dict[Any, str] = {}
                with ThreadPoolExecutor(max_workers=4) as pool:
                    it = iter(remaining)
                    for _ in range(min(4, len(remaining))):
                        try:
                            m = next(it)
                            pending[pool.submit(_query_one_model, m)] = m
                        except StopIteration:
                            break
                    completed_this_run = 0
                    while pending:
                        done_futs, _ = wait(list(pending.keys()), return_when=FIRST_COMPLETED, timeout=5.0)
                        for fut in done_futs:
                            m = pending.pop(fut)
                            try:
                                _, rows = fut.result()
                            except Exception:
                                rows = []
                            api_map[m] = rows
                            done_models_list.append(m)
                            completed_this_run += 1
                            if completed_this_run % 5 == 0:
                                prepared_cands["api"] = api_map
                                _ckpt_save("oplus_prepared_cands.json", prepared_cands)
                                _ckpt_save("oplus_api_done_models.json", done_models_list)
                                _log(
                                    f"  API query progress this run: {completed_this_run} "
                                    f"(total done {len(done_models_list)}/{len(prepared_cands['targets'])}, "
                                    f"elapsed {time.time() - t0:.0f}s)"
                                )
                        if _over_budget():
                            budget_exceeded = True
                            break
                        while len(pending) < 4:
                            try:
                                m = next(it)
                                pending[pool.submit(_query_one_model, m)] = m
                            except StopIteration:
                                break
                prepared_cands["api"] = api_map
                _ckpt_save("oplus_prepared_cands.json", prepared_cands)
                _ckpt_save("oplus_api_done_models.json", done_models_list)
                if not budget_exceeded:
                    prepared_cands["finished_query"] = True
                    _ckpt_save("oplus_prepared_cands.json", prepared_cands)
                    _log("Official API model queries finished.")
            elif args.skip_official_query:
                prepared_cands["finished_query"] = True
                _ckpt_save("oplus_prepared_cands.json", prepared_cands)

            if budget_exceeded:
                _log("Soft time budget reached; checkpoints saved. Re-run the same command to resume.")
                return 10

            if args.stage == "oplus-prepare":
                _log("Stage oplus-prepare complete.")
                return 0

            # Verify candidates incrementally across runs.
            verify_state = _ckpt_load(
                "oplus_verify_state.json",
                {"done_pairs": [], "results": {}, "failed": 0},
            )
            done_pair_set = {tuple(x) for x in verify_state["done_pairs"]}

            task_pairs: list[tuple[str, dict[str, Any]]] = []
            all_models = sorted(
                set(prepared_cands["index"].keys()) | set(prepared_cands["api"].keys())
            )
            for m in all_models:
                combined_dicts = prepared_cands["index"].get(m, []) + prepared_cands["api"].get(m, [])
                combined = [
                    PackageCandidate.model_validate({**d, "origin": "snapshot"}) for d in combined_dicts
                ]
                # Focus the bundled snapshot on Mainland CN packages: official API candidates and
                # CN-labelled community entries (exclude EX01/in/sg overseas links that reject domestic CDN probes).
                cn_combined = [
                    c for c in combined
                    if "allawntech.com" in c.url or "(CN" in c.version_label or c.ota_version
                ]
                use_combined = cn_combined or combined
                use_combined.sort(key=lambda c: version_sort_key(c.version_label), reverse=True)
                seen_pair: set[str] = set()
                picked = 0
                for c in use_combined:
                    if c.version_label in seen_pair:
                        continue
                    seen_pair.add(c.version_label)
                    pair_key = (m, c.url)
                    if pair_key not in done_pair_set:
                        task_pairs.append((m, {**c.model_dump(), "origin": "snapshot"}))
                        picked += 1
                    if picked >= 2:
                        break

            _log(f"OPLUS verification tasks remaining: {len(task_pairs)}")
            completed_v = 0

            def _record_future(fut: Any, fut_map: dict[Any, tuple[str, dict[str, Any]]]) -> None:
                nonlocal completed_v
                m, d = fut_map[fut]
                url = d["url"]
                if (m, url) not in done_pair_set:
                    done_pair_set.add((m, url))
                    verify_state["done_pairs"].append([m, url])
                    completed_v += 1
                    try:
                        v = fut.result()
                        verify_state["results"].setdefault(m, []).append(v.model_dump())
                    except Exception:
                        verify_state["failed"] += 1

            with ThreadPoolExecutor(max_workers=4) as pool:
                it_v = iter(task_pairs)
                fut_map: dict[Any, tuple[str, dict[str, Any]]] = {}
                for _ in range(min(8, len(task_pairs))):
                    try:
                        m0, d0 = next(it_v)
                        fut_map[
                            pool.submit(
                                resolver._verify_candidate,
                                PackageCandidate.model_validate(d0),
                                expected_model=m0,
                                adapter_id=known_brand_by_model[m0],
                            )
                        ] = (m0, d0)
                    except StopIteration:
                        break

                pending_keys: set[Any] = set(fut_map.keys())
                while pending_keys:
                    if not budget_exceeded and _over_budget():
                        budget_exceeded = True
                    done_now, pending_keys = wait(list(pending_keys), return_when=FIRST_COMPLETED, timeout=3.0)
                    for fut in done_now:
                        _record_future(fut, fut_map)
                    if completed_v and completed_v % 12 == 0:
                        _ckpt_save("oplus_verify_state.json", verify_state)
                        _log(
                            f"  Verified this run: {completed_v} (total failed={verify_state['failed']}, "
                            f"elapsed {time.time() - t0:.0f}s)"
                        )
                    if budget_exceeded:
                        # Drain already-running futures only (never submit new ones) so zero results are lost.
                        if pending_keys:
                            _log(f"Soft budget reached; draining {len(pending_keys)} in-flight checks...")
                            still, _ = wait(list(pending_keys), timeout=35.0)
                            for fut in still:
                                _record_future(fut, fut_map)
                        break
                    # Replenish up to 8 in-flight tasks
                    while len(pending_keys) < 8:
                        try:
                            m0, d0 = next(it_v)
                        except StopIteration:
                            break
                        f_new = pool.submit(
                            resolver._verify_candidate,
                            PackageCandidate.model_validate(d0),
                            expected_model=m0,
                            adapter_id=known_brand_by_model[m0],
                        )
                        pending_keys.add(f_new)
                        fut_map[f_new] = (m0, d0)

            _ckpt_save("oplus_verify_state.json", verify_state)
            if budget_exceeded:
                _log("Soft time budget reached during verification; checkpoints saved.")
                return 10

            oplus_map = {}
            for m in sorted(set(list(verify_state["results"].keys()) + all_models)):
                vlist_raw = verify_state["results"].get(m, [])
                vlist = [PackageCandidate.model_validate(x) for x in vlist_raw]
                vlist.sort(key=lambda c: version_sort_key(c.version_label), reverse=True)
                chosen: list[dict[str, Any]] = []
                seen_v: set[str] = set()
                for v in vlist:
                    if v.version_label in seen_v:
                        continue
                    seen_v.add(v.version_label)
                    ota_v = v.ota_version
                    if not ota_v:
                        for c in prepared_cands["api"].get(m, []):
                            if c["version_label"] == v.version_label and c.get("ota_version"):
                                ota_v = c["ota_version"]
                                break
                    chosen.append(
                        {
                            "brand": known_brand_by_model[m],
                            "model": m,
                            "region": "cn",
                            "version_label": v.version_label,
                            "ota_version": ota_v,
                            "url": v.url,
                            "size_bytes": v.size_bytes,
                            "origin": "official-verified",
                            "verified_at": utcnow().isoformat(),
                        }
                    )
                    if len(chosen) >= 2:
                        break
                if chosen:
                    oplus_map[m] = chosen
            _ckpt_save("oplus_done.json", oplus_map)
            _log(
                f"OPLUS verified snapshot models: {len(oplus_map)} "
                f"(oneplus={sum(1 for v in oplus_map.values() if v[0]['brand'] == 'oneplus')}, "
                f"oppo={sum(1 for v in oplus_map.values() if v[0]['brand'] == 'oppo')}, "
                f"realme={sum(1 for v in oplus_map.values() if v[0]['brand'] == 'realme')})"
            )

        if args.stage in ("all", "oplus-verify"):
            if xm_map is None or oplus_map is None:
                _log("Cannot write final snapshot: xiaomi or oplus stage incomplete.")
                return 10
            payload = {
                "version": 1,
                "generated_at": utcnow().isoformat(),
                "description": "Verified official full-package links for offline / fallback latest resolution.",
                "stats": {
                    "oplus_models": len(oplus_map),
                    "xiaomi_models": len(xm_map),
                    "total_models": len(oplus_map) + len(xm_map),
                },
                "oplus": oplus_map,
                "xiaomi": xm_map,
            }
            args.output.parent.mkdir(parents=True, exist_ok=True)
            tmp_out = args.output.with_suffix(".json.tmp")
            tmp_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp_out.replace(args.output)
            _log(f"Wrote {args.output} ({args.output.stat().st_size} bytes): stats={payload['stats']}")
        return 0
    finally:
        try:
            resolver.close()
        except Exception:
            pass
        rt.close()


if __name__ == "__main__":
    raise SystemExit(main())
