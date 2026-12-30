"""Manual live test: real multi-GB OTA download, mid-download kill/resume, MD5 verification and reuse.

Default behavior is isolated and cleans up after itself:
- Creates a temporary OTA_ATLAS_HOME under project `var/`.
- Copies local config/config.toml (or config.example.toml) and data/catalog into that isolated root.
- Downloads the full package, terminates the process mid-download, resumes to completion,
  verifies MD5, runs `ota verify`, and tests same-file reuse (attempts=0).
- Deletes the entire temporary root afterwards unless --keep is passed, and writes
  `var/live_dl_last_result.json` as the machine-readable report.

Usage (from project root):
    .venv\\Scripts\\python.exe scripts/live_download_test.py
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ota_atlas.core.models import DeviceQuery  # noqa: E402
from ota_atlas.core.runtime import build_runtime  # noqa: E402
from ota_atlas.infra.config import load_settings  # noqa: E402


def run_cli(args: list[str], env: dict[str, str], timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "ota_atlas", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def read_partial_state(downloads: Path) -> tuple[int, str | None]:
    files = sorted(downloads.glob("*.part.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return 0, None
    try:
        state = json.loads(files[0].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0, None
    done = sum(int(s.get("done", 0)) for s in state.get("segments", []))
    name = files[0].name[: -len(".part.json")]
    return done, name


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brand", default="xiaomi")
    parser.add_argument("--model", default="houji")
    parser.add_argument("--region", default="cn")
    parser.add_argument("--version", default="OS2.0.5.0.VNCCNXM")
    parser.add_argument("--part-mb", type=int, default=256, help="Interrupt after this many MiB are downloaded")
    parser.add_argument("--keep", action="store_true", help="Keep temporary download directory for inspection")
    args = parser.parse_args()

    var_dir = ROOT / "var"
    var_dir.mkdir(parents=True, exist_ok=True)
    tmp_root = Path(tempfile.mkdtemp(prefix="live_dl_test_", dir=str(var_dir)))
    downloads = tmp_root / "downloads"
    results: dict = {"temp_root": str(tmp_root)}
    exit_code = 1

    env = dict(os.environ)
    env["OTA_ATLAS_HOME"] = str(tmp_root)
    env["COLUMNS"] = "120"
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        (tmp_root / "config").mkdir(parents=True, exist_ok=True)
        src_cfg = ROOT / "config" / "config.toml"
        if not src_cfg.exists():
            src_cfg = ROOT / "config.example.toml"
        if src_cfg.exists():
            shutil.copy2(src_cfg, tmp_root / "config" / "config.toml")
        shutil.copytree(ROOT / "data" / "catalog", tmp_root / "data" / "catalog")

        settings = load_settings(root=tmp_root)
        rt = build_runtime(settings)
        try:
            q = DeviceQuery(brand=args.brand, model=args.model, region=args.region, current_version=args.version)
            qresult = rt.query.search(q, refresh=True)
            if not qresult.packages:
                raise RuntimeError("query returned no packages")
            package = qresult.packages[0]
            package_id = package.id
            expected_md5 = package.md5
            expected_size = package.size_bytes
            results["query"] = {
                "ota_version": package.ota_version,
                "security_patch": package.security_patch,
                "publish_time": package.publish_time,
                "size_bytes": expected_size,
                "md5": expected_md5,
                "package_id": package_id,
            }
        finally:
            rt.close()

        # 1) Start download and terminate it once enough bytes are written.
        proc = subprocess.Popen(
            [sys.executable, "-m", "ota_atlas", "download", "--package-id", package_id, "-o", str(downloads), "--json"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        threshold = args.part_mb * 1024 * 1024
        start_wait = time.monotonic()
        done_bytes = 0
        part_name = None
        deadline = start_wait + 120.0
        try:
            while time.monotonic() < deadline:
                done_bytes, part_name = read_partial_state(downloads)
                if done_bytes >= threshold:
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.5)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)

        results["interrupt"] = {
            "partial_done_bytes": done_bytes,
            "partial_file_name": part_name,
            "process_returncode": proc.returncode,
            "state_file_present": bool(list(downloads.glob("*.part.json"))),
            "wait_seconds": round(time.monotonic() - start_wait, 2),
        }

        # 2) Resume to completion with --json.
        t0 = time.monotonic()
        resumed_proc = run_cli(["download", "--package-id", package_id, "-o", str(downloads), "--json"], env)
        resume_wall = round(time.monotonic() - t0, 2)
        results["resume_wall_seconds"] = resume_wall
        try:
            resumed = json.loads(resumed_proc.stdout)
        except json.JSONDecodeError as exc:
            results["resume_stdout_head"] = resumed_proc.stdout[:500]
            results["resume_stderr_tail"] = resumed_proc.stderr[-500:]
            raise RuntimeError("resume command did not output JSON") from exc
        results["resume"] = resumed
        results["resume_returncode"] = resumed_proc.returncode

        if resumed_proc.returncode != 0 or resumed.get("ok") is False:
            results["passed"] = False
            exit_code = 1
        else:
            verify_proc = run_cli(["verify", resumed["path"], "--md5", expected_md5 or "", "--json"], env)
            results["verify"] = json.loads(verify_proc.stdout)

            t1 = time.monotonic()
            reuse_proc = run_cli(["download", "--package-id", package_id, "-o", str(downloads), "--json"], env, timeout=300)
            results["reuse_wall_seconds"] = round(time.monotonic() - t1, 2)
            results["reuse"] = json.loads(reuse_proc.stdout)
            results["leftover_parts"] = [str(p) for p in downloads.glob("*.part*")]

            checks = {
                "resume_flag_true": resumed.get("resumed") is True,
                "resume_verified_true": resumed.get("verified") is True,
                "md5_matches": (not expected_md5) or (resumed.get("md5") == expected_md5),
                "size_matches": (
                    (not expected_size) or (abs(int(resumed.get("total_bytes", 0)) - expected_size) / max(expected_size, 1) < 0.02)
                ) and (resumed.get("bytes_downloaded") == resumed.get("total_bytes")),
                "friendly_naming": resumed.get("naming_mode") == "friendly" and resumed.get("naming_fallback") is False,
                "verify_cli_ok": results["verify"].get("ok") is True,
                "reuse_attempts_zero": results["reuse"].get("attempts") == 0,
                "no_part_left": len(results["leftover_parts"]) == 0,
            }
            results["checks"] = checks
            results["passed"] = all(checks.values())
            exit_code = 0 if results["passed"] else 1
    except Exception as exc:
        results["error"] = f"{type(exc).__name__}: {exc}"
        results["passed"] = False
        exit_code = 1
    finally:
        if args.keep:
            results["cleaned"] = False
        else:
            shutil.rmtree(tmp_root, ignore_errors=True)
            results["cleaned"] = not tmp_root.exists()
        report_path = var_dir / "live_dl_last_result.json"
        report_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(results, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
