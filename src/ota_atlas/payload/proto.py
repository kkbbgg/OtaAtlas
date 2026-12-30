"""Minimal protobuf wire-format decoder (no external dependency)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

WIRE_VARINT = 0
WIRE_FIXED64 = 1
WIRE_BYTES = 2
WIRE_FIXED32 = 5


class ProtoError(ValueError):
    pass


def read_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ProtoError("truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 70:
            raise ProtoError("varint too long")


def iter_fields(data: bytes) -> Iterator[tuple[int, int, Any]]:
    """Yield ``(field_number, wire_type, value)`` for a protobuf message."""
    pos = 0
    size = len(data)
    while pos < size:
        key, pos = read_varint(data, pos)
        field_no = key >> 3
        wire_type = key & 0x07
        if field_no == 0:
            raise ProtoError("invalid field number 0")
        if wire_type == WIRE_VARINT:
            value, pos = read_varint(data, pos)
        elif wire_type == WIRE_FIXED64:
            if pos + 8 > size:
                raise ProtoError("truncated fixed64")
            value = data[pos : pos + 8]
            pos += 8
        elif wire_type == WIRE_BYTES:
            length, pos = read_varint(data, pos)
            if pos + length > size:
                raise ProtoError("truncated length-delimited field")
            value = data[pos : pos + length]
            pos += length
        elif wire_type == WIRE_FIXED32:
            if pos + 4 > size:
                raise ProtoError("truncated fixed32")
            value = data[pos : pos + 4]
            pos += 4
        else:
            raise ProtoError(f"unsupported wire type {wire_type}")
        yield field_no, wire_type, value
