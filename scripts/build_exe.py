"""Build standalone OtaAtlas executables with PyInstaller.

Produces both distribution forms in ``--out-dir`` (default: ``<repo>/dist/release``):
  - ``OtaAtlas-<version>-<platform_tag>.exe``: single-file executable (onefile)
  - ``OtaAtlas-<version>-<platform_tag>.zip``: onedir archive (executable + ``_internal/``)
  - ``SHA256SUMS.txt``: SHA-256 checksums for the artifacts

Intermediate PyInstaller work files and ``.spec`` files are kept in a temporary
workspace outside the repository and removed after a successful build (unless
``--keep-build`` is given), so the project root stays clean.

Run with a Python environment that has the project runtime dependencies and
PyInstaller installed, for example::

    pip install -r requirements.txt pyinstaller
    python scripts/build_exe.py
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

LAUNCHER_TEMPLATE = '''"""PyInstaller launcher entry point for OtaAtlas."""

from __future__ import annotations

import sys

from ota_atlas.cli.main import main


def run() -> None:
    if getattr(sys, "frozen", False) and len(sys.argv) <= 1:
        sys.argv.append("--help")
        try:
            main()
        except SystemExit:
            pass
        try:
            input("\\n按回车键退出... (Press Enter to exit)")
        except (EOFError, KeyboardInterrupt):
            pass
        return
    main()


if __name__ == "__main__":
    run()
'''


def _platform_tag() -> str:
    machine = sys.platform
    if sys.platform == "win32":
        return "windows-x64"
    import platform

    arch = platform.machine().lower()
    if machine == "darwin":
        return "macos-arm64" if arch in ("arm64", "aarch64") else "macos-x64"
    return f"linux-{arch}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _runtime_datas(repo_root: Path) -> list[tuple[Path, str]]:
    return [
        (repo_root / "data" / "catalog", "data/catalog"),
        (repo_root / "data" / "latest_snapshot.json", "data"),
        (repo_root / "data" / "xiaomi_devices.json", "data"),
        (repo_root / "data" / "sources" / "oplusrom_link_paths.txt", "data/sources"),
        (repo_root / "LICENSE", "."),
    ]


def _run_pyinstaller(mode: str, entry: Path, datas: list[tuple[Path, str]], work_dir: Path, dist_dir: Path) -> None:
    import PyInstaller.__main__

    args = [
        str(entry),
        "--name", "OtaAtlas",
        f"--{mode}",
        "--console",
        "--clean",
        "--noconfirm",
        "--paths", str(REPO_ROOT / "src"),
        "--collect-submodules", "ota_atlas",
        "--exclude-module", "pytest",
        "--exclude-module", "_pytest",
        "--workpath", str(work_dir),
        "--distpath", str(dist_dir),
        "--specpath", str(work_dir),
    ]
    for src, dest in datas:
        args.extend(["--add-data", f"{src}{os.pathsep}{dest}"])

    print(f"[build] Running PyInstaller ({mode}) ...", flush=True)
    PyInstaller.__main__.run(args)


def _zip_onedir(onedir_folder: Path, archive_root_name: str, zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(onedir_folder.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(onedir_folder).as_posix()
                zf.write(file_path, arcname=f"{archive_root_name}/{rel}")


def build(out_dir: Path, keep_build: bool = False) -> list[Path]:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        version = tomllib.load(fh)["project"]["version"]

    tag = _platform_tag()
    base_name = f"OtaAtlas-{version}-{tag}"
    is_windows = sys.platform == "win32"
    exe_filename = "OtaAtlas.exe" if is_windows else "OtaAtlas"

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    work_root = Path(tempfile.mkdtemp(prefix="ota_pyinstaller_build_")).resolve()
    datas = _runtime_datas(REPO_ROOT)
    entry = work_root / "ota_launcher.py"
    entry.write_text(LAUNCHER_TEMPLATE, encoding="utf-8")

    artifacts: list[Path] = []
    try:
        # 1) Single-file executable
        onefile_dist = work_root / "dist_onefile"
        _run_pyinstaller("onefile", entry, datas, work_root / "work_onefile", onefile_dist)
        built_onefile = onefile_dist / exe_filename
        if not built_onefile.is_file():
            raise RuntimeError(f"PyInstaller onefile output missing: {built_onefile}")
        final_exe = out_dir / (f"{base_name}.exe" if is_windows else base_name)
        shutil.copy2(built_onefile, final_exe)
        artifacts.append(final_exe)

        # 2) Onedir folder packaged as zip
        onedir_dist = work_root / "dist_onedir"
        _run_pyinstaller("onedir", entry, datas, work_root / "work_onedir", onedir_dist)
        built_onedir = onedir_dist / "OtaAtlas"
        if not (built_onedir / exe_filename).is_file():
            raise RuntimeError(f"PyInstaller onedir executable missing under {built_onedir}")
        final_zip = out_dir / f"{base_name}.zip"
        _zip_onedir(built_onedir, base_name, final_zip)
        artifacts.append(final_zip)

        sums_path = out_dir / "SHA256SUMS.txt"
        lines = [f"{_sha256(p)}  {p.name}" for p in artifacts]
        sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        artifacts.append(sums_path)
    except Exception:
        print(f"[build] Build failed; temporary files kept for inspection at: {work_root}", file=sys.stderr)
        raise

    if keep_build:
        print(f"[build] Temporary build directory kept at: {work_root}")
    else:
        shutil.rmtree(work_root, ignore_errors=True)

    return artifacts


def main() -> None:
    parser = argparse.ArgumentParser(description="Build OtaAtlas standalone executables with PyInstaller")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "dist" / "release", help="输出目录")
    parser.add_argument("--keep-build", action="store_true", help="保留临时构建目录以便调试")
    args = parser.parse_args()

    for artifact in build(args.out_dir, keep_build=args.keep_build):
        size_mb = artifact.stat().st_size / (1024 * 1024)
        print(f"[build] Output: {artifact} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()
