"""File hashing and checksum verification."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable

from ..core.models import VerifyResult

DEFAULT_CHUNK = 1024 * 1024

HashProgressCallback = Callable[[int, int], None]


def hash_file(
    path: str | Path,
    algos: tuple[str, ...] = ("md5", "sha256"),
    chunk_size: int = DEFAULT_CHUNK,
    progress: HashProgressCallback | None = None,
) -> dict[str, str]:
    target = Path(path)
    hashers = {name: hashlib.new(name) for name in algos}
    try:
        total = target.stat().st_size
    except OSError:
        total = 0
    read_bytes = 0
    with open(target, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            for hasher in hashers.values():
                hasher.update(chunk)
            read_bytes += len(chunk)
            if progress is not None:
                try:
                    progress(read_bytes, total)
                except Exception:  # pragma: no cover - UI callbacks must not break hashing
                    pass
    if progress is not None:
        try:
            progress(read_bytes, total)
        except Exception:  # pragma: no cover
            pass
    return {name: hasher.hexdigest() for name, hasher in hashers.items()}


def verify_file(
    path: str | Path,
    md5: str | None = None,
    sha256: str | None = None,
    *,
    on_demand: bool = False,
    compute_all: bool = False,
    progress: HashProgressCallback | None = None,
) -> VerifyResult:
    """Verify a file's checksum.

    By default (``on_demand=False``) both MD5 and SHA-256 are computed for
    backward compatibility (used by ``ota verify``). When ``on_demand=True``,
    only algorithms needed for expected hashes (or both when ``compute_all=True``)
    are computed; if no hash is requested, the file content is not read at all.
    """
    target = Path(path)
    expected_md5 = md5.strip().lower() if md5 else None
    expected_sha256 = sha256.strip().lower() if sha256 else None

    if on_demand:
        wanted: list[str] = []
        if compute_all or expected_md5:
            wanted.append("md5")
        if compute_all or expected_sha256:
            wanted.append("sha256")
        if not wanted:
            return VerifyResult(
                path=str(target),
                size_bytes=target.stat().st_size,
                md5=None,
                sha256=None,
                expected_md5=expected_md5,
                expected_sha256=expected_sha256,
                ok=None,
                mismatches=[],
            )
        hashes = hash_file(target, algos=tuple(wanted), progress=progress)
    else:
        hashes = hash_file(target, progress=progress)

    actual_md5 = hashes.get("md5")
    actual_sha256 = hashes.get("sha256")
    mismatches: list[str] = []
    if expected_md5 and actual_md5 != expected_md5:
        mismatches.append("md5")
    if expected_sha256 and actual_sha256 != expected_sha256:
        mismatches.append("sha256")
    ok: bool | None
    if not expected_md5 and not expected_sha256:
        ok = None
    else:
        ok = not mismatches
    return VerifyResult(
        path=str(target),
        size_bytes=target.stat().st_size,
        md5=actual_md5,
        sha256=actual_sha256,
        expected_md5=expected_md5,
        expected_sha256=expected_sha256,
        ok=ok,
        mismatches=mismatches,
    )
