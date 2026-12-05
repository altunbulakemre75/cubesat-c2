"""Mission definition files: schema, validation and loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.mission import DefinitionError, load_definition, load_directory, parse_definition

MINIMAL = """
schema_version = 1

[satellite]
id = "TRSAT1"
name = "Example CubeSat"
norad_id = 99999

[[downlink.frames]]
name = "beacon"
protocol = "ax25"
match = { src_callsign = "ta1sat" }

  [[downlink.frames.fields]]
  name = "battery_voltage_v"
  type = "u16be"
  offset = 0
  scale = 0.001
  unit = "V"
  role = "battery_voltage"
  limits = { crit_low = 3.3, warn_low = 3.5, warn_high = 4.25, crit_high = 4.3 }

  [[downlink.frames.fields]]
  name = "mode"
  type = "u8"
  offset = 2
  role = "mode"
  enum = { 0 = "beacon", 2 = "nominal", 4 = "safe" }
"""


# The beacon frame's match, with a discriminator byte at offset 3.
_DISC_MATCH = (
    'match = {{ src_callsign = "TA1SAT", '
    'discriminator = {{ offset = 3, type = "u8", value = {} }} }}'
)


def _with_field(field_toml: str) -> str:
    """MINIMAL plus one extra field appended to the beacon frame."""
    return MINIMAL + "\n  [[downlink.frames.fields]]\n" + field_toml


def _problems(text: str) -> list[str]:
    with pytest.raises(DefinitionError) as info:
        parse_definition(text)
    return info.value.problems


def _one_problem_containing(text: str, *needles: str) -> str:
    problems = _problems(text)
    matching = [p for p in problems if all(n in p for n in needles)]
    assert matching, f"no problem mentions {needles}: {problems}"
    return matching[0]


# ── Valid input ──────────────────────────────────────────────────────


def test_minimal_definition_parses() -> None:
    d = parse_definition(MINIMAL)
    assert d.satellite.id == "TRSAT1"
    assert d.satellite.norad_id == 99999
    (frame,) = d.downlink.frames
    assert frame.protocol == "ax25"
    assert frame.match.src_callsign == "TA1SAT"  # normalised to upper case
    battery, mode = frame.fields
    assert battery.scale == 0.001
    assert battery.limits is not None and battery.limits.crit_low == 3.3
    assert mode.enum == {0: "beacon", 2: "nominal", 4: "safe"}


def test_min_length_covers_the_last_field() -> None:
    frame = parse_definition(MINIMAL).downlink.frames[0]
    assert frame.min_length == 3  # u16 at 0 + u8 at 2


def test_enum_keys_may_be_hexadecimal() -> None:
    d = parse_definition(_with_field(
        'name = "status"\ntype = "u8"\noffset = 3\nenum = { 0x10 = "ok", 0xFF = "fault" }\n'
    ))
    assert d.downlink.frames[0].fields[-1].enum == {16: "ok", 255: "fault"}


def test_bit_field_parses_and_extends_min_length() -> None:
    d = parse_definition(_with_field(
        'name = "heater_on"\ntype = "bits"\noffset = 5\nbit_offset = 6\nbit_length = 3\n'
    ))
    frame = d.downlink.frames[0]
    # bits 6..8 of the byte at offset 5 span into byte 6.
    assert frame.min_length == 7


def test_ccsds_frame_uses_apid() -> None:
    d = parse_definition(MINIMAL.replace(
        'protocol = "ax25"\nmatch = { src_callsign = "ta1sat" }',
        'protocol = "ccsds"\nmatch = { apid = 100 }',
    ))
    assert d.downlink.frames[0].match.apid == 100


def test_frames_sharing_an_address_are_told_apart_by_discriminator() -> None:
    text = MINIMAL.replace(
        'match = { src_callsign = "ta1sat" }',
        _DISC_MATCH.format(1),
    ) + """
[[downlink.frames]]
name = "housekeeping"
protocol = "ax25"
match = { src_callsign = "TA1SAT", discriminator = { offset = 3, type = "u8", value = 2 } }

  [[downlink.frames.fields]]
  name = "temperature_obcs_c"
  type = "i16be"
  offset = 4
  scale = 0.01
  unit = "C"
"""
    d = parse_definition(text)
    assert [f.name for f in d.downlink.frames] == ["beacon", "housekeeping"]


def test_same_field_in_two_frames_is_allowed_when_consistent() -> None:
    text = MINIMAL.replace(
        'match = { src_callsign = "ta1sat" }',
        _DISC_MATCH.format(1),
    ) + """
[[downlink.frames]]
name = "housekeeping"
protocol = "ax25"
match = { src_callsign = "TA1SAT", discriminator = { offset = 3, type = "u8", value = 2 } }

  [[downlink.frames.fields]]
  name = "battery_voltage_v"
  type = "u16le"
  offset = 4
  scale = 0.01
  unit = "V"
  role = "battery_voltage"
"""
    parse_definition(text)  # different encoding, same quantity: fine


# ── Rejected input ───────────────────────────────────────────────────


def test_unknown_key_is_rejected_with_its_path() -> None:
    problem = _one_problem_containing(
        _with_field('name = "x"\ntype = "u8"\nofset = 3\n'), "ofset",
    )
    assert problem.startswith("downlink.frames[0].fields[2]")


def test_misspelled_key_suggests_the_right_one() -> None:
    problem = _one_problem_containing(
        _with_field('name = "x"\ntype = "u8"\nofset = 3\n'), "ofset",
    )
    assert "did you mean 'offset'" in problem


def test_invalid_satellite_id_is_explained_in_words() -> None:
    problem = _one_problem_containing(
        MINIMAL.replace('id = "TRSAT1"', 'id = "TR SAT1"'), "satellite.id",
    )
    assert "NATS" in problem and "^[" not in problem


def test_unknown_type_lists_the_valid_ones() -> None:
    problem = _one_problem_containing(
        _with_field('name = "x"\ntype = "u16"\noffset = 3\n'), "u16", "u16be",
    )
    assert "downlink.frames[0].fields[2].type" in problem


@pytest.mark.parametrize("header", ["", "schema_version = 2\n"])
def test_schema_version_must_be_1(header: str) -> None:
    text = header + MINIMAL.replace("schema_version = 1\n", "")
    _one_problem_containing(text, "schema_version")


def test_satellite_id_must_be_safe_in_nats_subjects() -> None:
    _one_problem_containing(MINIMAL.replace('id = "TRSAT1"', 'id = "TR.SAT1"'), "satellite.id")


@pytest.mark.parametrize("callsign", ["TOOLONG1", "TA-1", ""])
def test_callsign_must_be_one_to_six_letters_or_digits(callsign: str) -> None:
    text = MINIMAL.replace('src_callsign = "ta1sat"', f'src_callsign = "{callsign}"')
    _one_problem_containing(text, "src_callsign")


def test_ax25_frame_requires_a_callsign() -> None:
    text = MINIMAL.replace('match = { src_callsign = "ta1sat" }', "match = { }")
    _one_problem_containing(text, "downlink.frames[0]", "src_callsign")


def test_ccsds_frame_requires_an_apid_and_no_callsign() -> None:
    text = MINIMAL.replace('protocol = "ax25"', 'protocol = "ccsds"')
    problem = _one_problem_containing(text, "downlink.frames[0]", "apid")
    assert "src_callsign" in problem


def test_apid_is_eleven_bits() -> None:
    text = MINIMAL.replace(
        'protocol = "ax25"\nmatch = { src_callsign = "ta1sat" }',
        'protocol = "ccsds"\nmatch = { apid = 2048 }',
    )
    _one_problem_containing(text, "apid")


def test_bits_type_requires_bit_length() -> None:
    _one_problem_containing(
        _with_field('name = "x"\ntype = "bits"\noffset = 3\n'), "bit_length",
    )


def test_bit_settings_are_only_for_the_bits_type() -> None:
    _one_problem_containing(
        _with_field('name = "x"\ntype = "u8"\noffset = 3\nbit_length = 2\n'), "bit_length",
    )


def test_enum_needs_an_integer_type() -> None:
    _one_problem_containing(
        _with_field('name = "x"\ntype = "f32be"\noffset = 3\nenum = { 0 = "a" }\n'), "enum",
    )


def test_enum_cannot_be_scaled_or_limited() -> None:
    _one_problem_containing(
        _with_field('name = "x"\ntype = "u8"\noffset = 3\nscale = 2.0\nenum = { 0 = "a" }\n'),
        "enum",
    )
    _one_problem_containing(
        _with_field(
            'name = "x"\ntype = "u8"\noffset = 3\nenum = { 0 = "a" }\nlimits = { crit_high = 1 }\n'
        ),
        "limits",
    )


def test_enum_keys_must_be_integers() -> None:
    _one_problem_containing(
        _with_field('name = "x"\ntype = "u8"\noffset = 3\nenum = { on = "a" }\n'), "on",
    )


def test_scale_must_be_finite() -> None:
    _one_problem_containing(
        _with_field('name = "x"\ntype = "u8"\noffset = 3\nscale = inf\n'), "finite",
    )


@pytest.mark.parametrize(
    ("disc", "needle"),
    [
        ('{ offset = 0, type = "u8", value = 256 }', "256"),
        ('{ offset = 0, type = "f32be", value = 1 }', "discriminator type"),
    ],
)
def test_discriminator_must_be_a_fitting_integer(disc: str, needle: str) -> None:
    text = MINIMAL.replace(
        'match = { src_callsign = "ta1sat" }',
        f'match = {{ src_callsign = "TA1SAT", discriminator = {disc} }}',
    )
    _one_problem_containing(text, needle)


def test_zero_scale_is_rejected() -> None:
    _one_problem_containing(
        _with_field('name = "x"\ntype = "u8"\noffset = 3\nscale = 0.0\n'), "scale",
    )


def test_limits_must_be_ordered() -> None:
    _one_problem_containing(
        _with_field(
            'name = "x"\ntype = "u8"\noffset = 3\nlimits = { warn_low = 5, crit_low = 6 }\n'
        ),
        "limits",
    )


def test_field_names_are_unique_within_a_frame() -> None:
    _one_problem_containing(
        _with_field('name = "mode"\ntype = "u8"\noffset = 3\n'), "mode", "more than once",
    )


def test_frame_names_are_unique() -> None:
    text = MINIMAL + """
[[downlink.frames]]
name = "beacon"
protocol = "ccsds"
match = { apid = 5 }
  [[downlink.frames.fields]]
  name = "x"
  type = "u8"
  offset = 0
"""
    _one_problem_containing(text, "beacon", "more than once")


def test_frames_sharing_an_address_without_discriminator_are_ambiguous() -> None:
    text = MINIMAL + """
[[downlink.frames]]
name = "housekeeping"
protocol = "ax25"
match = { src_callsign = "TA1SAT" }
  [[downlink.frames.fields]]
  name = "x"
  type = "u8"
  offset = 0
"""
    _one_problem_containing(text, "TA1SAT", "discriminator")


def test_role_mode_requires_an_enum() -> None:
    text = MINIMAL.replace('enum = { 0 = "beacon", 2 = "nominal", 4 = "safe" }', "")
    _one_problem_containing(text, "mode", "enum")


def test_role_requires_the_matching_unit() -> None:
    text = MINIMAL.replace('unit = "V"', 'unit = "mV"')
    _one_problem_containing(text, "battery_voltage", "V")


def test_a_role_appears_once_per_frame() -> None:
    _one_problem_containing(
        _with_field(
            'name = "vbat2"\ntype = "u16be"\noffset = 3\nunit = "V"\nrole = "battery_voltage"\n'
        ),
        "battery_voltage", "more than once",
    )


def test_same_field_in_two_frames_must_agree_on_unit() -> None:
    text = MINIMAL.replace(
        'match = { src_callsign = "ta1sat" }', 'match = { src_callsign = "TA1SAT" }'
    ) + """
[[downlink.frames]]
name = "science"
protocol = "ccsds"
match = { apid = 7 }
  [[downlink.frames.fields]]
  name = "battery_voltage_v"
  type = "u16be"
  offset = 0
  unit = "mV"
"""
    _one_problem_containing(text, "battery_voltage_v", "unit")


def test_all_problems_are_reported_at_once() -> None:
    text = MINIMAL.replace('type = "u16be"', 'type = "u17"').replace(
        'id = "TRSAT1"', 'id = "bad id"'
    )
    problems = _problems(text)
    assert any("u17" in p for p in problems)
    assert any("satellite.id" in p for p in problems)


def test_toml_syntax_error_names_the_line() -> None:
    _one_problem_containing("schema_version = 1\n[satellite\n", "line 2")


# ── Files and directories ────────────────────────────────────────────


def test_load_definition_names_the_file_in_errors(tmp_path: Path) -> None:
    path = tmp_path / "broken.toml"
    path.write_text(MINIMAL.replace('type = "u16be"', 'type = "u17"'), encoding="utf-8")
    with pytest.raises(DefinitionError) as info:
        load_definition(path)
    assert "broken.toml" in str(info.value)
    assert any("u17" in p for p in info.value.problems)


def test_load_directory_reads_every_toml_file(tmp_path: Path) -> None:
    (tmp_path / "a.toml").write_text(MINIMAL, encoding="utf-8")
    (tmp_path / "b.toml").write_text(
        MINIMAL.replace("TRSAT1", "TRSAT2").replace("ta1sat", "TA2SAT"), encoding="utf-8"
    )
    (tmp_path / "notes.md").write_text("not a definition", encoding="utf-8")
    loaded = load_directory(tmp_path)
    assert sorted(loaded) == ["TRSAT1", "TRSAT2"]


def test_load_directory_rejects_two_files_for_one_satellite(tmp_path: Path) -> None:
    (tmp_path / "a.toml").write_text(MINIMAL, encoding="utf-8")
    (tmp_path / "b.toml").write_text(MINIMAL.replace("ta1sat", "TA2SAT"), encoding="utf-8")
    with pytest.raises(DefinitionError) as info:
        load_directory(tmp_path)
    (problem,) = [p for p in info.value.problems if "TRSAT1" in p]
    assert "a.toml" in problem and "b.toml" in problem


def test_load_directory_rejects_a_callsign_claimed_by_two_satellites(tmp_path: Path) -> None:
    (tmp_path / "a.toml").write_text(MINIMAL, encoding="utf-8")
    (tmp_path / "b.toml").write_text(MINIMAL.replace("TRSAT1", "TRSAT2"), encoding="utf-8")
    with pytest.raises(DefinitionError) as info:
        load_directory(tmp_path)
    assert any("TA1SAT" in p for p in info.value.problems)


def test_load_directory_allows_two_satellites_to_reuse_an_apid(tmp_path: Path) -> None:
    ccsds = MINIMAL.replace(
        'protocol = "ax25"\nmatch = { src_callsign = "ta1sat" }',
        'protocol = "ccsds"\nmatch = { apid = 100 }',
    )
    (tmp_path / "a.toml").write_text(ccsds, encoding="utf-8")
    (tmp_path / "b.toml").write_text(ccsds.replace("TRSAT1", "TRSAT2"), encoding="utf-8")
    assert sorted(load_directory(tmp_path)) == ["TRSAT1", "TRSAT2"]


def test_load_directory_collects_errors_from_every_file(tmp_path: Path) -> None:
    (tmp_path / "a.toml").write_text(MINIMAL.replace("u16be", "u17"), encoding="utf-8")
    (tmp_path / "b.toml").write_text("schema_version = [", encoding="utf-8")
    with pytest.raises(DefinitionError) as info:
        load_directory(tmp_path)
    text = "\n".join(info.value.problems)
    assert "a.toml" in text and "b.toml" in text


def test_load_directory_requires_a_directory(tmp_path: Path) -> None:
    with pytest.raises(DefinitionError):
        load_directory(tmp_path / "missing")
