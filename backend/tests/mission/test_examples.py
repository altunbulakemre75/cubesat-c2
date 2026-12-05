"""The definitions shipped in missions/ must stay valid and decode what they
describe."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from src.mission import FrameDecoder, load_directory

MISSIONS_DIR = Path(__file__).resolve().parents[3] / "missions"

pytestmark = pytest.mark.skipif(
    not MISSIONS_DIR.is_dir(), reason="missions/ is not part of this checkout",
)


def test_every_shipped_definition_loads() -> None:
    assert "CUBESAT1" in load_directory(MISSIONS_DIR)


def test_cubesat1_beacon_decodes_to_engineering_units() -> None:
    frame = load_directory(MISSIONS_DIR)["CUBESAT1"].downlink.frames[0]
    payload = struct.pack(">IIHhhHB", 42, 3600, 3912, 2350, -1520, 4250, 2)

    decoded = FrameDecoder(frame).decode(payload)

    assert decoded.warnings == ()
    values = {v.name: v for v in decoded.values}
    assert values["frame_counter"].value == 42
    assert values["uptime_s"].value == 3600
    assert values["battery_voltage_v"].value == pytest.approx(3.912)
    assert values["temperature_obcs_c"].value == pytest.approx(23.5)
    assert values["temperature_eps_c"].value == pytest.approx(-15.2)
    assert values["solar_power_w"].value == pytest.approx(4.25)
    assert values["mode"].label == "nominal"
    assert FrameDecoder(frame).min_length == len(payload) == 17
