"""Event plugin: report device liveness to the yuandianome backend.

The plugin runs one small daemon thread.  It sends a heartbeat immediately
after startup and then every ``interval_s`` seconds.  A failed heartbeat is
retried with exponential backoff without blocking door sampling or recording.
Successful backend heartbeats are what set ``ome_device_shadow.online`` and
make the mini-program show the fridge as online.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .. import __version__
from ..device_settings import (
    alert_enabled, door_events_enabled, load_device_settings,
    normalize_device_settings, save_device_settings,
)
from ..events import DOOR_CLOSED, DOOR_OPENED, Event
from ..identity import read_board_serial
from .base import Plugin

log = logging.getLogger(__name__)
_IW_SIGNAL_RE = re.compile(r"signal:\s*(-?\d+)\s*dBm")
DEVICE_RELEASED_CODE = 1_020_001_005


def parse_iw_signal(output: str):
    match = _IW_SIGNAL_RE.search(output or "")
    return int(match.group(1)) if match else None


class BackendApiError(RuntimeError):
    def __init__(self, code, message, data=None):
        self.code = code
        self.message = message
        self.data = data if isinstance(data, dict) else {}
        super().__init__("backend error code=%s msg=%s" % (code, message))


class HeartbeatHttpPlugin(Plugin):
    plugin_id = "heartbeat_http"
    capability = None

    def __init__(self, settings=None):
        super().__init__(settings)
        s = self.settings
        self.url = str(s.get("url", "") or "").strip()
        # Stable hardware serial: the backend resolves it to whichever device
        # is currently bound, so re-adding a fridge never requires editing config.
        self.device_sn = str(s.get("device_sn", "") or "").strip() or read_board_serial()
        self.secret = str(s.get("secret", "") or "")
        self.tenant_id = str(s.get("tenant_id", "1") or "1")
        self.interval_s = max(0.01, float(s.get("interval_s", 30.0)))
        self.timeout_s = max(0.1, float(s.get("timeout_s", 5.0)))
        self.retry_base_s = max(0.01, float(s.get("retry_base_s", 2.0)))
        self.retry_max_s = max(self.retry_base_s, float(s.get("retry_max_s", 60.0)))
        self.power = str(s.get("power", "wall_usb") or "wall_usb")
        self.zone = str(s.get("zone", "cold_front") or "cold_front")
        self.firmware = str(s.get("firmware", "") or ("yuandianome %s" % __version__))
        self.interface = str(s.get("interface", "wlan0") or "").strip()
        self.report_events = bool(s.get("report_events", True))
        self.event_max_attempts = max(1, int(s.get("event_max_attempts", 3)))
        battery = s.get("battery")
        self.battery = int(battery) if battery is not None else None
        self.status_path = Path(s.get("status_path", "/yuandianome/state/heartbeat-status.json"))
        self.bound_state_path = Path(s.get("bound_state_path", "/yuandianome/state/heartbeat-bound.json"))
        self.storage_path = Path(s.get("storage_path", "/yuandianome/records"))
        settings_path = str(s.get("settings_path", "") or "").strip()
        self.settings_path = Path(settings_path) if settings_path else self.status_path.with_name("device-settings.json")
        self._settings_lock = threading.Lock()
        self._device_settings = load_device_settings(self.settings_path)
        self._handled_release_id: str | None = None
        self._was_bound = self._load_bound_state()
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "tenant-id": self.tenant_id,
            "X-Ome-Device-Secret": self.secret,
        }
        for key, value in (s.get("headers") or {}).items():
            self.headers[str(key)] = str(value)

        self._stop_event = threading.Event()
        self._first_success = threading.Event()
        self._thread: threading.Thread | None = None
        self._sequence = 0
        self._failures = 0
        self._last_result = "idle"
        self._last_error = ""
        self._last_ok_epoch: float | None = None
        self._last_attempt_epoch: float | None = None
        self._unbind_reset_done = False
        self._last_status_key = None
        self._last_status_saved_at = 0.0
        self._status_refresh_s = 300.0

        self._event_queue: queue.Queue = queue.Queue()
        self._event_stop = threading.Event()
        self._event_thread: threading.Thread | None = None
        self._reporting_active = False
        self._event_lock = threading.Lock()
        self._event_sequence = 0
        self._power_reported = False

    # ---------- lifecycle ----------
    def startup(self) -> None:
        if not self.url or not self.device_sn:
            log.info("heartbeat_http: url/device identity not configured; plugin idle")
            return
        if not self.secret:
            log.warning("heartbeat_http: device secret is empty; backend will reject heartbeats")
        self._stop_event.clear()
        self._event_stop.clear()
        self._reporting_active = True
        self._write_status(force=True)
        self._thread = threading.Thread(target=self._worker, name="heartbeat-http", daemon=True)
        self._thread.start()
        if self.report_events:
            self._event_thread = threading.Thread(
                target=self._event_worker, name="heartbeat-events", daemon=True)
            self._event_thread.start()
        log.info("heartbeat_http: worker started device_sn=%s interval=%.1fs url=%s",
                 self.device_sn, self.interval_s, self.url)

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=self.timeout_s + 1.0)
        self._reporting_active = False
        self._event_stop.set()
        if self._event_thread is not None:
            # Wake the event thread immediately, then let it drain queued
            # door/power events (e.g. door_closed emitted during shutdown).
            self._event_queue.put(None)
            self._event_thread.join(timeout=self.timeout_s * 2 + 2.0)

    def wait_for_first_heartbeat(self, timeout_s: float = 5.0) -> bool:
        """Testing/diagnostic helper: wait until the first POST was accepted."""
        return self._first_success.wait(timeout_s)

    # ---------- payload / HTTP ----------
    def _load_bound_state(self) -> bool:
        try:
            data = json.loads(self.bound_state_path.read_text(encoding="utf-8"))
            self._handled_release_id = (
                str(data.get("handled_release_id")) if data.get("handled_release_id") not in (None, "") else None)
            return bool(data.get("was_bound")) and str(data.get("device_sn") or "") == self.device_sn
        except (OSError, ValueError):
            self._handled_release_id = None
            return False

    def _save_bound_state(self, was_bound: bool) -> None:
        try:
            self.bound_state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.bound_state_path.with_name(self.bound_state_path.name + ".tmp")
            payload = {"device_sn": self.device_sn, "was_bound": bool(was_bound),
                       "handled_release_id": self._handled_release_id,
                       "updated_epoch": time.time()}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.bound_state_path)
        except OSError as exc:
            log.warning("heartbeat_http: could not write bound state %s: %s", self.bound_state_path, exc)

    def _read_wifi_signal(self):
        if not self.interface:
            return None
        try:
            result = subprocess.run(
                ["iw", "dev", self.interface, "link"],
                capture_output=True, text=True, timeout=min(2.0, self.timeout_s),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("heartbeat_http: could not read wifi signal: %s", exc)
            return None
        if result.returncode != 0:
            return None
        return parse_iw_signal(result.stdout)

    def _read_storage_pct(self):
        """Free-space percentage of the recording partition, clamped to 0-100."""
        statvfs = getattr(os, "statvfs", None)
        if statvfs is None:
            return None
        candidates = [self.storage_path, self.status_path.parent]
        for path in candidates:
            try:
                stats = statvfs(str(path))
                total = int(stats.f_frsize) * int(stats.f_blocks)
                if total <= 0:
                    continue
                free = int(stats.f_frsize) * int(stats.f_bavail)
                return max(0, min(100, int(round(free * 100.0 / total))))
            except (OSError, ValueError, AttributeError):
                continue
        return None

    def _read_tof_cm(self):
        """Latest valid distance reading cached by the distance plugin (cm)."""
        distance = self.manager.get("distance") if self.manager is not None else None
        getter = getattr(distance, "latest_distance_cm", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception as exc:
            log.debug("heartbeat_http: could not read distance: %s", exc)
            return None
        return int(value) if value is not None else None

    def _running_status(self, capability: str):
        """Derive normal/abnormal from a capability plugin's cached process state."""
        if self.manager is None:
            return None
        plugin = self.manager.get(capability)
        if plugin is None:
            return "abnormal"
        running = getattr(plugin, "running", None)
        if running is True:
            return "normal"
        if running is False:
            recorder = getattr(plugin, "recorder", None)
            # Continuous pre-roll / ring recorders must be running at all times.
            if recorder is not None and hasattr(recorder, "pre_roll_s"):
                return "abnormal"
            return "normal"
        return "unknown"

    def _speaker_status(self):
        """Speaker health from the optional speaker_alsa plugin; unknown if not configured."""
        if self.manager is None:
            return None
        by_id = getattr(self.manager, "by_id", None) or {}
        plugin = by_id.get("speaker_alsa")
        if plugin is None:
            return "unknown"
        aplay = str(getattr(plugin, "aplay", "aplay") or "aplay")
        if shutil.which(aplay) is None and not Path(aplay).is_file():
            return "abnormal"
        return "normal"

    # ---------- device events (alert switches) ----------
    def _iso_device_time(self, now: float) -> str:
        return (datetime.fromtimestamp(now, timezone.utc)
                .isoformat(timespec="milliseconds").replace("+00:00", "Z"))

    def report_event(self, event_type: str, *, session_no: str | None = None,
                     alert_type: str | None = None,
                     extra: Mapping | None = None) -> bool:
        """Queue one non-heartbeat device event for background delivery.

        ``alert_type`` gates reporting by the cached device switches:
        ``door`` requires alertDoor, ``offline`` requires alertPower.  The
        backend keeps the same validation as a second line of defense.
        """
        if not self._reporting_active:
            return False
        if alert_type == "door":
            if not door_events_enabled(self.get_device_settings()):
                return False
        elif alert_type:
            if not alert_enabled(self.get_device_settings(), alert_type):
                return False
        now = time.time()
        with self._event_lock:
            self._event_sequence += 1
            sequence = self._event_sequence
        payload = {
            "eventId": "%s-%s-%d-%d" % (
                event_type.replace("_", "-"), self.device_sn, int(now * 1000), sequence),
            "deviceSn": self.device_sn,
            "type": event_type,
            "zone": self.zone,
            "deviceTime": self._iso_device_time(now),
            "power": self.power,
            "firmware": self.firmware,
        }
        if session_no:
            payload["sessionNo"] = session_no
        if self.battery is not None:
            payload["battery"] = self.battery
        if isinstance(extra, Mapping):
            for key, value in extra.items():
                if value is not None:
                    payload[str(key)] = value
        self._event_queue.put(payload)
        return True

    def report_last_gasp(self) -> bool:
        """Best-effort offline event for boards with imminent power-loss detection."""
        return self.report_event("last_gasp", alert_type="offline")

    def _maybe_report_power(self) -> None:
        if self._power_reported or not self._reporting_active:
            return
        if self.report_event("power", alert_type="offline"):
            self._power_reported = True

    def _send_event(self, payload: dict) -> bool:
        attempts = 1 if self._event_stop.is_set() else self.event_max_attempts
        for attempt in range(1, attempts + 1):
            try:
                data = self._post(payload)
                if isinstance(data, Mapping) and isinstance(data.get("settings"), Mapping):
                    self.apply_device_settings(data.get("settings"))
                log.info("heartbeat_http: event reported type=%s", payload.get("type"))
                return True
            except BackendApiError as exc:
                log.warning("heartbeat_http: event %s rejected code=%s msg=%s",
                            payload.get("type"), exc.code, exc.message)
                return False
            except Exception as exc:
                if attempt >= attempts or self._event_stop.is_set():
                    log.warning("heartbeat_http: event %s failed: %s",
                                payload.get("type"), exc)
                    return False
                wait_s = min(self.retry_base_s * attempt, 5.0)
                if self._event_stop.wait(wait_s):
                    return False
        return False

    def _event_worker(self) -> None:
        log.info("heartbeat_http: event reporter started device_sn=%s", self.device_sn)
        while not self._event_stop.is_set():
            try:
                try:
                    payload = self._event_queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if payload is None:
                    break
                self._send_event(payload)
            except Exception:
                log.exception("heartbeat_http: event worker error")
        while True:
            try:
                payload = self._event_queue.get_nowait()
            except queue.Empty:
                break
            if payload is not None:
                self._send_event(payload)

    def on_event(self, event: Event) -> None:
        if not self._reporting_active:
            return
        try:
            if event.name == DOOR_OPENED:
                session_no = str(event.data.get("session_id") or "")
                self.report_event("door_opened", session_no=session_no, alert_type="door")
            elif event.name == DOOR_CLOSED:
                session_no = str(event.data.get("session_id") or "")
                self.report_event("door_closed", session_no=session_no, alert_type="door")
            elif event.name == "power.last_gasp":
                self.report_last_gasp()
        except Exception:
            log.exception("heartbeat_http: failed to handle event %s", event.name)

    def _heartbeat_payload(self) -> dict:
        self._sequence += 1
        now = time.time()
        payload = {
            "eventId": "heartbeat-%s-%d-%d" % (self.device_sn, int(now * 1000), self._sequence),
            "deviceSn": self.device_sn,
            "type": "heartbeat",
            "zone": self.zone,
            "deviceTime": datetime.fromtimestamp(now, timezone.utc)
                            .isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "power": self.power,
            "firmware": self.firmware,
        }
        signal = self._read_wifi_signal()
        if signal is not None:
            payload["signal"] = signal
        if self.battery is not None:
            payload["battery"] = self.battery
        tof_cm = self._read_tof_cm()
        if tof_cm is not None:
            payload["tofCm"] = tof_cm
        storage_pct = self._read_storage_pct()
        if storage_pct is not None:
            payload["storagePct"] = storage_pct
        camera_status = self._running_status("camera")
        if camera_status is not None:
            payload["cameraStatus"] = camera_status
        mic_status = self._running_status("microphone")
        if mic_status is not None:
            payload["micStatus"] = mic_status
        speaker_status = self._speaker_status()
        if speaker_status is not None:
            payload["speakerStatus"] = speaker_status
        return payload

    def _post(self, payload: dict) -> dict | None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = Request(self.url, data=body, headers=self.headers, method="POST")
        try:
            with urlopen(request, timeout=self.timeout_s) as response:
                status = int(getattr(response, "status", 200) or 200)
                raw = response.read(65536)
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(2048).decode("utf-8", "replace")[:200]
            except Exception:
                pass
            raise RuntimeError("HTTP %s %s" % (exc.code, detail))
        except URLError as exc:
            raise RuntimeError("request failed: %s" % exc.reason)
        except OSError as exc:
            raise RuntimeError("request failed: %s" % exc)
        if status >= 300:
            raise RuntimeError("HTTP %s" % status)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError("backend returned non-JSON response: %s" % exc)
        if isinstance(data, dict) and data.get("code") not in (None, 0):
            raise BackendApiError(data.get("code"), data.get("msg", ""), data.get("data"))
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            return data.get("data")
        return None

    # ---------- device settings (from heartbeat response / cloud pull) ----------
    def get_device_settings(self) -> dict:
        """Return the latest known device feature settings (never None)."""
        with self._settings_lock:
            return normalize_device_settings(self._device_settings)

    def apply_device_settings(self, raw) -> dict:
        """Merge a settings snapshot, update memory and persist only when changed."""
        if isinstance(raw, Mapping) and isinstance(raw.get("settings"), Mapping):
            raw = raw.get("settings")
        with self._settings_lock:
            previous = normalize_device_settings(self._device_settings)
            merged = normalize_device_settings(raw, previous)
            changed = merged != previous
            if changed:
                self._device_settings = merged
        # 心跳每 30s 返回同一份设置，未变化时不重复写 Flash
        if changed:
            save_device_settings(self.settings_path, merged)
        return merged

    def _reset_wifi_for_unbind(self) -> bool:
        """After unbind the board SN no longer maps to a bound device.

        Clear the saved home WiFi and reopen the setup AP so the board can be
        bound again from the mini-program without any manual board commands.
        """
        if self._unbind_reset_done:
            return False
        self._unbind_reset_done = True
        log.warning("heartbeat_http: device_sn=%s is not bound; clearing WiFi and reopening provisioning AP",
                    self.device_sn)
        try:
            env = os.environ.copy()
            env["PYTHONPATH"] = "/yuandianome/app"
            reset = subprocess.run(
                [sys.executable, "-m", "yuandianome.wifi_provision", "reset"],
                cwd="/yuandianome/app", env=env, capture_output=True, text=True, timeout=10,
            )
            if reset.returncode != 0:
                raise RuntimeError((reset.stderr or reset.stdout or "wifi_provision reset failed").strip()[-200:])
            restart = subprocess.run(
                ["/etc/init.d/S99zwifimgr", "restart"],
                capture_output=True, text=True, timeout=30,
            )
            if restart.returncode != 0:
                raise RuntimeError((restart.stderr or restart.stdout or "wifi manager restart failed").strip()[-200:])
            log.warning("heartbeat_http: WiFi credentials cleared; provisioning AP reopened")
            return True
        except Exception as exc:
            self._unbind_reset_done = False
            log.error("heartbeat_http: failed to reset WiFi after unbind: %s", exc)
            return False

    def _write_status(self, force: bool = False) -> None:
        now = time.time()
        key = (self.device_sn, self.url, self._last_result, self._last_error,
               self._failures, self._was_bound)
        if (not force and key == self._last_status_key
                and (now - self._last_status_saved_at) < self._status_refresh_s):
            return
        payload = {
            "device_sn": self.device_sn,
            "url": self.url,
            "last_result": self._last_result,
            "last_error": self._last_error,
            "last_ok_epoch": self._last_ok_epoch,
            "last_attempt_epoch": self._last_attempt_epoch,
            "consecutive_failures": self._failures,
            "was_bound": self._was_bound,
            "interval_s": self.interval_s,
            "updated_epoch": now,
        }
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_name(self.status_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.status_path)
            self._last_status_key = key
            self._last_status_saved_at = now
        except OSError as exc:
            log.warning("heartbeat_http: could not write status %s: %s", self.status_path, exc)

    def _worker(self) -> None:
        failures = 0
        wait_s = 0.0
        while not self._stop_event.wait(wait_s):
            self._last_attempt_epoch = time.time()
            try:
                data = self._post(self._heartbeat_payload())
                if isinstance(data, Mapping) and isinstance(data.get("settings"), Mapping):
                    self.apply_device_settings(data.get("settings"))
            except Exception as exc:
                if isinstance(exc, BackendApiError) and str(exc.code) == str(DEVICE_RELEASED_CODE):
                    release_value = (exc.data or {}).get("releaseId")
                    release_id = None if release_value in (None, "") else str(release_value)
                    # Normally only reset after a successful heartbeat has marked
                    # this SN as bound (prevents wiping first-time setup WiFi).
                    # However, a new releaseId means the backend has a new unbind
                    # operation for the active device. It must reset even if the
                    # user unbound again before the first heartbeat arrived.
                    # The same releaseId is ignored after our reset, so repeated
                    # heartbeats while the user re-provisions cannot loop reset.
                    already_handled = release_id is not None and release_id == self._handled_release_id
                    should_reset = not already_handled and (self._was_bound or release_id is not None)
                    if should_reset:
                        if release_id is not None and self._unbind_reset_done:
                            # Previous reset was for an older release; allow a
                            # new releaseId even without a successful heartbeat
                            # between the two unbind operations.
                            self._unbind_reset_done = False
                        if self._reset_wifi_for_unbind():
                            if release_id is not None:
                                self._handled_release_id = release_id
                            self._was_bound = False
                            self._save_bound_state(False)
                failures += 1
                self._failures = failures
                self._last_result = "error"
                self._last_error = str(exc)
                self._write_status()
                wait_s = min(self.retry_max_s,
                             self.retry_base_s * (2 ** min(failures - 1, 20)))
                if self._unbind_reset_done:
                    wait_s = min(wait_s, 5.0)
                log.warning("heartbeat_http: heartbeat failed (%d): %s; retry in %.1fs",
                            failures, exc, wait_s)
                continue
            failures = 0
            self._failures = 0
            self._last_result = "ok"
            self._last_error = ""
            self._last_ok_epoch = time.time()
            self._unbind_reset_done = False
            if not self._was_bound:
                self._was_bound = True
                self._save_bound_state(True)
            self._write_status()
            self._first_success.set()
            if self.report_events:
                self._maybe_report_power()
            log.info("heartbeat_http: heartbeat ok device_sn=%s", self.device_sn)
            wait_s = self.interval_s


PLUGIN = HeartbeatHttpPlugin
