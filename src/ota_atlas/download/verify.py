"""File hashing and checksum verification."""

from __future__ import annotations

import hashlib
from pathlib import Path

from ..core.models import VerifyResult

DEFAULT_CHUNK = 1024 * 1024


def hash_file(path: str | Path, algos: tuple[str, ...] = ("md5", "sha256"), chunk_size: int = DEFAULT_CHUNK) -> dict[str, str]:
    hashers = {name: hashlib.new(name) for name in algos}
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            for hasher in hashers.values():
                hasher.update(chunk)
    return {name: hasher.hexdigest() for name, hasher in hashers.items()}


def verify_file(path: str | Path, md5: str | None = None, sha256: str | None = None) -> VerifyResult:
    target = Path(path)
    hashes = hash_file(target)
    expected_md5 = md5.strip().lower() if md5 else None
    expected_sha256 = sha256.strip().lower() if sha256 else None
    mismatches: list[str] = []
    if expected_md5 and hashes["md5"] != expected_md5:
        mismatches.append("md5")
    if expected_sha256 and hashes["sha256"] != expected_sha256:
        mismatches.append("sha256")
    ok: bool | None
    if not expected_md5 and not expected_sha256:
        ok = None
    else:
        ok = not mismatches
    return VerifyResult(
        path=str(target),
        size_bytes=target.stat().st_size,
        md5=hashes["md5"],
        sha256=hashes["sha256"],
        expected_md5=expected_md5,
        expected_sha256=expected_sha256,
        ok=ok,
        mismatches=mismatches,
    )
