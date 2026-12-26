"""Neutral contracts shared by the YuandianomeController and hardware adapters.

The three hardware areas never import one another:
  * distance.py / sensors/vl53l1x.py  -> distance samples
  * camera.py                         -> video.ts
  * microphone.py                     -> audio.pcm
Only session.py combines their outputs.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class DistanceReading:
    valid: bool
    distance_mm: float | None
    raw_status: int
    timestamp: float
    error: str | None = None
    sensors: tuple["DistanceSensorSample", ...] = ()


@dataclass(frozen=True)
class DistanceSensorSample:
    """One VL53L1X reading inside an aggregated distance reading.

    ``DistanceReading.distance_mm`` is the value the door state machine
    consumes.  The per-sensor fields are optional diagnostics used when more
    than one sensor is attached on independent I²C buses.
    """

    name: str
    bus_path: str
    address: int
    valid: bool
    distance_mm: float | None
    raw_status: int
    error: str | None = None
    baseline_mm: float | None = None


class DistanceSource(Protocol):
    def read(self, timeout_s: float = 0.25) -> DistanceReading: ...
    def close(self) -> None: ...


class CameraRecorder(Protocol):
    def start(self, work_dir: Path) -> None: ...
    def stop(self) -> Path | None: ...
    def abort(self) -> None: ...


class MicrophoneRecorder(Protocol):
    def start(self, work_dir: Path) -> None: ...
    def stop(self) -> Path | None: ...
    def abort(self) -> None: ...


@dataclass(frozen=True)
class FinalizeResult:
    path: Path | None
    video_path: Path | None
    audio_path: Path | None
    error: str | None = None
    duration_s: float | None = None
