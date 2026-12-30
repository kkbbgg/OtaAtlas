"""Android A/B OTA payload (CrAU) header + manifest parsing.

Field numbers follow AOSP ``update_metadata.proto`` (DeltaArchiveManifest,
PartitionUpdate, InstallOperation, PartitionInfo, Extent). Only full-payload
operations are supported: REPLACE, REPLACE_BZ, REPLACE_XZ, ZERO.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from ..core.errors import DownloadError, UnsupportedCapabilityError
from ..infra.range_source import RangeSource
from .proto import ProtoError, iter_fields

PAYLOAD_MAGIC = b"CrAU"
MAX_MANIFEST_SIZE = 64 * 1024 * 1024

OP_TYPES: dict[int, str] = {
    0: "REPLACE",
    1: "REPLACE_BZ",
    2: "MOVE",
    3: "BSDIFF",
    4: "SOURCE_COPY",
    5: "SOURCE_BSDIFF",
    6: "ZERO",
    7: "DISCARD",
    8: "REPLACE_XZ",
    9: "PUFFDIFF",
    10: "BROTLI_BSDIFF",
    11: "ZUCCHINI",
    12: "LZ4DIFF_BSDIFF",
    13: "LZ4DIFF_PUFFDIFF",
    14: "ZSTD",
}
SUPPORTED_OPS = frozenset({0, 1, 6, 8})


@dataclass(frozen=True)
class Extent:
    start_block: int
    num_blocks: int


@dataclass
class InstallOperation:
    op_type: int
    data_offset: int = 0
    data_length: int = 0
    dst_extents: list[Extent] = field(default_factory=list)
    dst_length: int = 0
    data_sha256: bytes | None = None
    legacy_dst_offset: int | None = None

    @property
    def type_name(self) -> str:
        return OP_TYPES.get(self.op_type, f"UNKNOWN_{self.op_type}")


@dataclass
class PartitionUpdate:
    name: str
    size: int = 0
    sha256: bytes | None = None
    operations: list[InstallOperation] = field(default_factory=list)
    version: str | None = None

    @property
    def op_types(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for op in self.operations:
            counts[op.type_name] = counts.get(op.type_name, 0) + 1
        return counts

    @property
    def unsupported_ops(self) -> list[str]:
        return sorted({op.type_name for op in self.operations if op.op_type not in SUPPORTED_OPS})

    @property
    def extractable(self) -> bool:
        return not self.unsupported_ops


@dataclass
class PayloadManifest:
    block_size: int
    partitions: list[PartitionUpdate]
    minor_version: int = 0
    manifest_size: int = 0
    metadata_signature_size: int = 0
    data_offset: int = 0

    def partition(self, name: str) -> PartitionUpdate | None:
        target = name.strip().lower()
        for part in self.partitions:
            if part.name.lower() == target:
                return part
        return None


def _parse_extent(data: bytes) -> Extent:
    start_block = 0
    num_blocks = 0
    for field_no, wire_type, value in iter_fields(data):
        if wire_type != 0:
            continue
        if field_no == 1:
            start_block = value
        elif field_no == 2:
            num_blocks = value
    return Extent(start_block=start_block, num_blocks=num_blocks)


def _parse_operation(data: bytes) -> InstallOperation:
    op = InstallOperation(op_type=-1)
    for field_no, wire_type, value in iter_fields(data):
        if field_no == 1 and wire_type == 0:
            op.op_type = value
        elif field_no == 2 and wire_type == 0:
            op.data_offset = value
        elif field_no == 3 and wire_type == 0:
            op.data_length = value
        elif field_no == 6 and wire_type == 2:
            op.dst_extents.append(_parse_extent(value))
        elif field_no == 7 and wire_type == 0:
            op.dst_length = value
        elif field_no == 8 and wire_type == 2:
            op.data_sha256 = value or None
        # Legacy payloads (major version 1) used dst_offset/dst_length at 9/10.
        elif field_no == 9 and wire_type == 0 and op.legacy_dst_offset is None:
            op.legacy_dst_offset = value
        elif field_no == 10 and wire_type == 0 and op.dst_length == 0:
            op.dst_length = value
    if op.op_type < 0:
        raise ProtoError("InstallOperation without type")
    return op


def _parse_partition(data: bytes) -> PartitionUpdate:
    name = ""
    size = 0
    sha256: bytes | None = None
    operations: list[InstallOperation] = []
    version: str | None = None
    for field_no, wire_type, value in iter_fields(data):
        if field_no == 1 and wire_type == 2:
            name = value.decode("utf-8", "replace")
        elif field_no == 7 and wire_type == 2:
            for sub_no, sub_wire, sub_val in iter_fields(value):
                if sub_no == 1 and sub_wire == 0:
                    size = sub_val
                elif sub_no == 2 and sub_wire == 2:
                    sha256 = sub_val or None
        elif field_no == 8 and wire_type == 2:
            operations.append(_parse_operation(value))
        elif field_no == 17 and wire_type == 2:
            version = value.decode("utf-8", "replace")
    return PartitionUpdate(name=name, size=size, sha256=sha256, operations=operations, version=version)


def parse_manifest(data: bytes) -> tuple[int, list[PartitionUpdate], int]:
    """Return ``(block_size, partitions, minor_version)``."""
    block_size = 4096
    minor_version = 0
    partitions: list[PartitionUpdate] = []
    for field_no, wire_type, value in iter_fields(data):
        if field_no == 3 and wire_type == 0:
            block_size = value or 4096
        elif field_no == 12 and wire_type == 0:
            minor_version = value
        elif field_no == 13 and wire_type == 2:
            partitions.append(_parse_partition(value))
    if not partitions:
        raise DownloadError("payload manifest 中没有任何分区")
    return block_size, partitions, minor_version


def read_payload_manifest(source: RangeSource) -> PayloadManifest:
    if source.size < 24:
        raise DownloadError("payload.bin 过小，不是有效的 CrAU payload")
    header = source.read(0, 24)
    if header[:4] != PAYLOAD_MAGIC:
        raise DownloadError("payload.bin 缺少 CrAU 魔数，不是有效的 A/B OTA payload")
    version, manifest_size = struct.unpack(">QQ", header[4:20])
    if version != 2:
        raise UnsupportedCapabilityError(
            f"不支持的 payload 主版本：{version}",
            hint="仅支持现代 A/B 全量包（payload major version 2）。",
        )
    metadata_signature_size = struct.unpack(">I", header[20:24])[0]
    if manifest_size <= 0 or manifest_size > MAX_MANIFEST_SIZE:
        raise DownloadError(f"payload manifest 大小异常：{manifest_size}")
    manifest_bytes = source.read(24, manifest_size)
    try:
        block_size, partitions, minor_version = parse_manifest(manifest_bytes)
    except ProtoError as exc:
        raise DownloadError(f"payload manifest 解析失败：{exc}") from exc
    data_offset = 24 + manifest_size + metadata_signature_size
    if data_offset > source.size:
        raise DownloadError("payload 数据区偏移超出文件大小")
    return PayloadManifest(
        block_size=block_size,
        partitions=partitions,
        minor_version=minor_version,
        manifest_size=manifest_size,
        metadata_signature_size=metadata_signature_size,
        data_offset=data_offset,
    )
