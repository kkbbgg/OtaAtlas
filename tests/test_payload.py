from __future__ import annotations

import bz2
import hashlib
import io
import lzma
import struct
import zipfile
from pathlib import Path

import httpx
import pytest

from ota_atlas.core.errors import ChecksumMismatchError, UnsupportedCapabilityError
from ota_atlas.payload.extractor import PayloadExtractor
from ota_atlas.payload.manifest import read_payload_manifest
from ota_atlas.payload.source import open_payload_from_local, open_payload_from_remote
from ota_atlas.infra.range_source import BytesSource


# ----------------------------------------------------------------- tiny proto encoder
def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _f_varint(field_no: int, value: int) -> bytes:
    return _varint((field_no << 3) | 0) + _varint(value)


def _f_bytes(field_no: int, value: bytes) -> bytes:
    return _varint((field_no << 3) | 2) + _varint(len(value)) + value


def _extent(start_block: int, num_blocks: int) -> bytes:
    return _f_varint(1, start_block) + _f_varint(2, num_blocks)


def _op(op_type: int, *, data_offset=0, data_length=0, extents=(), dst_length=0, sha256: bytes | None = None) -> bytes:
    out = _f_varint(1, op_type)
    if data_length:
        out += _f_varint(2, data_offset) + _f_varint(3, data_length)
    for start, num in extents:
        out += _f_bytes(6, _extent(start, num))
    if dst_length:
        out += _f_varint(7, dst_length)
    if sha256:
        out += _f_bytes(8, sha256)
    return out


def _partition(name: str, size: int, raw: bytes, ops: list[bytes]) -> bytes:
    info = _f_varint(1, size) + _f_bytes(2, hashlib.sha256(raw).digest())
    out = _f_bytes(1, name.encode()) + _f_bytes(7, info)
    for op in ops:
        out += _f_bytes(8, op)
    return out


def build_synthetic_package() -> tuple[bytes, dict[str, bytes]]:
    block = 4096
    blobs = bytearray()

    def add_blob(data: bytes) -> tuple[int, int]:
        offset = len(blobs)
        blobs.extend(data)
        return offset, len(data)

    # boot: REPLACE + ZERO + REPLACE_XZ
    block_a = b"A" * block
    block_c_raw = b"C" * block
    block_c_xz = lzma.compress(block_c_raw, format=lzma.FORMAT_XZ)
    off_a, len_a = add_blob(block_a)
    off_c, len_c = add_blob(block_c_xz)
    boot_raw = block_a + b"\x00" * block + block_c_raw
    boot_ops = [
        _op(0, data_offset=off_a, data_length=len_a, extents=[(0, 1)], dst_length=block, sha256=hashlib.sha256(block_a).digest()),
        _op(6, extents=[(1, 1)], dst_length=block),
        _op(8, data_offset=off_c, data_length=len_c, extents=[(2, 1)], dst_length=block, sha256=hashlib.sha256(block_c_xz).digest()),
    ]
    # init_boot: REPLACE_BZ
    block_d_raw = b"D" * block
    block_d_bz = bz2.compress(block_d_raw)
    off_d, len_d = add_blob(block_d_bz)
    init_boot_raw = block_d_raw
    init_ops = [_op(1, data_offset=off_d, data_length=len_d, extents=[(0, 1)], dst_length=block, sha256=hashlib.sha256(block_d_bz).digest())]
    # incremental partition (unsupported)
    delta_raw = b"X" * block
    delta_ops = [_op(4, extents=[(0, 1)], dst_length=block)]

    manifest = _f_varint(3, block) + _f_varint(12, 0)
    manifest += _f_bytes(13, _partition("boot", len(boot_raw), boot_raw, boot_ops))
    manifest += _f_bytes(13, _partition("init_boot", len(init_boot_raw), init_boot_raw, init_ops))
    manifest += _f_bytes(13, _partition("delta_only", len(delta_raw), delta_raw, delta_ops))

    header = b"CrAU" + struct.pack(">QQI", 2, len(manifest), 0)
    payload = header + manifest + bytes(blobs)
    return payload, {"boot": boot_raw, "init_boot": init_boot_raw}


def build_zip(payload: bytes, padding: int = 0) -> bytes:
    placeholder = "ota-property-files=payload.bin:{:012d}:{:012d}\n".format(0, 0)

    def write(meta_text: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("META-INF/com/android/metadata", meta_text)
            zf.writestr("payload.bin", payload)
            if padding:
                zf.writestr("pad.bin", b"\x00" * padding)
        return buf.getvalue()

    first = write(placeholder)
    with zipfile.ZipFile(io.BytesIO(first)) as zf:
        info = zf.getinfo("payload.bin")
        offset = info.header_offset + 30 + len("payload.bin".encode())
    return write(f"ota-property-files=payload.bin:{offset:012d}:{len(payload):012d}\n")


def test_parse_manifest_from_payload_bytes():
    payload, expected = build_synthetic_package()
    manifest = read_payload_manifest(BytesSource(payload))
    assert manifest.block_size == 4096
    names = [p.name for p in manifest.partitions]
    assert names == ["boot", "init_boot", "delta_only"]
    boot = manifest.partition("boot")
    assert boot is not None and boot.size == 12288 and boot.extractable
    assert boot.op_types == {"REPLACE": 1, "ZERO": 1, "REPLACE_XZ": 1}
    delta = manifest.partition("delta_only")
    assert delta is not None and not delta.extractable and delta.unsupported_ops == ["SOURCE_COPY"]


def test_local_extract_and_verify(tmp_path):
    payload, expected = build_synthetic_package()
    zip_path = tmp_path / "pkg.zip"
    zip_path.write_bytes(build_zip(payload))
    opened = open_payload_from_local(zip_path)
    try:
        infos = {i.name: i for i in opened.extractor.partitions()}
        assert infos["boot"].extractable and infos["init_boot"].extractable and not infos["delta_only"].extractable

        out = tmp_path / "out"
        boot_result = opened.extractor.extract("boot", out)
        assert boot_result.verified is True and not boot_result.skipped
        assert Path(boot_result.path).read_bytes() == expected["boot"]
        assert boot_result.sha256 == hashlib.sha256(expected["boot"]).hexdigest()

        init_result = opened.extractor.extract("init_boot", out)
        assert Path(init_result.path).read_bytes() == expected["init_boot"]
        assert not list(out.glob("*.part"))

        again = opened.extractor.extract("init_boot", out)
        assert again.skipped is True and again.verified is True

        with pytest.raises(UnsupportedCapabilityError):
            opened.extractor.extract("delta_only", out)
    finally:
        opened.close()


def test_extract_detects_corrupted_partition_hash(tmp_path):
    payload, _ = build_synthetic_package()
    # Flip a byte inside the first op's raw blob (after header + manifest).
    manifest = read_payload_manifest(BytesSource(payload))
    corrupted = bytearray(payload)
    corrupted[manifest.data_offset] ^= 0xFF
    zip_path = tmp_path / "bad.zip"
    zip_path.write_bytes(build_zip(bytes(corrupted)))
    opened = open_payload_from_local(zip_path)
    try:
        with pytest.raises(ChecksumMismatchError):
            opened.extractor.extract("boot", tmp_path / "out")
        assert not (tmp_path / "out" / "boot.img").exists()
    finally:
        opened.close()


def _range_client(data: bytes) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(data)), "accept-ranges": "bytes", "etag": "zip-etag"})
        rng = request.headers.get("range")
        if rng and rng.startswith("bytes="):
            a, b = rng[6:].split("-", 1)
            start = int(a)
            end = min(int(b), len(data) - 1) if b else len(data) - 1
            return httpx.Response(
                206,
                headers={"content-range": f"bytes {start}-{end}/{len(data)}", "content-length": str(end - start + 1)},
                content=data[start : end + 1],
            )
        return httpx.Response(200, content=data)

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_remote_extract_only_reads_needed_ranges(tmp_path):
    payload, expected = build_synthetic_package()
    zip_bytes = build_zip(payload, padding=2 * 1024 * 1024)
    requested: list[tuple[int, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(zip_bytes)), "accept-ranges": "bytes", "etag": "zip-etag"})
        rng = request.headers.get("range", "")
        a, b = rng[6:].split("-", 1)
        start = int(a)
        end = min(int(b) if b else len(zip_bytes) - 1, len(zip_bytes) - 1)
        requested.append((start, end))
        return httpx.Response(
            206,
            headers={"content-range": f"bytes {start}-{end}/{len(zip_bytes)}", "content-length": str(end - start + 1)},
            content=zip_bytes[start : end + 1],
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    opened = open_payload_from_remote(client, "https://gauss.example.allawnfs.com/pkg.zip")
    try:
        assert opened.source_mode == "remote"
        assert opened.meta["payload_source"] == "ota-property-files"
        out = tmp_path / "out"
        result = opened.extractor.extract("init_boot", out)
        assert Path(result.path).read_bytes() == expected["init_boot"]
        assert result.verified is True
        total_bytes_fetched = sum(end - start + 1 for start, end in requested)
        assert total_bytes_fetched < len(zip_bytes)  # far less than the whole zip
    finally:
        opened.close()
        client.close()
