"""Pure door-state logic. No I/O, no sensor/camera/microphone imports."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum
from statistics import median
from typing import Any


class DoorState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    LATCHED = "latched"       # session stopped at max duration; wait for door to return


@dataclass(frozen=True)
class DoorEvent:
    kind: str                  # "opened" or "closed"
    at: float
    reason: str
    median_mm: float | None = None


class DoorStateMachine:
    """Hysteresis + median filter + dwell timer.

    Takes neutral objects with .valid, .distance_mm, .timestamp attributes.
    Feed at ~10 Hz. It is deliberately synchronous and side-effect free.
    """

    def __init__(self, baseline_mm: float = 14.0, open_delta_mm: float = 60.0,
                 close_delta_mm: float = 30.0, open_hold_s: float = 0.6,
                 close_hold_s: float = 1.2, window_samples: int = 5):
        if window_samples < 1:
            raise ValueError("window_samples must be >= 1")
        if close_delta_mm >= open_delta_mm:
            raise ValueError("close_delta_mm must be smaller than open_delta_mm for hysteresis")
        self.baseline_mm = float(baseline_mm)
        self.open_delta_mm = float(open_delta_mm)
        self.close_delta_mm = float(close_delta_mm)
        self.open_hold_s = float(open_hold_s)
        self.close_hold_s = float(close_hold_s)
        self.window_samples = int(window_samples)
        self.state = DoorState.CLOSED
        self.last_median_mm: float | None = None
        self.last_sample_at: float | None = None
        self._samples: deque[float] = deque(maxlen=self.window_samples)
        self._candidate: DoorState | None = None
        self._candidate_since = 0.0

    @property
    def open_candidate(self) -> bool:
        """True while a CLOSED door has a pending transition to OPEN."""
        return self.state is DoorState.CLOSED and self._candidate is DoorState.OPEN

    def _clear_candidate(self) -> None:
        self._candidate = None
        self._candidate_since = 0.0

    def _hold_for(self, target: DoorState) -> float:
        return self.open_hold_s if target is DoorState.OPEN else self.close_hold_s

    def update(self, reading: Any, now: float | None = None) -> DoorEvent | None:
        """Consume one distance reading. Returns only state-transition events."""
        at = float(reading.timestamp if now is None else now)
        self.last_sample_at = at
        if not bool(getattr(reading, "valid", False)) or getattr(reading, "distance_mm", None) is None:
            # Missing data must not be treated as a closed door. Break any
            # pending dwell and discard stale samples, but keep session state.
            self._samples.clear()
            self._clear_candidate()
            return None

        self._samples.append(float(reading.distance_mm))
        if len(self._samples) < self.window_samples:
            return None
        m = float(median(self._samples))
        self.last_median_mm = m

        if self.state is DoorState.CLOSED:
            target = DoorState.OPEN if m > self.baseline_mm + self.open_delta_mm else None
        elif self.state is DoorState.OPEN:
            target = DoorState.CLOSED if abs(m - self.baseline_mm) <= self.close_delta_mm else None
        else:  # LATCHED: only recover to CLOSED after the distance really returns
            target = DoorState.CLOSED if abs(m - self.baseline_mm) <= self.close_delta_mm else None

        if target is None:
            self._clear_candidate()
            return None
        if self._candidate is not target:
            self._candidate = target
            self._candidate_since = at
            return None
        if at - self._candidate_since < self._hold_for(target):
            return None

        old = self.state
        self.state = target
        self._clear_candidate()
        self._samples.clear()
        if old is DoorState.CLOSED and target is DoorState.OPEN:
            return DoorEvent("opened", at, "distance_increased", m)
        if old is DoorState.OPEN and target is DoorState.CLOSED:
            return DoorEvent("closed", at, "distance_returned", m)
        # LATCHED -> CLOSED is a re-arm, not a new close event.
        return None

    def force_end(self, now: float, reason: str = "max_duration") -> DoorEvent | None:
        """End an OPEN session externally (max duration or service shutdown)."""
        if self.state is not DoorState.OPEN:
            return None
        m = self.last_median_mm
        self.state = DoorState.LATCHED
        self._samples.clear()
        self._clear_candidate()
        return DoorEvent("closed", float(now), reason, m)
