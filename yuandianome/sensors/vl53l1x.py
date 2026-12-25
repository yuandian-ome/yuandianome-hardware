"""VL53L1X user-space driver for Linux i2c-dev.

The compact default configuration sequence is adapted from the MIT-licensed
VL53L1X MicroPython library:
https://github.com/Midnight-Owl-1/VL53L1X-for-Micropython
The I2C transport is our Linux i2c-dev implementation (smbus2 is not needed).

VL53L1X uses 16-bit register addresses. Model ID at 0x010F reads EA CC 10
(EA = model, CC = module type, 10 = mask revision for our module).
"""

from __future__ import annotations

from dataclasses import dataclass
import time

from .i2c_bus import I2CBus

DEFAULT_ADDRESS = 0x29
REG_MODEL_ID = 0x010F
REG_SYSTEM_INTERRUPT_CLEAR = 0x0086
REG_SYSTEM_MODE_START = 0x0087
REG_RESULT_RANGE_STATUS = 0x0089
REG_RESULT_RANGE_MM = 0x0096
REG_FIRMWARE_STATUS = 0x00E5

# VL53L1X default configuration for registers 0x2D..0x87 (91 bytes).
# Source: ST VL53L1X ULD defaults, as published in the library credited above.
DEFAULT_CONFIG = bytes([
    0x00, 0x00, 0x00, 0x01, 0x02, 0x00, 0x02, 0x08, 0x00, 0x08, 0x10, 0x01,
    0x01, 0x00, 0x00, 0x00, 0x00, 0xFF, 0x00, 0x0F, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x20, 0x0B, 0x00, 0x00, 0x02, 0x0A, 0x21, 0x00, 0x00, 0x05, 0x00,
    0x00, 0x00, 0x00, 0xC8, 0x00, 0x00, 0x38, 0xFF, 0x01, 0x00, 0x08, 0x00,
    0x00, 0x01, 0xCC, 0x0F, 0x01, 0xF1, 0x0D, 0x01, 0x68, 0x00, 0x80, 0x08,
    0xB8, 0x00, 0x00, 0x00, 0x00, 0x0F, 0x89, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x01, 0x0F, 0x0D, 0x0E, 0x0E, 0x00, 0x00, 0x02, 0xC7, 0xFF,
    0x9B, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00,
])


class VL53L1XError(RuntimeError):
    pass


@dataclass(frozen=True)
class RangeReading:
    valid: bool
    distance_mm: int | None
    raw_status: int
    at: float


class VL53L1X:
    """One VL53L1X on an already-opened I2C bus."""

    def __init__(self, bus: I2CBus, address: int = DEFAULT_ADDRESS, initialize: bool = True):
        self.bus = bus
        self.address = address
        self.initialized = False
        ident = self._read_bytes(REG_MODEL_ID, 2)
        if ident != b"\xEA\xCC":
            raise VL53L1XError("not a VL53L1X: expected EA CC at 0x010F, got " + ident.hex())
        # Reading one extra byte lets us report the mask revision without
        # relying on it for identification (some clones may vary).
        rev = self._read_bytes(REG_MODEL_ID + 2, 1)
        self.mask_revision = rev[0]
        if initialize:
            self.initialize()

    def _write_bytes(self, reg: int, data: bytes) -> None:
        self.bus.write(self.address, bytes([(reg >> 8) & 0xFF, reg & 0xFF]) + data)

    def _read_bytes(self, reg: int, length: int) -> bytes:
        return self.bus.write_read(self.address, bytes([(reg >> 8) & 0xFF, reg & 0xFF]), length)

    def _write_u8(self, reg: int, value: int) -> None:
        self._write_bytes(reg, bytes([value & 0xFF]))

    def _read_u8(self, reg: int) -> int:
        return self._read_bytes(reg, 1)[0]

    def _read_u16(self, reg: int) -> int:
        data = self._read_bytes(reg, 2)
        return (data[0] << 8) | data[1]

    def initialize(self) -> None:
        # Wait for internal firmware boot to complete.
        booted = False
        for _ in range(200):
            if self._read_u8(REG_FIRMWARE_STATUS) != 0:
                booted = True
                break
            time.sleep(0.002)
        if not booted:
            raise VL53L1XError("sensor firmware did not boot (0x00E5 stayed zero)")

        # Write the standard register defaults 0x2D..0x87.
        self._write_bytes(0x002D, DEFAULT_CONFIG)

        # Start a first measurement, clear its interrupt, stop, then restart.
        # This mirrors the proven MicroPython sequence and leaves the part
        # in continuous ranging mode.
        self._write_u8(REG_SYSTEM_MODE_START, 0x40)
        time.sleep(0.100)
        self._write_u8(REG_SYSTEM_INTERRUPT_CLEAR, 0x01)
        self._write_u8(REG_SYSTEM_MODE_START, 0x00)
        self._write_u8(REG_SYSTEM_MODE_START, 0x40)
        self.initialized = True

    def read(self, timeout_s: float = 0.5) -> RangeReading:
        """Return the next range result. Waits up to timeout_s for data ready."""
        deadline = time.monotonic() + timeout_s
        last_status = 0
        while time.monotonic() < deadline:
            status = self._read_u8(REG_RESULT_RANGE_STATUS) & 0x1F
            last_status = status
            if status != 0:
                self._write_u8(REG_SYSTEM_INTERRUPT_CLEAR, 0x01)
                if status == 9:
                    dist = self._read_u16(REG_RESULT_RANGE_MM)
                    return RangeReading(True, dist, status, time.monotonic())
                # A non-zero status other than 9 is a real measurement result
                # flagged as unreliable. Restart ranging and report invalid.
                self._write_u8(REG_SYSTEM_MODE_START, 0x40)
                return RangeReading(False, None, status, time.monotonic())
            time.sleep(0.003)
        return RangeReading(False, None, last_status, time.monotonic())

    def stop(self) -> None:
        try:
            self._write_u8(REG_SYSTEM_MODE_START, 0x00)
            self._write_u8(REG_SYSTEM_INTERRUPT_CLEAR, 0x01)
        finally:
            self.initialized = False

    def reset_configuration(self) -> None:
        """Re-apply defaults after a recovered I/O error."""
        self.initialize()
