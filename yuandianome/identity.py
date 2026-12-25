"""Stable hardware identity for this board.

The Rockchip device-tree serial is unique per board and survives reflashes of
the application, WiFi credentials and user bindings.  It is the identity used
for device registration / heartbeat instead of database auto-increment IDs.
"""

from __future__ import annotations

from pathlib import Path

SERIAL_PATHS = (
    "/proc/device-tree/serial-number",
    "/sys/firmware/devicetree/base/serial-number",
    "/sys/class/net/wlan0/address",  # fallback for boards without a DT serial
)


def read_board_serial(paths=SERIAL_PATHS) -> str:
    """Return a normalized hardware serial, or an empty string if unavailable."""
    for raw_path in paths:
        try:
            raw = Path(raw_path).read_bytes()
        except OSError:
            continue
        value = raw.decode("utf-8", "ignore").replace("\x00", "").strip()
        value = value.replace(":", "").lower()
        if value:
            return value
    return ""
