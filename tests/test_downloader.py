from __future__ import annotations

import hashlib
import json
import re

import httpx
import pytest

from ota_atlas.core.errors import ChecksumMismatchError
from ota_atlas.core.models import ResolvedLink, utcnow
from ota_atlas.download.downloader import Downloader
from ota_atlas.download.verify import verify_file


def make_payload(size: int = 300 * 1024) -> bytes:
    return bytes((i * 37 + 11) % 256 for i in range(size))


def make_transport(payload: bytes, *, etag: str = "etag-1", honor_range: bool = True, claim_range: bool = True, reject_host: str | None = None):
    state: dict = {"ranges": [], "heads": []}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if reject_host and host == reject_host:
            return httpx.Response(403, text="expired")
        if request.method == "HEAD":
            state["heads"].append(host)
            headers = {"content-length": str(len(payload)), "etag": etag}
            if claim_range:
                headers["accept-ranges"] = "bytes"
            return httpx.Response(200, headers=headers)
        rng = request.headers.get("range")
        if rng and honor_range:
            match = re.match(r"bytes=(\d+)-(\d+)", rng)
            start, end = int(match.group(1)), int(match.group(2))
            state["ranges"].append((start, end))
            return httpx.Response(
                206,
                headers={
                    "content-range": f"bytes {start}-{end}/{len(payload)}",
                    "content-length": str(end - start + 1),
                    "etag": etag,
                    "accept-ranges": "bytes",
                },
                content=payload[start : end + 1],
            )
        state["ranges"].append(None)
        return httpx.Response(200, headers={"content-length": str(len(payload)), "etag": etag}, content=payload)

    return httpx.MockTransport(handler), state


def make_downloader(settings, transport) -> tuple[Downloader, httpx.Client]:
    client = httpx.Client(transport=transport, follow_redirects=True)
    return Downloader(settings, client=client, sleep=lambda _: None), client


def test_parallel_download_and_verify(settings, tmp_path):
    payload = make_payload()
    transport, state = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    result = downloader.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        dest_dir=out,
        segments=4,
        chunk_size=64 * 1024,
    )
    client.close()
    assert result.verified is True
    assert result.bytes_downloaded == len(payload)
    assert result.resumed is False
    assert (out / "fw.zip").read_bytes() == payload
    ranged = [r for r in state["ranges"] if r]
    assert len(ranged) == 5  # 300 KiB / 64 KiB -> 5 segments
    assert sorted(start for start, _ in ranged) == [0, 65536, 131072, 196608, 262144]
    assert not list(out.glob("*.part*"))
    assert not list(out.glob("*.bad"))


def test_resume_uses_partial_state(settings, tmp_path):
    payload = make_payload(300 * 1024)
    total = len(payload)
    chunk = 64 * 1024
    transport, state = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    out.mkdir()

    segments = []
    start = 0
    while start < total:
        end = min(total - 1, start + chunk - 1)
        segments.append({"start": start, "end": end, "done": 0})
        start = end + 1
    segments[0]["done"] = segments[0]["end"] - segments[0]["start"] + 1
    segments[1]["done"] = 1000
    buf = bytearray(total)
    s0 = segments[0]
    buf[s0["start"] : s0["end"] + 1] = payload[s0["start"] : s0["end"] + 1]
    s1 = segments[1]
    buf[s1["start"] : s1["start"] + 1000] = payload[s1["start"] : s1["start"] + 1000]
    (out / "fw.zip.part").write_bytes(bytes(buf))
    (out / "fw.zip.part.json").write_text(
        json.dumps({"version": 1, "total_size": total, "etag": "etag-1", "chunk_size": chunk, "segments": segments}),
        encoding="utf-8",
    )

    result = downloader.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        segments=4,
        chunk_size=chunk,
    )
    client.close()
    assert result.resumed is True
    assert (out / "fw.zip").read_bytes() == payload
    ranged = [r for r in state["ranges"] if r]
    assert (s1["start"] + 1000, s1["end"]) in ranged
    assert all(start != 0 for start, _ in ranged)  # first segment was already complete
    assert not list(out.glob("*.part*"))


def test_expired_link_is_re_resolved(settings, tmp_path):
    payload = make_payload(100 * 1024)
    transport, state = make_transport(payload, reject_host="old.example.test")
    downloader, client = make_downloader(settings, transport)
    calls: list[int] = []

    def re_resolve() -> ResolvedLink:
        calls.append(1)
        return ResolvedLink(
            url="https://new.example.test/fw.zip",
            source_link="https://old.example.test/fw.zip",
            resolved_at=utcnow(),
            required_headers={"userid": "oplus-ota|"},
        )

    result = downloader.download(
        url="https://old.example.test/fw.zip",
        filename="fw.zip",
        dest_dir=tmp_path / "out",
        segments=1,
        re_resolve=re_resolve,
    )
    client.close()
    assert len(calls) == 1
    assert result.bytes_downloaded == len(payload)
    assert (tmp_path / "out" / "fw.zip").read_bytes() == payload
    assert state["heads"] == ["new.example.test"]  # old host rejected before HEAD metadata was returned


def test_checksum_mismatch_quarantines_file(settings, tmp_path):
    payload = make_payload(64 * 1024)
    transport, _ = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    with pytest.raises(ChecksumMismatchError) as excinfo:
        downloader.download(
            url="https://cdn.example.test/fw.zip",
            filename="fw.zip",
            expected_md5="0" * 32,
            dest_dir=out,
            segments=1,
        )
    client.close()
    assert excinfo.value.details["mismatches"] == ["md5"]
    assert (out / "fw.zip.bad").exists()
    assert not (out / "fw.zip").exists()
    assert not (out / "fw.zip.part").exists()


def test_range_ignored_by_server_falls_back_to_single_stream(settings, tmp_path):
    payload = make_payload(200 * 1024)
    transport, _ = make_transport(payload, honor_range=False, claim_range=True)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    result = downloader.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        segments=4,
        chunk_size=64 * 1024,
    )
    client.close()
    assert result.verified is True
    assert result.resumed is False
    assert (out / "fw.zip").read_bytes() == payload


def test_existing_valid_file_is_not_downloaded_again(settings, tmp_path):
    payload = make_payload(32 * 1024)
    transport, state = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    out.mkdir()
    (out / "fw.zip").write_bytes(payload)
    result = downloader.download(
        url="https://cdn.example.test/fw.zip",
        filename="fw.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
    )
    client.close()
    assert result.attempts == 0
    assert result.verified is True
    assert state["heads"] == []


def test_verify_file(tmp_path):
    file = tmp_path / "a.bin"
    file.write_bytes(b"hello world")
    ok = verify_file(file, md5=hashlib.md5(b"hello world").hexdigest())
    assert ok.ok is True and ok.mismatches == []
    bad = verify_file(file, sha256="0" * 64)
    assert bad.ok is False and bad.mismatches == ["sha256"]
    assert verify_file(file).ok is None


FRIENDLY = "OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip"


def _friendly_plan(original: str = "orig.zip"):
    from ota_atlas.core.naming import plan_friendly

    return plan_friendly(
        original_filename=original,
        device="OnePlus Ace 3 Pro",
        codename="PJX110",
        version="17.0.1.200(CN01)",
        region="CN",
    )


def test_friendly_naming_success(settings, tmp_path):
    payload = make_payload(64 * 1024)
    transport, _ = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    result = downloader.download(
        url="https://cdn.example.test/orig.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        segments=1,
        naming_plan=_friendly_plan(),
    )
    client.close()
    assert result.filename == FRIENDLY
    assert result.naming_mode == "friendly" and result.naming_fallback is False
    assert result.original_filename == "orig.zip"
    assert (out / FRIENDLY).read_bytes() == payload
    assert not (out / "orig.zip").exists()


def test_friendly_conflict_falls_back_to_original(settings, tmp_path):
    payload = make_payload(64 * 1024)
    transport, _ = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    out.mkdir()
    (out / FRIENDLY).write_bytes(b"an older different file")
    result = downloader.download(
        url="https://cdn.example.test/orig.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        segments=1,
        naming_plan=_friendly_plan(),
    )
    client.close()
    assert result.filename == "orig.zip"
    assert result.naming_mode == "fallback_original"
    assert result.naming_fallback is True
    assert result.naming_fallback_reason == "conflict"
    assert result.requested_filename == FRIENDLY
    assert (out / FRIENDLY).read_bytes() == b"an older different file"  # never overwritten
    assert (out / "orig.zip").read_bytes() == payload


def test_original_name_also_conflicts_gets_suffix(settings, tmp_path):
    payload = make_payload(64 * 1024)
    transport, _ = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    out.mkdir()
    (out / FRIENDLY).write_bytes(b"friendly conflict")
    (out / "orig.zip").write_bytes(b"original conflict")
    result = downloader.download(
        url="https://cdn.example.test/orig.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        segments=1,
        naming_plan=_friendly_plan(),
    )
    client.close()
    assert result.filename == "orig_2.zip"
    assert result.naming_fallback is True
    assert "original_collision" in (result.naming_fallback_reason or "")
    assert (out / "orig_2.zip").read_bytes() == payload
    assert (out / "orig.zip").read_bytes() == b"original conflict"


def test_existing_friendly_file_with_same_content_is_reused(settings, tmp_path):
    payload = make_payload(32 * 1024)
    transport, state = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    out = tmp_path / "out"
    out.mkdir()
    (out / FRIENDLY).write_bytes(payload)
    result = downloader.download(
        url="https://cdn.example.test/orig.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=out,
        naming_plan=_friendly_plan(),
    )
    client.close()
    assert result.attempts == 0
    assert result.filename == FRIENDLY
    assert result.verified is True and result.naming_mode == "friendly"
    assert state["heads"] == []


def test_original_name_plan_keeps_original(settings, tmp_path):
    from ota_atlas.core.naming import plan_original

    payload = make_payload(32 * 1024)
    transport, _ = make_transport(payload)
    downloader, client = make_downloader(settings, transport)
    result = downloader.download(
        url="https://cdn.example.test/orig.zip",
        expected_md5=hashlib.md5(payload).hexdigest(),
        dest_dir=tmp_path / "out",
        segments=1,
        naming_plan=plan_original("orig.zip"),
    )
    client.close()
    assert result.filename == "orig.zip"
    assert result.naming_mode == "original" and result.naming_fallback is False
