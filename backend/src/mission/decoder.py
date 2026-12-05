"""
Decode a frame payload into engineering values, driven by a FrameDefinition.

A FrameDecoder is built once per frame definition (the struct formats and bit
masks are prepared up front) and is then stateless, so the ingestion hot path
can share one across concurrent frames.

One bad value does not cost the whole frame: an unknown enum value is kept
with no label, and a NaN/inf float is dropped; both are reported in
DecodedFrame.warnings. A payload too short for the definition is an error.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Callable
from dataclasses import dataclass

from src.mission.definition import (
    BITS,
    FLOAT_TYPES,
    STRUCT_FORMATS,
    FieldDefinition,
    FrameDefinition,
)


@dataclass(frozen=True, slots=True)
class DecodedValue:
    name: str
    raw: int | float
    value: float  # raw * scale + bias; for an enum, the raw value
    label: str | None  # enum label; None if not an enum or the value is unknown
    unit: str | None


@dataclass(frozen=True, slots=True)
class DecodedFrame:
    frame: str
    values: tuple[DecodedValue, ...]
    warnings: tuple[str, ...]


Reader = Callable[[bytes], int | float]


def _reader(field: FieldDefinition) -> Reader:
    if field.type == BITS:
        assert field.bit_length is not None
        first_bit = field.bit_offset or 0
        nbytes = (first_bit + field.bit_length + 7) // 8
        shift = nbytes * 8 - first_bit - field.bit_length
        mask = (1 << field.bit_length) - 1
        start, end = field.offset, field.offset + nbytes

        def read_bits(payload: bytes) -> int:
            return (int.from_bytes(payload[start:end], "big") >> shift) & mask

        return read_bits

    unpacker = struct.Struct(STRUCT_FORMATS[field.type])
    offset = field.offset

    def read(payload: bytes) -> int | float:
        value: int | float = unpacker.unpack_from(payload, offset)[0]
        return value

    return read


class FrameDecoder:
    def __init__(self, frame: FrameDefinition) -> None:
        self.frame = frame
        self.min_length = frame.min_length
        self._steps = [(f, _reader(f)) for f in frame.fields]
        disc = frame.match.discriminator
        self._discriminator = (
            None if disc is None
            else (struct.Struct(STRUCT_FORMATS[disc.type]), disc.offset, disc.value)
        )

    def matches(self, payload: bytes) -> bool:
        """True if the payload carries this frame's discriminator (always true
        without one). A payload too short to hold it is not ours."""
        if self._discriminator is None:
            return True
        unpacker, offset, expected = self._discriminator
        if len(payload) < offset + unpacker.size:
            return False
        found: int = unpacker.unpack_from(payload, offset)[0]
        return found == expected

    def decode(self, payload: bytes) -> DecodedFrame:
        if len(payload) < self.min_length:
            raise ValueError(
                f"frame {self.frame.name!r} needs at least {self.min_length} payload bytes, "
                f"got {len(payload)}"
            )
        values: list[DecodedValue] = []
        warnings: list[str] = []
        for field, read in self._steps:
            raw = read(payload)
            if field.type in FLOAT_TYPES and not math.isfinite(raw):
                warnings.append(f"{field.name}: non-finite value {raw} dropped")
                continue
            if field.enum is not None:
                assert isinstance(raw, int)
                label = field.enum.get(raw)
                if label is None:
                    warnings.append(f"{field.name}: value {raw} is not in its enum")
                values.append(DecodedValue(field.name, raw, float(raw), label, field.unit))
                continue
            value = raw * field.scale + field.bias
            values.append(DecodedValue(field.name, raw, float(value), None, field.unit))
        return DecodedFrame(self.frame.name, tuple(values), tuple(warnings))
