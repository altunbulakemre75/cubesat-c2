"""
AnomalyDetector flags sudden changes, not drift.

v0.1.1 compared each value with the mean of its last 60 values at 2σ/3σ. On
the bundled simulator that raised hundreds of alerts per hour on perfectly
normal data:
- temperatures drift;
- battery voltage and solar power follow the orbit;
- solar power sits at 0 W through eclipse;
- and at 1 Hz a 2σ threshold is crossed by ~5% of ordinary samples anyway.

The detector now scores the step from the previous sample against the
parameter's recent step noise. Trends and drift move in small, ordinary
steps; a fault that changes a value suddenly does not. A slow drift past a
safe value is FDIR's job (fixed limits in src/fdir/monitor.py).
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta

import pytest

from src.anomaly.detector import (
    CRITICAL_THRESHOLD,
    EMIT_COOLDOWN_S,
    MAX_STEP_GAP_S,
    MAX_TRACKED_KEYS,
    WARNING_THRESHOLD,
    AnomalyDetector,
    AnomalyEvent,
)

_T0 = datetime(2026, 1, 1, tzinfo=UTC)


class _Link:
    """One satellite's downlink: packets one second apart."""

    def __init__(self, det: AnomalyDetector | None = None, sat: str = "SAT1") -> None:
        self.det = det if det is not None else AnomalyDetector()
        self.sat = sat
        self.t = _T0

    def send(self, params: dict[str, float]) -> list[AnomalyEvent]:
        self.t += timedelta(seconds=1)
        return self.det.feed(self.sat, params, at=self.t)

    def series(self, param: str, values: Iterable[float]) -> list[AnomalyEvent]:
        events: list[AnomalyEvent] = []
        for v in values:
            events += self.send({param: v})
        return events

    def pause(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


def _noisy(seed: int, center: float, noise: float, n: int) -> list[float]:
    rng = random.Random(seed)
    return [center + rng.gauss(0, noise) for _ in range(n)]


def _walk(seed: int, start: float, step: float, n: int) -> list[float]:
    rng = random.Random(seed)
    values, v = [], start
    for _ in range(n):
        v += rng.gauss(0, step)
        values.append(v)
    return values


def _quiet(n: int, low: float = 20.0, high: float = 20.1) -> list[float]:
    """Steps of exactly ±0.1 (std 0.1), ending on `low`. n must be even."""
    return [high if i % 2 == 0 else low for i in range(n)]


def _simulator_like(seed: int, seconds: int) -> Iterator[dict[str, float]]:
    """Normal telemetry shaped like simulator/src/satellite.py."""
    rng = random.Random(seed)
    obcs, eps = 24.0, 20.0
    for s in range(seconds):
        phase = 2 * math.pi * s / 5400            # 90-minute orbit
        obcs += rng.gauss(0, 0.4)                 # thermal drift (random walk)
        eps += rng.gauss(0, 0.3)
        yield {
            "battery_voltage_v": round(3.9 + 0.15 * math.sin(phase) + rng.gauss(0, 0.01), 3),
            "temperature_obcs_c": round(obcs, 2),
            "temperature_eps_c": round(eps, 2),
            "solar_power_w": round(max(0.0, 5 * math.sin(phase) + rng.gauss(0, 0.1)), 3),
            "rssi_dbm": round(rng.uniform(-120, -80), 1),
        }


# ── Normal telemetry stays quiet ─────────────────────────────────────────────

@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_normal_orbit_raises_no_alerts(seed: int) -> None:
    # One orbit and a bit: charge/discharge, eclipse in and out, drifting
    # temperatures, RSSI spread over 40 dB. v0.1.1 raised 220-270 alerts
    # here. Noise tails still cross 5σ now and then: over 200 seeds, 86% of
    # orbits raised none and none raised more than two.
    link = _Link()
    events = [e for p in _simulator_like(seed, 6000) for e in link.send(p)]
    assert len(events) <= 2, events


def test_drifting_temperature_is_not_an_anomaly() -> None:
    link = _Link()
    assert link.series("temperature_obcs_c", _walk(11, 25.0, 0.4, 1800)) == []


def test_solar_power_coming_out_of_eclipse_is_not_an_anomaly() -> None:
    # 0 W exactly through eclipse (no step noise at all), then sunrise noise.
    link = _Link()
    eclipse = [0.0] * 600
    sunrise = [max(0.0, 0.002 * i + g) for i, g in enumerate(_noisy(12, 0.0, 0.1, 300))]
    assert link.series("solar_power_w", eclipse + sunrise) == []


# ── Sudden changes are flagged ───────────────────────────────────────────────

def test_safe_mode_battery_drop_is_critical() -> None:
    link = _Link()
    link.series("battery_voltage_v", _noisy(21, 3.9, 0.01, 60))
    events = link.send({"battery_voltage_v": 3.7})
    assert [e.severity for e in events] == ["critical"]


def test_sudden_step_in_a_drifting_temperature_is_critical() -> None:
    link = _Link()
    walk = _walk(22, 25.0, 0.4, 120)
    link.series("temperature_obcs_c", walk)
    events = link.send({"temperature_obcs_c": walk[-1] + 5.0})
    assert [e.severity for e in events] == ["critical"]


def test_failed_solar_panel_is_critical() -> None:
    link = _Link()
    link.series("solar_power_w", _noisy(23, 5.0, 0.1, 60))
    events = link.send({"solar_power_w": 0.0})
    assert [e.severity for e in events] == ["critical"]


@pytest.mark.parametrize("glitch", [0.0, 12.0])
def test_sensor_glitch_is_critical(glitch: float) -> None:
    link = _Link()
    link.series("battery_voltage_v", _noisy(24, 3.9, 0.01, 60))
    events = link.send({"battery_voltage_v": glitch})
    assert [e.severity for e in events] == ["critical"]


def test_moderate_step_is_a_warning() -> None:
    link = _Link()
    link.series("temperature_obcs_c", _quiet(60))                    # step std 0.1
    events = link.send({"temperature_obcs_c": 20.0 + 0.65})          # 6.5σ
    assert [e.severity for e in events] == ["warning"]
    assert WARNING_THRESHOLD <= events[0].z_score < CRITICAL_THRESHOLD


def test_event_fields() -> None:
    link = _Link(sat="CUBESAT2")
    link.series("battery_voltage_v", _noisy(25, 3.9, 0.01, 60))
    (event,) = link.send({"battery_voltage_v": 0.0})
    assert event.satellite_id == "CUBESAT2"
    assert event.parameter == "battery_voltage_v"
    assert event.value == 0.0
    assert event.z_score >= CRITICAL_THRESHOLD
    assert event.severity == "critical"
    assert event.detected_at.tzinfo is not None


def test_each_parameter_is_scored_on_its_own() -> None:
    link = _Link()
    rng = random.Random(26)
    for _ in range(60):
        link.send({
            "battery_voltage_v": 3.9 + rng.gauss(0, 0.01),
            "temperature_obcs_c": 25.0 + rng.gauss(0, 0.3),
            "solar_power_w": 2.5 + rng.gauss(0, 0.1),
        })
    events = link.send({
        "battery_voltage_v": 0.0, "temperature_obcs_c": 90.0, "solar_power_w": 2.5,
    })
    assert {e.parameter for e in events} == {"battery_voltage_v", "temperature_obcs_c"}


def test_satellites_are_scored_independently() -> None:
    det = AnomalyDetector()
    sat1, sat2 = _Link(det, "SAT1"), _Link(det, "SAT2")
    baseline = _noisy(27, 3.9, 0.01, 60)
    sat1.series("battery_voltage_v", baseline)
    sat2.series("battery_voltage_v", baseline)

    assert sat1.send({"battery_voltage_v": 0.0})
    assert sat2.send({"battery_voltage_v": baseline[-1]}) == []
    # SAT1's cooldown doesn't silence SAT2.
    assert [e.satellite_id for e in sat2.send({"battery_voltage_v": 0.0})] == ["SAT2"]


# ── One alert per event ──────────────────────────────────────────────────────

def test_lasting_shift_emits_one_alert() -> None:
    link = _Link()
    link.series("battery_voltage_v", _noisy(31, 3.9, 0.01, 60))
    events = link.series("battery_voltage_v", _noisy(32, 3.7, 0.01, 120))
    assert [e.severity for e in events] == ["critical"]


def test_glitch_and_return_emit_one_alert() -> None:
    link = _Link()
    baseline = _noisy(33, 3.9, 0.01, 60)
    link.series("battery_voltage_v", baseline)
    events = link.series("battery_voltage_v", [0.0, baseline[-1]])
    assert [e.severity for e in events] == ["critical"]


def test_warning_then_critical_escalates() -> None:
    link = _Link()
    link.series("temperature_obcs_c", _quiet(60))
    warning = link.send({"temperature_obcs_c": 20.65})               # +6.5σ
    critical = link.send({"temperature_obcs_c": 22.0})               # +1.35 more
    assert [e.severity for e in warning] == ["warning"]
    assert [e.severity for e in critical] == ["critical"]


def test_de_escalation_is_silent() -> None:
    link = _Link()
    link.series("temperature_obcs_c", _quiet(60))
    critical = link.send({"temperature_obcs_c": 22.0})
    then_warning = link.send({"temperature_obcs_c": 21.35})
    assert [e.severity for e in critical] == ["critical"]
    assert then_warning == []


def test_alternating_severities_stay_within_the_cooldown() -> None:
    # v0.1.1 remembered only the last severity emitted, so a value that
    # alternated between warning and critical re-emitted on every switch.
    link = _Link()
    events: list[AnomalyEvent] = []
    for jump in (0.65, 1.2, 0.65, 1.2):                              # 6.5σ, 12σ, ...
        events += link.series("temperature_obcs_c", _quiet(60))
        events += link.series("temperature_obcs_c", [20.0 + jump, 20.0])
    assert link.t - _T0 < timedelta(seconds=EMIT_COOLDOWN_S)
    assert [e.severity for e in events] == ["warning", "critical"]


def test_a_new_event_after_the_cooldown_alerts_again() -> None:
    link = _Link()
    link.series("temperature_obcs_c", _quiet(60))
    first = link.series("temperature_obcs_c", [22.0, 20.0])
    link.series("temperature_obcs_c", _quiet(int(EMIT_COOLDOWN_S)))
    second = link.series("temperature_obcs_c", [22.0, 20.0])
    assert [e.severity for e in first] == ["critical"]
    assert [e.severity for e in second] == ["critical"]


# ── The baseline survives glitches and adapts to real change ─────────────────

def test_a_glitch_does_not_blind_the_detector() -> None:
    link = _Link(AnomalyDetector(emit_cooldown_s=0.0))
    baseline = _noisy(41, 3.9, 0.01, 60)
    link.series("battery_voltage_v", baseline)
    link.series("battery_voltage_v", [0.0, baseline[-1]])            # glitch
    link.series("battery_voltage_v", _noisy(42, 3.9, 0.01, 10))
    events = link.send({"battery_voltage_v": 3.7})                   # safe mode drop
    assert [e.severity for e in events] == ["critical"]


def test_a_lasting_rise_in_noise_becomes_the_new_baseline() -> None:
    link = _Link(AnomalyDetector(emit_cooldown_s=0.0))
    link.series("battery_voltage_v", _noisy(43, 3.9, 0.01, 60))
    noisier = _noisy(44, 3.9, 0.1, 400)
    link.series("battery_voltage_v", noisier[:300])                 # alerts at first
    assert link.series("battery_voltage_v", noisier[300:]) == []


def test_flat_baseline_uses_the_parameter_noise_floor() -> None:
    # A perfectly steady reading has zero step noise; the floor (10 mV for
    # battery voltage) keeps an ordinary wiggle from scoring infinity.
    link = _Link()
    link.series("battery_voltage_v", [3.9] * 30)
    assert link.send({"battery_voltage_v": 3.939}) == []             # 3.9σ of the floor


# ── Gaps and bad values ──────────────────────────────────────────────────────

def test_samples_across_a_gap_are_not_compared() -> None:
    # The last sample of one pass and the first of the next are 90 minutes
    # apart; the temperature has moved, and that isn't a sudden change.
    link = _Link()
    link.series("temperature_obcs_c", _quiet(60))
    link.pause(MAX_STEP_GAP_S + 5400)
    assert link.send({"temperature_obcs_c": 35.0}) == []
    # The step baseline is kept, so the next pass is scored right away.
    assert [e.severity for e in link.send({"temperature_obcs_c": 40.0})] == ["critical"]


def test_no_alerts_before_a_baseline_exists() -> None:
    link = _Link()
    assert link.series("battery_voltage_v", [3.9] * 9 + [0.0]) == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_values_are_skipped(bad: float) -> None:
    link = _Link()
    baseline = _noisy(51, 3.9, 0.01, 60)
    link.series("battery_voltage_v", baseline)
    assert link.send({"battery_voltage_v": bad}) == []
    # The bad value didn't become the reference for the next step...
    assert link.send({"battery_voltage_v": baseline[-1]}) == []
    # ...and a real fault is still caught.
    assert [e.severity for e in link.send({"battery_voltage_v": 3.7})] == ["critical"]


def test_unknown_and_missing_parameters_are_ignored() -> None:
    det = AnomalyDetector()
    assert det.feed("SAT1", {}) == []
    assert det.feed("SAT1", {"some_unknown_field": 99999.0}) == []
    assert det.feed("SAT1", {"battery_voltage_v": None}) == []


def test_tracked_keys_are_capped() -> None:
    det = AnomalyDetector()
    for i in range(MAX_TRACKED_KEYS + 10):
        det.feed(f"SAT{i}", {"battery_voltage_v": 3.9})
    assert len(det._stats) == MAX_TRACKED_KEYS
