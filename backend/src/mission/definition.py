"""
Mission definition schema.

One TOML file per satellite describes how its downlink frames are laid out,
so a team can add its satellite without changing code. See
docs/MISSION_DEFINITION.md for the file format.

Conventions:
  - Byte offsets count from the start of the frame's payload: the AX.25
    information field, or the CCSDS user data field.
  - Bit fields number bits from the most significant bit (bit 0 is the MSB
    of the byte at `offset`), as CCSDS documents do.
  - Engineering value = raw * scale + bias.

The models only describe and validate; decoder.py turns them into code.
"""

from __future__ import annotations

import math
import re
import struct
from collections import defaultdict
from collections.abc import Iterable
from itertools import pairwise
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

# type name → struct format; "bits" is handled separately.
STRUCT_FORMATS: dict[str, str] = {
    "u8": ">B", "i8": ">b",
    "u16be": ">H", "u16le": "<H", "i16be": ">h", "i16le": "<h",
    "u32be": ">I", "u32le": "<I", "i32be": ">i", "i32le": "<i",
    "u64be": ">Q", "u64le": "<Q", "i64be": ">q", "i64le": "<q",
    "f32be": ">f", "f32le": "<f", "f64be": ">d", "f64le": "<d",
}
BITS = "bits"
FIELD_TYPES: tuple[str, ...] = (*STRUCT_FORMATS, BITS)
FLOAT_TYPES = frozenset(t for t in STRUCT_FORMATS if t.startswith("f"))
INTEGER_TYPES = frozenset(t for t in FIELD_TYPES if t not in FLOAT_TYPES)

# Roles tie a field to a quantity the rest of the system understands (the
# policy engine reads "mode"; the others feed the core telemetry columns).
Role = Literal[
    "mode", "battery_voltage", "temperature_obc", "temperature_eps", "solar_power", "uptime",
]
ROLE_UNITS: dict[str, frozenset[str]] = {
    "battery_voltage": frozenset({"V"}),
    "temperature_obc": frozenset({"C", "°C"}),
    "temperature_eps": frozenset({"C", "°C"}),
    "solar_power": frozenset({"W"}),
    "uptime": frozenset({"s"}),
}

# Satellite IDs end up in NATS subjects (telemetry.canonical.<id>), where
# dots, spaces and wildcards would change the subject's meaning.
_SATELLITE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")


class _Model(BaseModel):
    # forbid: a typo such as `ofset` must be an error, not silently ignored.
    model_config = ConfigDict(extra="forbid", frozen=True)


def _check_name(v: str) -> str:
    if not _NAME.fullmatch(v):
        raise ValueError(
            f"{v!r} is not a valid name: use lowercase letters, digits and '_', "
            f"starting with a letter (max 64)"
        )
    return v


Name = Annotated[str, AfterValidator(_check_name)]


def _integer_range(type_: str) -> tuple[int, int]:
    size = struct.calcsize(STRUCT_FORMATS[type_])
    if type_.startswith("i"):
        return -(1 << (8 * size - 1)), (1 << (8 * size - 1)) - 1
    return 0, (1 << (8 * size)) - 1


class Limits(_Model):
    """Alarm thresholds in engineering units. Any subset may be given."""

    crit_low: float | None = None
    warn_low: float | None = None
    warn_high: float | None = None
    crit_high: float | None = None

    @model_validator(mode="after")
    def _ordered(self) -> Limits:
        given = [
            (name, value) for name, value in (
                ("crit_low", self.crit_low), ("warn_low", self.warn_low),
                ("warn_high", self.warn_high), ("crit_high", self.crit_high),
            ) if value is not None
        ]
        for (lo_name, lo), (hi_name, hi) in pairwise(given):
            if lo > hi:
                raise ValueError(
                    f"limits must satisfy crit_low <= warn_low <= warn_high <= crit_high; "
                    f"{lo_name} ({lo}) is above {hi_name} ({hi})"
                )
        return self


class Discriminator(_Model):
    """A value inside the payload that tells frames sharing an address apart."""

    offset: int = Field(..., ge=0)
    type: str
    value: int

    @field_validator("type")
    @classmethod
    def _integer_type(cls, v: str) -> str:
        if v not in STRUCT_FORMATS or v in FLOAT_TYPES:
            ints = ", ".join(t for t in STRUCT_FORMATS if t not in FLOAT_TYPES)
            raise ValueError(f"discriminator type must be one of: {ints}")
        return v

    @model_validator(mode="after")
    def _value_fits(self) -> Discriminator:
        lo, hi = _integer_range(self.type)
        if not lo <= self.value <= hi:
            raise ValueError(f"value {self.value} does not fit in {self.type} ({lo}..{hi})")
        return self

    @property
    def byte_end(self) -> int:
        return self.offset + struct.calcsize(STRUCT_FORMATS[self.type])


class FieldDefinition(_Model):
    name: Name
    type: str
    offset: int = Field(..., ge=0)
    bit_offset: int | None = Field(None, ge=0)
    bit_length: int | None = Field(None, ge=1, le=64)
    scale: float = 1.0
    bias: float = 0.0
    unit: str | None = Field(None, min_length=1, max_length=16)
    enum: dict[int, str] | None = None
    role: Role | None = None
    limits: Limits | None = None
    description: str | None = None

    @field_validator("type")
    @classmethod
    def _known_type(cls, v: str) -> str:
        if v not in FIELD_TYPES:
            raise ValueError(f"unknown type {v!r}; expected one of: {', '.join(FIELD_TYPES)}")
        return v

    @field_validator("scale", "bias")
    @classmethod
    def _finite(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("must be a finite number")
        return v

    @field_validator("scale")
    @classmethod
    def _nonzero_scale(cls, v: float) -> float:
        if v == 0:
            raise ValueError("scale cannot be 0")
        return v

    @field_validator("enum", mode="before")
    @classmethod
    def _enum_keys(cls, v: Any) -> Any:
        # TOML keys are strings; accept decimal ("4") and hex ("0x10") keys.
        if not isinstance(v, dict):
            return v
        out: dict[int, Any] = {}
        for key, label in v.items():
            try:
                out[int(str(key), 0)] = label
            except ValueError:
                raise ValueError(f"enum key {key!r} is not an integer") from None
        return out

    @model_validator(mode="after")
    def _consistent(self) -> FieldDefinition:
        if self.type == BITS:
            if self.bit_length is None:
                raise ValueError("type 'bits' needs bit_length (and optionally bit_offset)")
        elif self.bit_offset is not None or self.bit_length is not None:
            raise ValueError("bit_offset and bit_length are only valid for type 'bits'")

        if self.enum is not None:
            if self.type not in INTEGER_TYPES:
                raise ValueError("enum needs an integer type")
            if self.scale != 1.0 or self.bias != 0.0:
                raise ValueError("an enum field cannot have scale or bias")
            if self.limits is not None:
                raise ValueError("an enum field cannot have limits")
            if any(not label for label in self.enum.values()):
                raise ValueError("enum labels cannot be empty")

        if self.role == "mode":
            if self.enum is None:
                raise ValueError("role 'mode' needs an enum mapping values to mode names")
        elif self.role is not None:
            units = ROLE_UNITS[self.role]
            if self.unit not in units:
                raise ValueError(
                    f"role {self.role!r} needs unit {' or '.join(sorted(units))!r}, "
                    f"got {self.unit!r}"
                )
            if self.enum is not None:
                raise ValueError(f"role {self.role!r} cannot have an enum")
        return self

    @property
    def byte_end(self) -> int:
        """One past the last payload byte this field reads."""
        if self.type == BITS:
            assert self.bit_length is not None
            bits = (self.bit_offset or 0) + self.bit_length
            return self.offset + (bits + 7) // 8
        return self.offset + struct.calcsize(STRUCT_FORMATS[self.type])


class FrameMatch(_Model):
    """How an incoming frame is recognised: by AX.25 source callsign or CCSDS
    APID, plus an optional discriminator inside the payload."""

    src_callsign: str | None = None
    apid: int | None = Field(None, ge=0, le=2047)
    discriminator: Discriminator | None = None

    @field_validator("src_callsign")
    @classmethod
    def _callsign(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.upper()
        if not (1 <= len(v) <= 6 and v.isascii() and v.isalnum()):
            raise ValueError("an AX.25 callsign is 1-6 letters or digits (SSID not included)")
        return v


class FrameDefinition(_Model):
    name: Name
    protocol: Literal["ax25", "kiss", "ccsds"]
    match: FrameMatch
    fields: list[FieldDefinition] = Field(..., min_length=1)
    description: str | None = None

    @model_validator(mode="after")
    def _consistent(self) -> FrameDefinition:
        if self.protocol == "ccsds":
            issues = []
            if self.match.apid is None:
                issues.append("needs match.apid")
            if self.match.src_callsign is not None:
                issues.append("cannot use match.src_callsign")
            if issues:
                raise ValueError(f"a ccsds frame {' and '.join(issues)}")
        else:
            issues = []
            if self.match.src_callsign is None:
                issues.append("needs match.src_callsign")
            if self.match.apid is not None:
                issues.append("cannot use match.apid")
            if issues:
                raise ValueError(f"an {self.protocol} frame {' and '.join(issues)}")

        _reject_repeats("field", [f.name for f in self.fields], f"frame {self.name!r}")
        _reject_repeats(
            "role", [f.role for f in self.fields if f.role is not None], f"frame {self.name!r}",
        )
        return self

    @property
    def address(self) -> tuple[str, str | int]:
        """What the frame is addressed by, before any discriminator."""
        if self.protocol == "ccsds":
            assert self.match.apid is not None
            return ("apid", self.match.apid)
        assert self.match.src_callsign is not None
        return ("callsign", self.match.src_callsign)

    @property
    def min_length(self) -> int:
        """Shortest payload that holds every field (and the discriminator)."""
        ends = [f.byte_end for f in self.fields]
        if self.match.discriminator is not None:
            ends.append(self.match.discriminator.byte_end)
        return max(ends)


class SatelliteInfo(_Model):
    id: str
    name: str = ""
    norad_id: int | None = Field(None, ge=1)
    description: str | None = None

    @field_validator("id")
    @classmethod
    def _subject_safe(cls, v: str) -> str:
        if not _SATELLITE_ID.fullmatch(v):
            raise ValueError(
                f"{v!r} is not a valid satellite id: use letters, digits, '_' and '-', "
                f"starting with a letter or digit (max 64); no dots or spaces, because "
                f"the id becomes part of NATS subjects"
            )
        return v


class DownlinkDefinition(_Model):
    frames: list[FrameDefinition] = Field(..., min_length=1)


class MissionDefinition(_Model):
    schema_version: Literal[1]
    satellite: SatelliteInfo
    downlink: DownlinkDefinition

    @model_validator(mode="after")
    def _frames_consistent(self) -> MissionDefinition:
        frames = self.downlink.frames
        _reject_repeats("frame", [f.name for f in frames], "downlink.frames")

        by_address: dict[tuple[str, str | int], list[FrameDefinition]] = defaultdict(list)
        for frame in frames:
            by_address[frame.address].append(frame)
        for (kind, address), group in by_address.items():
            if len(group) < 2:
                continue
            names = " and ".join(repr(f.name) for f in group)
            discs = [f.match.discriminator for f in group]
            if any(d is None for d in discs) or len(set(discs)) < len(discs):
                raise ValueError(
                    f"frames {names} all match {kind} {address}; give each one a "
                    f"distinct match.discriminator"
                )

        # A field name is one telemetry series, whichever frame carries it.
        seen: dict[str, tuple[FieldDefinition, str]] = {}
        for frame in frames:
            for field in frame.fields:
                if field.name not in seen:
                    seen[field.name] = (field, frame.name)
                    continue
                first, first_frame = seen[field.name]
                if (first.unit, first.enum, first.role) != (field.unit, field.enum, field.role):
                    raise ValueError(
                        f"field {field.name!r} appears in frames {first_frame!r} and "
                        f"{frame.name!r} with a different unit, enum or role"
                    )
        return self


def _reject_repeats(kind: str, names: Iterable[str], where: str) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise ValueError(f"{kind} {name!r} appears more than once in {where}")
        seen.add(name)
