"""Shared device feature settings (播报 / 提醒 / 同意).

The backend is the source of truth.  The board receives the latest snapshot
in the ``/app-api/ome/device/events`` response; ``heartbeat_http`` is the
single owner and writer of the in-memory snapshot and ``device-settings.json``
cache.  Plugins that need the settings at decision time (cloud_vision,
speaker_alsa) read the heartbeat plugin's snapshot and only fall back to the
read-only cache file when heartbeat_http is not enabled.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
import time
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_SETTINGS_PATH = "/yuandianome/state/device-settings.json"

BROADCAST_NORMAL = "normal"
BROADCAST_EXPIRY = "expiry"
BROADCAST_QUIET = "quiet"
BROADCAST_OFF = "off"
BROADCAST_MODES = (BROADCAST_NORMAL, BROADCAST_EXPIRY, BROADCAST_QUIET, BROADCAST_OFF)

DEFAULT_DEVICE_SETTINGS: dict[str, Any] = {
    "broadcast": BROADCAST_EXPIRY,
    "nightMute": True,
    "alertDoor": True,
    "alertPower": True,
    "imageConsent": True,
    "voiceConsent": False,
    "roommateAck": False,
}

_BOOL_KEYS = (
    "nightMute", "alertDoor", "alertPower",
    "imageConsent", "voiceConsent", "roommateAck",
)

# 设备提醒开关与后端告警类型的对应关系；板端上报前按此开关门控，后端仍会兜底校验。
ALERT_SETTING_KEYS: dict[str, str] = {
    "door_open_timeout": "alertDoor",
    "offline": "alertPower",
}


def normalize_device_settings(raw: Mapping[str, Any] | None,
                              base: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Merge a backend settings snapshot onto defaults/base with type checks."""
    settings = dict(DEFAULT_DEVICE_SETTINGS if base is None else base)
    if not isinstance(raw, Mapping):
        return settings
    broadcast = raw.get("broadcast")
    if isinstance(broadcast, str) and broadcast in BROADCAST_MODES:
        settings["broadcast"] = broadcast
    for key in _BOOL_KEYS:
        if key in raw and raw[key] is not None:
            settings[key] = bool(raw[key])
    return settings


def load_device_settings(path: str | Path | None = None) -> dict[str, Any]:
    """Load the cached backend settings, falling back to defaults."""
    target = Path(path or DEFAULT_SETTINGS_PATH)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(DEFAULT_DEVICE_SETTINGS)
    return normalize_device_settings(raw if isinstance(raw, dict) else None)


def save_device_settings(path: str | Path | None, settings: Mapping[str, Any]) -> bool:
    """Atomically persist the settings cache; failures are logged, not raised."""
    target = Path(path or DEFAULT_SETTINGS_PATH)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        payload = normalize_device_settings(settings)
        payload["updated_epoch"] = time.time()
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
        return True
    except OSError as exc:
        log.debug("device_settings: could not write %s: %s", target, exc)
        return False


def is_night_time(now_epoch: float | None = None) -> bool:
    """Night mute window: 22:00 - 07:00 local board time."""
    epoch = time.time() if now_epoch is None else now_epoch
    hour = time.localtime(epoch).tm_hour
    return hour >= 22 or hour < 7


def alert_enabled(settings: Mapping[str, Any] | None,
                  alert_type: str) -> bool:
    """Whether the board should report an alert-related event for this type."""
    if settings is None:
        return True
    key = ALERT_SETTING_KEYS.get(str(alert_type or ""))
    if key is None:
        return True
    return bool(settings.get(key, True))


def door_events_enabled(settings: Mapping[str, Any] | None) -> bool:
    """Door open/close events feed the cloud session and 忘关门 reminder."""
    if settings is None:
        return True
    return alert_enabled(settings, "door_open_timeout")


def night_mute_active(settings: Mapping[str, Any] | None,
                      now_epoch: float | None = None) -> bool:
    if settings is None:
        return False
    if not bool(settings.get("nightMute", True)):
        return False
    return is_night_time(now_epoch)


def broadcast_mode(settings: Mapping[str, Any] | None) -> str:
    if settings is None:
        return BROADCAST_NORMAL
    mode = str(settings.get("broadcast") or BROADCAST_EXPIRY)
    return mode if mode in BROADCAST_MODES else BROADCAST_EXPIRY


def door_prompt_allowed(settings: Mapping[str, Any] | None,
                        now_epoch: float | None = None) -> bool:
    """Door open/close prompts: allowed unless quiet/off mode or night mute."""
    if settings is None:
        return True
    if broadcast_mode(settings) in (BROADCAST_QUIET, BROADCAST_OFF):
        return False
    return not night_mute_active(settings, now_epoch)


def vision_playback_allowed(settings: Mapping[str, Any] | None,
                            now_epoch: float | None = None) -> bool:
    """Cloud-vision speech (questions/acks): allowed unless quiet/off or night mute."""
    if settings is None:
        return True
    if broadcast_mode(settings) in (BROADCAST_QUIET, BROADCAST_OFF):
        return False
    return not night_mute_active(settings, now_epoch)
