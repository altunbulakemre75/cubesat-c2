"""
Statistical anomaly detector: flags sudden changes. No ML.

Each tracked parameter keeps the steps between its recent consecutive
samples, and a new step is scored against them:

    z = |step - mean(steps)| / max(std(steps), MIN_STEP_STD[parameter])

Scoring steps rather than levels is what keeps normal telemetry quiet. Orbit
trends (battery charge, solar power) and thermal drift move in small,
ordinary steps, while comparing levels with a rolling mean flags them all
the time. A fault that changes a value suddenly stands out: a safe-mode
battery drop, a failed solar panel, a sensor glitch. A slow drift past a
safe value is FDIR's job (fixed limits in src/fdir/monitor.py).

At 1 Hz even a 3σ threshold is crossed by ordinary Gaussian noise about ten
times an hour per parameter, so the thresholds are 5σ and 8σ.
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

WINDOW_SIZE = 60          # recent steps kept per parameter
MIN_BASELINE_STEPS = 10   # steps needed before a new one is scored
WARNING_THRESHOLD = 5.0   # z-score for warning
CRITICAL_THRESHOLD = 8.0  # z-score for critical
# Hysteresis: an active anomaly is cleared once z drops below this. Lower
# than WARNING_THRESHOLD so a parameter trembling around the threshold
# doesn't bounce in and out of the alert panel.
RECOVERY_THRESHOLD = 4.0
# The same severity isn't emitted twice for a parameter within this window,
# even if the value recovers in between. Measured in telemetry time when
# packets carry a timestamp.
EMIT_COOLDOWN_S = 300.0   # 5 minutes
# Samples further apart than this aren't compared: the last sample of one
# pass and the first of the next are minutes apart, and the value has moved.
MAX_STEP_GAP_S = 300.0
MAX_TRACKED_KEYS = 1000   # LRU cap: max (satellite, parameter) pairs tracked

# The smallest step noise we believe in, roughly the sensor resolution. A flat
# or clamped signal (a steady reading, solar power through eclipse) has no
# step noise at all; without a floor its first ordinary wiggle would score
# as infinitely unlikely.
MIN_STEP_STD: dict[str, float] = {
    "battery_voltage_v": 0.01,    # V
    "temperature_obcs_c": 0.1,    # °C
    "temperature_eps_c": 0.1,     # °C
    "solar_power_w": 0.1,         # W
    "rssi_dbm": 1.0,              # dB
}

_SEVERITY_RANK = {None: 0, "warning": 1, "critical": 2}


@dataclass
class AnomalyEvent:
    satellite_id: str
    parameter: str
    value: float
    z_score: float
    severity: str        # "warning" | "critical"
    detected_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class ParameterStats:
    """The recent sample-to-sample steps of one parameter."""

    def __init__(self, min_std: float, maxlen: int = WINDOW_SIZE) -> None:
        self._steps: deque[float] = deque(maxlen=maxlen)
        self._min_std = min_std
        self._last: tuple[float, float | None] | None = None   # (value, timestamp)

    def push(self, value: float, at: float | None = None) -> float | None:
        """Add a sample taken at `at` (seconds). Return the z-score of its
        step, or None while there is nothing to compare it with."""
        if not math.isfinite(value):
            # A decoding error, not a reading. Skipping it keeps the last good
            # value as the reference for the next step.
            return None
        last, self._last = self._last, (value, at)
        if last is None or _is_gap(last[1], at):
            return None

        step = value - last[0]
        if len(self._steps) < MIN_BASELINE_STEPS:
            self._steps.append(step)
            return None

        n = len(self._steps)
        mean = sum(self._steps) / n
        std = math.sqrt(sum((s - mean) ** 2 for s in self._steps) / n)
        std = max(std, self._min_std)
        z = abs(step - mean) / std
        # An alerting step joins the baseline clipped to the warning bound: a
        # single glitch can't inflate the noise estimate enough to hide the
        # next minute's faults, but a lasting rise in noise is still absorbed.
        bound = WARNING_THRESHOLD * std
        self._steps.append(mean + max(-bound, min(bound, step - mean)))
        return z


def _is_gap(previous: float | None, at: float | None) -> bool:
    if previous is None or at is None:
        return False
    return at < previous or at - previous > MAX_STEP_GAP_S


class AnomalyDetector:
    """
    One detector instance per process. Call feed() for each telemetry packet.
    Thread-safe within a single asyncio event loop.
    """

    _TRACKED_PARAMS = tuple(MIN_STEP_STD)

    def __init__(self, emit_cooldown_s: float = EMIT_COOLDOWN_S) -> None:
        # LRU-ordered dict so oldest-seen keys drop when MAX_TRACKED_KEYS exceeded.
        # key: (satellite_id, parameter) → ParameterStats
        self._stats: OrderedDict[tuple[str, str], ParameterStats] = OrderedDict()
        # Active anomaly severity per (sat, param). A step that stays in the
        # same band (e.g. a glitch and the step back from it) emits once.
        self._active: dict[tuple[str, str], str] = {}
        # Last emit time per (sat, param, severity). Keyed by severity so a
        # value alternating between warning and critical can't re-emit on
        # every switch; kept through recovery so a flapping value is
        # debounced too.
        self._last_emit: dict[tuple[str, str, str], float] = {}
        # Configurable so tests can disable it.
        self._cooldown = emit_cooldown_s

    def feed(
        self,
        satellite_id: str,
        params: Mapping[str, float | None],
        at: datetime | None = None,
    ) -> list[AnomalyEvent]:
        """
        Feed one telemetry packet and return the anomalies it raises.

        `at` is the packet's timestamp. With it, samples across a gap aren't
        compared and the cooldown runs in telemetry time, so a replayed pass
        is judged as it happened. Pass it consistently for a satellite.
        """
        ts = at.timestamp() if at is not None else None
        now = ts if ts is not None else time.monotonic()
        events: list[AnomalyEvent] = []

        for param in self._TRACKED_PARAMS:
            value = params.get(param)
            if value is None:
                continue

            key = (satellite_id, param)
            stats = self._stats.get(key)
            if stats is None:
                stats = self._stats[key] = ParameterStats(MIN_STEP_STD[param])
                while len(self._stats) > MAX_TRACKED_KEYS:
                    self._forget(next(iter(self._stats)))
            else:
                self._stats.move_to_end(key)  # bump freshness

            z = stats.push(value, ts)
            if z is None:
                continue

            # Recovery: clear active state once we drop comfortably back into
            # the noise floor, so the next true excursion fires a fresh event.
            if z < RECOVERY_THRESHOLD:
                self._active.pop(key, None)
                continue

            if z >= CRITICAL_THRESHOLD:
                band = "critical"
            elif z >= WARNING_THRESHOLD:
                band = "warning"
            else:
                # Between RECOVERY_THRESHOLD and WARNING_THRESHOLD: no emit,
                # but also don't clear the active state — hysteresis band.
                continue

            band_rank = _SEVERITY_RANK[band]
            active_rank = _SEVERITY_RANK[self._active.get(key)]
            last = self._last_emit.get((satellite_id, param, band))
            in_cooldown = last is not None and (now - last) < self._cooldown

            if band_rank > active_rank:
                # Escalation: None→warning, None→critical, warning→critical.
                self._active[key] = band
            elif band_rank < active_rank:
                continue   # de-escalation: stay silent, keep active
            if in_cooldown:
                continue

            events.append(AnomalyEvent(
                satellite_id=satellite_id,
                parameter=param,
                value=round(value, 4),
                z_score=round(z, 3),
                severity=band,
            ))
            self._last_emit[(satellite_id, param, band)] = now

        return events

    def _forget(self, key: tuple[str, str]) -> None:
        self._stats.pop(key, None)
        self._active.pop(key, None)
        for band in ("warning", "critical"):
            self._last_emit.pop((*key, band), None)
