"""Built-in distance capability plugin: one or more VL53L1X sensors.

The common single-sensor form uses ``bus_path`` and ``address``.  For two
independent I²C buses use::

    "devices": [
        {"name": "left", "bus_path": "/dev/i2c-2", "address": 41},
        {"name": "right", "bus_path": "/dev/i2c-1", "address": 41}
    ]

All devices may keep the power-on address 0x29 because they are distinguished
by their bus path; no XSHUT wiring is needed.  Each sensor gets its own
closed-door baseline and the door detector uses whichever sensor currently
shows the largest increase above its own baseline (logical OR).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from statistics import median
import time

from ..distance import VL53L1XDistanceSource
from ..interfaces import DistanceReading, DistanceSensorSample
from .base import Plugin

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _DeviceSpec:
    name: str
    bus_path: str
    address: int


class VL53L1XPlugin(Plugin):
    plugin_id = "distance_vl53l1x"
    capability = "distance"

    def __init__(self, settings=None):
        super().__init__(settings)
        self.timeout_s = float(self.settings.get("timeout_s", 0.25))
        devices = self.settings.get("devices")
        if devices is None:
            devices = [{
                "name": "distance",
                "bus_path": self.settings.get("bus_path", "/dev/i2c-2"),
                "address": self.settings.get("address", 0x29),
            }]
        if not isinstance(devices, list) or not devices:
            raise ValueError("distance devices must be a non-empty list")

        specs: list[_DeviceSpec] = []
        names: set[str] = set()
        for index, item in enumerate(devices):
            if not isinstance(item, dict):
                raise ValueError("distance device %d must be an object" % index)
            name = str(item.get("name") or "sensor%d" % (index + 1)).strip()
            if not name or name in names:
                raise ValueError("distance device names must be unique and non-empty")
            names.add(name)
            bus_path = str(item.get("bus_path") or
                           self.settings.get("bus_path") or "/dev/i2c-2")
            address = int(item.get("address", self.settings.get("address", 0x29)))
            specs.append(_DeviceSpec(name, bus_path, address))
        self.devices = tuple(specs)
        self.sources: list[VL53L1XDistanceSource | None] = [None] * len(specs)
        self._open_errors: list[str | None] = [None] * len(specs)
        self._last_open_attempt = [-1e9] * len(specs)
        self._calibration_samples: list[list[float]] = [[] for _ in specs]
        self._baselines: tuple[float | None, ...] | None = None
        self.baseline_mm: float | None = None
        self._last_valid_mm: float | None = None
        self._last_valid_at: float | None = None

        # Open sensors independently: one absent/unplugged sensor must not stop
        # the remaining sensor from keeping the door recorder alive.
        for index in range(len(specs)):
            self._try_open(index)

    def _try_open(self, index: int):
        if self.sources[index] is not None:
            return self.sources[index]
        now = time.monotonic()
        if now - self._last_open_attempt[index] < 1.0:
            return None
        self._last_open_attempt[index] = now
        spec = self.devices[index]
        try:
            source = VL53L1XDistanceSource(spec.bus_path, spec.address)
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            if error != self._open_errors[index]:
                log.warning("distance sensor %s unavailable on %s addr=0x%02x: %s",
                            spec.name, spec.bus_path, spec.address, error)
            self._open_errors[index] = error
            return None
        self.sources[index] = source
        self._open_errors[index] = None
        log.info("distance sensor %s ready on %s addr=0x%02x",
                 spec.name, spec.bus_path, spec.address)
        return source

    def _read_each(self, timeout_s: float) -> list[DistanceReading]:
        readings: list[DistanceReading] = []
        for index in range(len(self.devices)):
            source = self._try_open(index)
            if source is None:
                readings.append(DistanceReading(
                    False, None, -1, time.monotonic(),
                    self._open_errors[index] or "sensor unavailable"))
                continue
            try:
                reading = source.read(timeout_s=timeout_s)
            except Exception as exc:  # defensive; the source normally catches these
                error = "%s: %s" % (type(exc).__name__, exc)
                log.warning("distance sensor %s read exception: %s",
                            self.devices[index].name, error)
                reading = DistanceReading(False, None, -1, time.monotonic(), error)
            readings.append(reading)
            if (self._baselines is None and reading.valid
                    and reading.distance_mm is not None
                    and len(self._calibration_samples[index]) < 10000):
                self._calibration_samples[index].append(float(reading.distance_mm))
        return readings

    def finalize_baseline(self, baseline_mm: float, calibrated: bool = True) -> None:
        """Freeze the closed-door baseline after the main calibration pass.

        The detector receives the same reference value as before.  For a
        multi-sensor setup each sensor remembers its own median closed-door
        distance, so the detector can compare deltas from different mounting
        positions fairly.
        """
        reference = float(baseline_mm)
        baselines: list[float | None] = []
        descriptions: list[str] = []
        for index, spec in enumerate(self.devices):
            samples = self._calibration_samples[index]
            if samples:
                own: float | None = float(median(samples))
            elif calibrated:
                # A sensor that was absent during startup must not be placed
                # into service later with an invented closed-door baseline.
                own = None
            else:
                own = reference
            baselines.append(own)
            if own is None:
                descriptions.append("%s=未校准(接线后重启服务)" % spec.name)
            else:
                descriptions.append("%s=%.1fmm (%d samples)" % (spec.name, own, len(samples)))
        self.baseline_mm = reference
        self._baselines = tuple(baselines)
        log.info("distance baselines: detector=%.1fmm; %s",
                 reference, ", ".join(descriptions))

    def read(self, timeout_s: float | None = None) -> DistanceReading:
        timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        readings = self._read_each(timeout)
        valid = [(index, reading) for index, reading in enumerate(readings)
                 if reading.valid and reading.distance_mm is not None]
        samples: list[DistanceSensorSample] = []
        for index, (spec, reading) in enumerate(zip(self.devices, readings)):
            samples.append(DistanceSensorSample(
                name=spec.name,
                bus_path=spec.bus_path,
                address=spec.address,
                valid=bool(reading.valid and reading.distance_mm is not None),
                distance_mm=reading.distance_mm,
                raw_status=reading.raw_status,
                error=reading.error,
                baseline_mm=None if self._baselines is None else self._baselines[index],
            ))

        usable = [(index, reading) for index, reading in valid
                  if self._baselines is None or self._baselines[index] is not None]
        if not usable:
            details = []
            for index, reading in enumerate(readings):
                if (reading.valid and self._baselines is not None
                        and self._baselines[index] is None):
                    error = "未参加启动校准；接好传感器后请重启服务"
                else:
                    error = (reading.error or
                             "invalid measurement status=%s" % reading.raw_status)
                details.append("%s: %s" % (self.devices[index].name, error))
            return DistanceReading(False, None, -1, time.monotonic(),
                                   "; ".join(details), tuple(samples))

        if self._baselines is None:
            # Called by the existing startup calibration before finalize_baseline:
            # expose the largest raw distance so a closed-door calibration still
            # sees one valid stream.  Single-sensor behaviour is unchanged.
            index, chosen = max(usable, key=lambda pair: float(pair[1].distance_mm))
            fused = float(chosen.distance_mm)
        else:
            index, chosen = max(
                usable,
                key=lambda pair: float(pair[1].distance_mm) - self._baselines[pair[0]],
            )
            fused = float(self.baseline_mm) + (
                float(chosen.distance_mm) - self._baselines[index])
        self._last_valid_mm = float(fused)
        self._last_valid_at = time.monotonic()
        return DistanceReading(
            True, fused, chosen.raw_status,
            max(reading.timestamp for _, reading in usable),
            None, tuple(samples),
        )

    def latest_distance_cm(self) -> int | None:
        """Latest valid fused distance in centimetres for heartbeat/self-check.

        Returns None when the sensor has not produced a fresh valid reading
        within the freshness window, so stale values are never reported.
        """
        if (self._last_valid_mm is None or self._last_valid_at is None
                or time.monotonic() - self._last_valid_at > 5.0):
            return None
        return int(round(self._last_valid_mm / 10.0))

    def close(self) -> None:
        for source in self.sources:
            if source is not None:
                source.close()

    def shutdown(self) -> None:
        self.close()


PLUGIN = VL53L1XPlugin
