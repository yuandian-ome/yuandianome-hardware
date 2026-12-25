"""Startup calibration for the closed-door distance baseline.

Pure coordination between a neutral distance source and the door state
machine. No camera or microphone dependency.
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median
import time

from .interfaces import DistanceSource


class CalibrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class BaselineCalibration:
    baseline_mm: float
    samples: int
    elapsed_s: float
    spread_mm: float
    invalid_samples: int


def calibrate_closed_baseline(distance: DistanceSource, samples: int = 20,
                              period_s: float = 0.1, timeout_s: float = 10.0,
                              read_timeout_s: float = 0.25,
                              sleep_fn=time.sleep, clock=time.monotonic) -> BaselineCalibration:
    """Measure the assumed-closed door at power-up and return its median.

    The device is intentionally not allowed to trigger any recording while it
    is calibrating. If enough valid samples cannot be collected before the
    timeout, calibration fails instead of guessing a wrong baseline.
    """
    if samples < 1:
        raise ValueError("samples must be >= 1")
    if period_s < 0 or timeout_s <= 0:
        raise ValueError("period_s must be >= 0 and timeout_s > 0")
    start = clock()
    next_tick = start
    valid: list[float] = []
    invalid = 0
    while len(valid) < samples:
        elapsed = clock() - start
        if elapsed >= timeout_s:
            break
        remaining = timeout_s - elapsed
        reading = distance.read(timeout_s=min(read_timeout_s, max(0.01, remaining)))
        if reading.valid and reading.distance_mm is not None:
            valid.append(float(reading.distance_mm))
        else:
            invalid += 1
        next_tick += period_s
        wait = next_tick - clock()
        if wait > 0:
            sleep_fn(wait)
    if len(valid) < samples:
        raise CalibrationError(
            "closed-door calibration got only %d/%d valid samples in %.1fs (invalid=%d)" %
            (len(valid), samples, clock() - start, invalid))
    baseline = float(median(valid))
    return BaselineCalibration(
        baseline_mm=baseline,
        samples=len(valid),
        elapsed_s=clock() - start,
        spread_mm=max(valid) - min(valid),
        invalid_samples=invalid,
    )
