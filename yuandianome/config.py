"""JSON configuration for the plugin-based yuandianome.

Hardware settings live in the ``plugins`` list.  Each entry selects a plugin
by id and passes an opaque settings object to it; adding hardware therefore
does not require a new dataclass in this file.  The old v1 format (separate
``distance`` / ``camera`` / ``microphone`` sections) is still accepted and
converted on load.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any


DEFAULT_DISTANCE_SETTINGS = {
    "bus_path": "/dev/i2c-2", "address": 41, "timeout_s": 0.25,
}
DEFAULT_CAMERA_SETTINGS = {
    "rtsp_url": "rtsp://127.0.0.1/live/0", "ffmpeg": "ffmpeg",
    "transport": "tcp", "ready_timeout_s": 8.0, "ready_min_bytes": 8192,
    "stop_timeout_s": 10.0,
    "pre_roll_s": 4.0, "pre_roll_segment_s": 0.4,
    "pre_roll_dir": "/dev/shm/yuandianome-video-ring",
}
DEFAULT_MICROPHONE_SETTINGS = {
    "device": "hw:0,0", "card": 0, "sample_rate": 16000, "channels": 2,
    "arecord": "arecord", "amixer": "amixer", "hpf_numid": 8,
    "adc_gain": 2, "digital_volume": 211,
    "ready_timeout_s": 3.0, "stop_timeout_s": 4.0,
    "pre_roll_s": 4.0,
}
DEFAULT_SPEAKER_SETTINGS = {
    "aplay": "aplay", "device": "hw:0,0",
    "sounds": {
        "door.opened": "/yuandianome/sounds/door_open.wav",
        "door.closed": "/yuandianome/sounds/door_closed.wav",
    },
    # A forced max_record_s stop also emits door.closed; only chime for a
    # real distance-returned close.
    "when": {"door.closed": {"reason": "distance_returned"}},
}
DEFAULT_UPLOAD_SETTINGS = {
    "url": "", "headers": {}, "device_sn": "", "timeout_s": 30.0, "chunk_bytes": 65536,
    "max_attempts": 5, "retry_base_s": 2.0, "retry_max_s": 60.0,
    "method": "POST", "content_type": "video/mp4", "verify_tls": True,
    "queue_path": "/yuandianome/state/upload-queue.json",
    "status_path": "/yuandianome/state/upload-status.json",
}
DEFAULT_HEARTBEAT_SETTINGS = {
    "url": "", "device_sn": "", "secret": "", "tenant_id": "1",
    "interval_s": 30.0, "timeout_s": 5.0,
    "retry_base_s": 2.0, "retry_max_s": 60.0,
    "power": "wall_usb", "zone": "cold_front", "interface": "wlan0",
    "firmware": "", "report_events": True,
    "event_max_attempts": 3,
    "status_path": "/yuandianome/state/heartbeat-status.json",
    "storage_path": "/yuandianome/records",
}
DEFAULT_LIVE_PUSH_SETTINGS = {
    "url": "", "secret": "", "device_sn": "",
    "rtsp_url": "rtsp://127.0.0.1/live/0", "ffmpeg": "ffmpeg",
    "transport": "tcp", "timeout_s": 15.0, "stop_grace_s": 5.0,
    "verify_tls": True, "chunk_bytes": 16384, "max_buffered_bytes": 8388608,
    "status_path": "/yuandianome/state/live-push-status.json",
}
DEFAULT_CALL_SETTINGS = {
    "base_url": "", "secret": "", "device_sn": "", "tenant_id": "1",
    "rtsp_url": "rtsp://127.0.0.1/live/0", "ffmpeg": "ffmpeg", "transport": "tcp",
    "fps": 4, "frame_width": 640, "jpeg_quality": 7,
    "aplay": "aplay", "speaker_device": "hw:0,0", "sample_rate": 16000,
    "aplay_buffer_ms": 240, "aplay_period_ms": 20,
    "poll_timeout_s": 20.0, "audio_poll_timeout_s": 2.0,
    "max_call_s": 600.0, "request_timeout_s": 10.0, "stop_grace_s": 2.0,
    "verify_tls": True, "status_path": "/yuandianome/state/call-status.json",
}
DEFAULT_CLOUD_VISION_SETTINGS = {
    "base_url": "", "device_sn": "", "secret": "", "tenant_id": "1",
    "zone": "cold_front",
    "rtsp_url": "rtsp://127.0.0.1/live/0", "ffmpeg": "ffmpeg",
    "transport": "tcp", "aplay": "aplay", "speaker_device": "hw:0,0",
    "observe_mode": "video", "video_clip_s": 3.0, "video_timeout_s": 25.0,
    "observe_delay_s": 0.0, "frame_fps": 4, "frame_width": 640,
    "frame_timeout_s": 25.0, "answer_record_s": 5.0,
    "turn_timeout_s": 150.0, "request_timeout_s": 10.0,
    "verify_tls": True,
    "status_path": "/yuandianome/state/cloud-vision-status.json",
}


@dataclass
class PluginEntry:
    id: str
    enabled: bool = True
    settings: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "PluginEntry":
        plugin_id = str(d.get("id") or d.get("plugin") or "").strip()
        if not plugin_id:
            raise ValueError("plugin entry needs a non-empty id")
        settings = d.get("settings", {}) or {}
        if not isinstance(settings, dict):
            raise ValueError("plugin %s settings must be an object" % plugin_id)
        return cls(id=plugin_id, enabled=bool(d.get("enabled", True)),
                   settings=dict(settings))

    def to_dict(self) -> dict:
        return {"id": self.id, "enabled": self.enabled, "settings": self.settings}


def default_plugin_entries() -> list[PluginEntry]:
    return [
        PluginEntry("distance_vl53l1x", True, dict(DEFAULT_DISTANCE_SETTINGS)),
        PluginEntry("camera_rtsp", True, dict(DEFAULT_CAMERA_SETTINGS)),
        PluginEntry("microphone_alsa", True, dict(DEFAULT_MICROPHONE_SETTINGS)),
        PluginEntry("upload_http", False, dict(DEFAULT_UPLOAD_SETTINGS)),
        PluginEntry("heartbeat_http", False, dict(DEFAULT_HEARTBEAT_SETTINGS)),
        PluginEntry("live_push_http", False, dict(DEFAULT_LIVE_PUSH_SETTINGS)),
        PluginEntry("cloud_vision", False, dict(DEFAULT_CLOUD_VISION_SETTINGS)),
        PluginEntry("call_http", False, dict(DEFAULT_CALL_SETTINGS)),
        PluginEntry("speaker_alsa", False, dict(DEFAULT_SPEAKER_SETTINGS)),
    ]


@dataclass
class DoorSettings:
    baseline_mm: float = 14.0
    open_delta_mm: float = 60.0
    close_delta_mm: float = 30.0
    open_hold_s: float = 0.6
    close_hold_s: float = 1.2
    window_samples: int = 5
    auto_baseline: bool = True
    calibration_samples: int = 20
    calibration_timeout_s: float = 10.0
    invalid_timeout_s: float = 10.0

    @classmethod
    def from_dict(cls, d: dict):
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class FinalizeSettings:
    audio_warmup_s: float = 1.0
    audio_bitrate: str = "64k"
    mux_timeout_s: float = 60.0
    audio_filter: str = ""

    @classmethod
    def from_dict(cls, d: dict):
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class StorageSettings:
    records_dir: str = "/yuandianome/records"
    work_dir: str = "/yuandianome/work"
    quota_bytes: int = 4 * 1024 * 1024 * 1024

    @classmethod
    def from_dict(cls, d: dict):
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class RuntimeSettings:
    sample_period_s: float = 0.1
    max_record_s: float = 1800.0
    status_path: str = "/yuandianome/state/status.json"
    # 状态文件写盘最小间隔，降低对嵌入式 Flash 的写入次数
    status_interval_s: float = 5.0
    log_path: str = "/yuandianome/logs/service.log"
    log_level: str = "INFO"

    @classmethod
    def from_dict(cls, d: dict):
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def _legacy_plugins(raw: dict) -> list[PluginEntry]:
    """Translate the previous fixed config into plugin entries transparently."""
    return [
        PluginEntry("distance_vl53l1x", True, dict(raw.get("distance", {}) or {})),
        PluginEntry("camera_rtsp", True, dict(raw.get("camera", {}) or {})),
        PluginEntry("microphone_alsa", True, dict(raw.get("microphone", {}) or {})),
        PluginEntry("upload_http", False, dict(DEFAULT_UPLOAD_SETTINGS)),
        PluginEntry("speaker_alsa", False, dict(DEFAULT_SPEAKER_SETTINGS)),
    ]


@dataclass
class AppConfig:
    door: DoorSettings = field(default_factory=DoorSettings)
    finalize: FinalizeSettings = field(default_factory=FinalizeSettings)
    storage: StorageSettings = field(default_factory=StorageSettings)
    runtime: RuntimeSettings = field(default_factory=RuntimeSettings)
    plugins: list[PluginEntry] = field(default_factory=default_plugin_entries)

    @classmethod
    def load(cls, path: str | Path) -> "AppConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if "plugins" in raw:
            plugins = [PluginEntry.from_dict(x) for x in raw.get("plugins", [])]
        else:
            # v1 config: keep existing deployments working, with the current
            # hardware converted to the same plugin abstraction.
            plugins = _legacy_plugins(raw)
        return cls(
            door=DoorSettings.from_dict(raw.get("door", {})),
            finalize=FinalizeSettings.from_dict(raw.get("finalize", {})),
            storage=StorageSettings.from_dict(raw.get("storage", {})),
            runtime=RuntimeSettings.from_dict(raw.get("runtime", {})),
            plugins=plugins,
        )

    def to_json(self) -> str:
        return json.dumps({
            "plugins": [entry.to_dict() for entry in self.plugins],
            "door": self.door.__dict__,
            "finalize": self.finalize.__dict__,
            "storage": self.storage.__dict__,
            "runtime": self.runtime.__dict__,
        }, ensure_ascii=False, indent=2) + "\n"
