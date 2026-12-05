"""Binary payload decoding driven by a frame definition."""

from __future__ import annotations

import math
import struct

import pytest

from src.mission import FrameDecoder, FrameDefinition, parse_definition


def _frame(fields_toml: str, match: str = 'src_callsign = "TA1SAT"') -> FrameDefinition:
    text = f"""
schema_version = 1
[satellite]
id = "TRSAT1"
[[downlink.frames]]
name = "beacon"
protocol = "ax25"
match = {{ {match} }}
{fields_toml}
"""
    return parse_definition(text).downlink.frames[0]


def _field(name: str, type_: str, offset: int, extra: str = "") -> str:
    return (
        f'[[downlink.frames.fields]]\nname = "{name}"\ntype = "{type_}"\n'
        f"offset = {offset}\n{extra}\n"
    )


def _decode_one(type_: str, payload: bytes, extra: str = "") -> tuple[float, int | float]:
    decoded = FrameDecoder(_frame(_field("x", type_, 0, extra))).decode(payload)
    (value,) = decoded.values
    return value.value, value.raw


@pytest.mark.parametrize(
    ("type_", "fmt", "raw"),
    [
        ("u8", ">B", 200),
        ("i8", ">b", -100),
        ("u16be", ">H", 0xBEEF),
        ("u16le", "<H", 0xBEEF),
        ("i16be", ">h", -12345),
        ("i16le", "<h", -12345),
        ("u32be", ">I", 0xDEADBEEF),
        ("u32le", "<I", 0xDEADBEEF),
        ("i32be", ">i", -123456789),
        ("i32le", "<i", -123456789),
        ("u64be", ">Q", 2**40 + 7),
        ("u64le", "<Q", 2**40 + 7),
        ("i64be", ">q", -(2**40)),
        ("i64le", "<q", -(2**40)),
    ],
)
def test_integer_types_and_byte_order(type_: str, fmt: str, raw: int) -> None:
    value, got_raw = _decode_one(type_, struct.pack(fmt, raw))
    assert got_raw == raw
    assert value == float(raw)


@pytest.mark.parametrize(
    ("type_", "fmt"), [("f32be", ">f"), ("f32le", "<f"), ("f64be", ">d"), ("f64le", "<d")],
)
def test_float_types_and_byte_order(type_: str, fmt: str) -> None:
    value, _ = _decode_one(type_, struct.pack(fmt, -2.5))
    assert value == -2.5


def test_scale_and_bias_give_engineering_units() -> None:
    # 3712 mV with scale 0.001 → 3.712 V; temperature: raw * 0.5 - 40.
    frame = _frame(
        _field("vbat", "u16be", 0, 'scale = 0.001\nunit = "V"')
        + _field("temp", "u8", 2, 'scale = 0.5\nbias = -40.0\nunit = "C"')
    )
    vbat, temp = FrameDecoder(frame).decode(struct.pack(">HB", 3712, 130)).values
    assert vbat.raw == 3712 and vbat.value == pytest.approx(3.712) and vbat.unit == "V"
    assert temp.raw == 130 and temp.value == pytest.approx(25.0) and temp.unit == "C"


def test_enum_gives_label_and_keeps_numeric_value() -> None:
    frame = _frame(_field("mode", "u8", 0, 'enum = { 2 = "nominal", 4 = "safe" }'))
    decoded = FrameDecoder(frame).decode(bytes([4]))
    (mode,) = decoded.values
    assert (mode.raw, mode.value, mode.label) == (4, 4.0, "safe")
    assert decoded.warnings == ()


def test_unknown_enum_value_is_kept_and_reported() -> None:
    frame = _frame(_field("mode", "u8", 0, 'enum = { 2 = "nominal" }'))
    decoded = FrameDecoder(frame).decode(bytes([9]))
    (mode,) = decoded.values
    assert (mode.raw, mode.label) == (9, None)
    assert len(decoded.warnings) == 1 and "mode" in decoded.warnings[0]


@pytest.mark.parametrize(
    ("bit_offset", "bit_length", "expected"),
    [
        (0, 1, 1),        # MSB of byte 0
        (1, 1, 0),
        (0, 3, 0b101),
        (4, 4, 0b0011),   # low nibble of byte 0
        (7, 2, 0b11),     # last bit of byte 0 + first bit of byte 1
        (0, 16, 0xA380),
    ],
)
def test_bits_are_numbered_from_the_most_significant_bit(
    bit_offset: int, bit_length: int, expected: int,
) -> None:
    extra = f"bit_offset = {bit_offset}\nbit_length = {bit_length}"
    value, raw = _decode_one("bits", bytes([0b1010_0011, 0b1000_0000]), extra)
    assert raw == expected
    assert value == float(expected)


def test_bit_field_offset_starts_at_its_byte() -> None:
    frame = _frame(_field("flag", "bits", 1, "bit_offset = 0\nbit_length = 1"))
    (flag,) = FrameDecoder(frame).decode(bytes([0x00, 0x80])).values
    assert flag.raw == 1


def test_short_payload_is_rejected_with_the_needed_length() -> None:
    frame = _frame(_field("a", "u8", 0) + _field("b", "u32be", 1))
    decoder = FrameDecoder(frame)
    assert decoder.min_length == 5
    with pytest.raises(ValueError, match="5"):
        decoder.decode(bytes(4))


def test_trailing_bytes_are_ignored() -> None:
    frame = _frame(_field("a", "u8", 0))
    (a,) = FrameDecoder(frame).decode(bytes([7, 1, 2, 3])).values
    assert a.raw == 7


def test_non_finite_float_is_dropped_and_reported() -> None:
    frame = _frame(_field("a", "f32be", 0) + _field("b", "u8", 4))
    decoded = FrameDecoder(frame).decode(struct.pack(">fB", math.nan, 1))
    assert [v.name for v in decoded.values] == ["b"]
    assert len(decoded.warnings) == 1 and "a" in decoded.warnings[0]


def test_decoded_frame_names_its_frame() -> None:
    frame = _frame(_field("a", "u8", 0))
    assert FrameDecoder(frame).decode(bytes([1])).frame == "beacon"


def test_discriminator_selects_matching_payloads() -> None:
    frame = _frame(
        _field("a", "u8", 1),
        match='src_callsign = "TA1SAT", discriminator = { offset = 0, type = "u8", value = 2 }',
    )
    decoder = FrameDecoder(frame)
    assert decoder.min_length == 2
    assert decoder.matches(bytes([2, 9]))
    assert not decoder.matches(bytes([3, 9]))
    assert not decoder.matches(b"")  # too short to tell: not ours


def test_frame_without_discriminator_matches_any_payload() -> None:
    assert FrameDecoder(_frame(_field("a", "u8", 0))).matches(b"")
