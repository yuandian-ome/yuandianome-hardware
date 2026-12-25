"""Built-in distance capability plugin: VL53L1X over Linux i2c-dev."""

from __future__ import annotations

from ..distance import VL53L1XDistanceSource
from .base import Plugin


class VL53L1XPlugin(Plugin):
    plugin_id = "distance_vl53l1x"
    capability = "distance"

    def __init__(self, settings=None):
        super().__init__(settings)
        self.timeout_s = float(self.settings.get("timeout_s", 0.25))
        self.bus_path = str(self.settings.get("bus_path", "/dev/i2c-2"))
        self.address = int(self.settings.get("address", 0x29))
        self.source = VL53L1XDistanceSource(self.bus_path, self.address)

    def read(self, timeout_s: float | None = None):
        return self.source.read(timeout_s=self.timeout_s if timeout_s is None else timeout_s)

    def close(self) -> None:
        self.source.close()

    def shutdown(self) -> None:
        self.close()


PLUGIN = VL53L1XPlugin
