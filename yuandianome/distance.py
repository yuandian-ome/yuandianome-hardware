"""Public distance-sensor adapter. Camera/audio code must not import this."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from .interfaces import DistanceReading
from .sensors.i2c_bus import I2CBus
from .sensors.vl53l1x import DEFAULT_ADDRESS, VL53L1X, VL53L1XError

log = logging.getLogger(__name__)


class VL53L1XDistanceSource:
    """Owns one I2CBus + VL53L1X and exposes neutral DistanceReading values."""

    def __init__(self, bus_path: str = "/dev/i2c-2", address: int = DEFAULT_ADDRESS):
        self.bus_path = bus_path
        self.address = address
        self._bus: I2CBus | None = None
        self._driver: VL53L1X | None = None
        self._last_error: str | None = None
        self.mask_revision: int | None = None
        self._open_first_time()

    def _open_first_time(self) -> None:
        self._close_quietly()
        self._bus = I2CBus(self.bus_path)
        self._driver = VL53L1X(self._bus, self.address)
        self.mask_revision = self._driver.mask_revision
        self._last_error = None
        log.info("VL53L1X ready on %s addr=0x%02x mask_revision=0x%02x", self.bus_path, self.address,
                 self.mask_revision or 0)

    def _close_quietly(self) -> None:
        if self._driver is not None:
            try:
                self._driver.stop()
            except Exception:
                pass
        if self._bus is not None:
            try:
                self._bus.close()
            except Exception:
                pass
        self._driver = None
        self._bus = None

    def _recover(self) -> bool:
        """Re-open the sensor after an I/O exception, with a short backoff."""
        self._close_quietly()
        try:
            time.sleep(0.05)
            self._open_first_time()
            return True
        except Exception as exc:
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            log.warning("VL53L1X recovery failed: %s", self._last_error)
            return False

    def read(self, timeout_s: float = 0.25) -> DistanceReading:
        if self._driver is None:
            now = time.monotonic()
            if not self._recover():
                return DistanceReading(False, None, -1, now, self._last_error or "sensor unavailable")
        try:
            reading = self._driver.read(timeout_s=timeout_s)
            self._last_error = None
            return DistanceReading(reading.valid, reading.distance_mm, reading.raw_status, reading.at)
        except (OSError, VL53L1XError) as exc:
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            log.warning("VL53L1X read error: %s", self._last_error)
            self._recover()
            return DistanceReading(False, None, -1, time.monotonic(), self._last_error)
        except Exception as exc:
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            log.warning("VL53L1X unexpected read error: %s", self._last_error)
            self._recover()
            return DistanceReading(False, None, -1, time.monotonic(), self._last_error)

    def close(self) -> None:
        self._close_quietly()
