"""Device-side cloud vision session plugin.

Listens to the normal ``session.started`` / ``door.closed`` events.  On a
session it opens the Ome cloud vision session (server-issued sessionNo),
connects one WebSocket for the whole door-open period, sends a short H.265
clip (server-side frame sampling; frame upload remains as a fallback),
plays Qwen's proactively-asked question on the speaker, records the answer
from the already-running microphone file, and only sends ``end`` when the
door is closed (or the main loop force-ends on timeout).

Nothing in here blocks the 10 Hz door loop: all network/IO work runs in one
daemon thread per session.  It uses only the Python standard library.
"""
from __future__ import annotations

import base64
from array import array
import json
import logging
import math
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..device_settings import (
    DEFAULT_SETTINGS_PATH, load_device_settings,
    normalize_device_settings, vision_playback_allowed,
)
from ..events import (
    DOOR_CLOSED, SESSION_FAILED, SESSION_STARTED, Event,
)
from ..identity import read_board_serial
from ..prerecord import RollingCameraRecorder
from ..ws_client import WebSocketClient, WebSocketClosed, WebSocketTimeout
from .base import Plugin

log = logging.getLogger(__name__)
_PCM_CHUNK = 1920  # 60 ms @ 16 kHz mono PCM16


class CloudVisionError(RuntimeError):
    pass


class _NullCameraFallback:
    """Fallback placeholder required by RollingCameraRecorder construction."""

    def start(self, work_dir) -> None:
        raise CloudVisionError("vision ring fallback is not used")

    def stop(self):
        return None

    def abort(self) -> None:
        pass


class CloudVisionPlugin(Plugin):
    plugin_id = "cloud_vision"
    capability = None

    def __init__(self, settings: Mapping[str, Any] | None = None,
                 *, ws_factory=None, http_post=None):
        super().__init__(settings)
        s = self.settings
        self.base_url = str(s.get("base_url", "") or "").strip().rstrip("/")
        self.device_sn = str(s.get("device_sn", "") or "").strip()
        self.secret = str(s.get("secret", "") or "")
        self.tenant_id = str(s.get("tenant_id", "1") or "1")
        self.zone = str(s.get("zone", "cold_front") or "cold_front")
        self.rtsp_url = str(s.get("rtsp_url", "rtsp://127.0.0.1/live/0") or "")
        self.ffmpeg = str(s.get("ffmpeg", "ffmpeg") or "ffmpeg")
        self.transport = str(s.get("transport", "tcp") or "tcp")
        self.aplay = str(s.get("aplay", "aplay") or "aplay")
        self.speaker_device = str(s.get("speaker_device", "hw:0,0") or "hw:0,0")
        self.observe_delay_s = max(0.0, float(s.get("observe_delay_s", 0.0)))
        self.observe_mode = str(s.get("observe_mode", "video") or "video").strip().lower()
        if self.observe_mode not in ("video", "frames"):
            raise ValueError("cloud_vision observe_mode must be 'video' or 'frames'")
        self.video_clip_s = max(0.5, float(s.get("video_clip_s", 3.0)))
        self.video_timeout_s = max(1.0, float(s.get("video_timeout_s", 25.0)))
        self.observe_max_attempts = max(1, int(s.get("observe_max_attempts", 4)))
        self.observe_retry_interval_s = max(0.0, float(s.get("observe_retry_interval_s", 0.5)))
        self.observe_cooldown_s = max(0.0, float(s.get("observe_cooldown_s", 1.5)))
        self.observe_idle_cooldown_s = max(0.0, float(s.get("observe_idle_cooldown_s", 1.0)))
        self.frame_fps = max(1, int(s.get("frame_fps", 4)))
        self.frame_width = max(160, int(s.get("frame_width", 640)))
        self.frame_timeout_s = max(1.0, float(s.get("frame_timeout_s", 25.0)))
        self.answer_record_s = max(0.5, float(s.get("answer_record_s", 5.0)))
        self.answer_vad_enabled = bool(s.get("answer_vad_enabled", True))
        self.vad_silence_s = max(0.2, float(s.get("vad_silence_s", 0.8)))
        self.vad_onset_rms = max(50.0, float(s.get("vad_onset_rms", 1600.0)))
        self.vad_silence_rms = max(20.0, float(s.get("vad_silence_rms", 1200.0)))
        self.vad_min_speech_s = max(0.1, float(s.get("vad_min_speech_s", 0.2)))
        self.turn_timeout_s = max(10.0, float(s.get("turn_timeout_s", 150.0)))
        self.request_timeout_s = max(1.0, float(s.get("request_timeout_s", 10.0)))
        self.verify_tls = bool(s.get("verify_tls", True))
        self.status_path = Path(s.get("status_path", "/yuandianome/state/cloud-vision-status.json"))
        settings_path = str(s.get("device_settings_path", "") or "").strip()
        self.device_settings_path = Path(settings_path) if settings_path else Path(DEFAULT_SETTINGS_PATH)
        self._ws_factory = ws_factory or (lambda url, headers: WebSocketClient(
            url, headers=headers, timeout_s=self.request_timeout_s, verify_tls=self.verify_tls))
        self._http_post = http_post or self._post_json

        self._stop = threading.Event()
        self._door_closed = threading.Event()
        self._lock = threading.Lock()
        self._session_id: str | None = None
        self._work_dir: Path | None = None
        self._session_no: str | None = None
        self._end_reason = "door_closed"
        self._phase = "idle"
        self._thread: threading.Thread | None = None
        self._ws = None
        self._last_error: str | None = None
        self._last_question: str | None = None
        self._last_candidate: Any = None
        self._last_ended: Any = None
        self._mic_rate = 16000
        self._mic_channels = 2
        self._ready_started = False
        self._observe_attempts = 0
        self._last_retry_reason: str | None = None
        self._continuous_observe = False
        self._camera_recorder = None
        self._ring_cursor: str | None = None
        self._vision_ring = None

    # ------------------------------------------------------------------
    # Plugin lifecycle
    # ------------------------------------------------------------------
    def startup(self) -> None:
        # Reuse the heartbeat plugin's already configured URL/secret/SN when
        # possible, so the deployment card only needs one copy of the secret.
        hb = self.manager.by_id.get("heartbeat_http") if self.manager is not None else None
        if hb is not None:
            hb_url = str(getattr(hb, "url", "") or "")
            if not self.base_url and "/app-api/" in hb_url:
                self.base_url = hb_url.split("/app-api/", 1)[0] + "/app-api"
            if not self.secret:
                self.secret = str(getattr(hb, "secret", "") or "")
            if not self.device_sn:
                self.device_sn = str(getattr(hb, "device_sn", "") or "")
        if not self.device_sn:
            try:
                self.device_sn = read_board_serial()
            except Exception:
                self.device_sn = ""
        if not self.base_url or not self.secret or not self.device_sn:
            log.info("cloud_vision: base_url/secret/device_sn not configured; plugin idle")
            return
        mic = self.manager.get("microphone") if self.manager is not None else None
        if mic is not None:
            self._mic_rate = int(getattr(mic, "sample_rate", 16000))
            self._mic_channels = int(getattr(mic, "channels", 2))
        cam = self.manager.get("camera") if self.manager is not None else None
        if cam is not None:
            self._camera_recorder = getattr(cam, "recorder", None)
        if not self.rtsp_url and cam is not None:
            base = getattr(cam, "base_recorder", None)
            self.rtsp_url = str(getattr(base, "rtsp_url", "") or "")
        ring_dir = Path(str(self.settings.get("vision_ring_dir", "") or
                             "/dev/shm/yuandianome-vision-ring"))
        if (self._vision_ring is None and cam is not None
                and self.observe_mode == "video" and self.rtsp_url
                and ring_dir.parent.is_dir()):
            try:
                ring = RollingCameraRecorder(
                    _NullCameraFallback(), ffmpeg=self.ffmpeg,
                    rtsp_url=self.rtsp_url, transport=self.transport,
                    pre_roll_s=4.0, segment_s=0.4, ring_dir=str(ring_dir))
                ring.startup()
                self._vision_ring = ring
                self._camera_recorder = ring
                log.info("cloud_vision: vision ring started rtsp=%s dir=%s",
                         self.rtsp_url, ring_dir)
            except Exception as exc:  # noqa: BLE001
                log.warning("cloud_vision: vision ring start failed: %s", exc)
        log.info("cloud_vision: ready base=%s device_sn=%s rtsp=%s mic=%sHz/%sch",
                 self.base_url, self.device_sn, self.rtsp_url, self._mic_rate, self._mic_channels)
        self._write_status()

    def shutdown(self) -> None:
        self._stop.set()
        ring = self._vision_ring
        self._vision_ring = None
        if ring is not None:
            try:
                close = getattr(ring, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
        ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def on_event(self, event: Event) -> None:
        try:
            if event.name == SESSION_STARTED:
                self._on_session_started(event)
            elif event.name == DOOR_CLOSED:
                self._on_door_closed(event)
            elif event.name == SESSION_FAILED:
                sid = str(event.data.get("session_id") or "")
                if sid == self._session_id:
                    self._door_closed.set()
                    self._end_reason = "timeout"
        except Exception:
            log.exception("cloud_vision: event handler failed for %s", event.name)

    def _on_session_started(self, event: Event) -> None:
        if not self.base_url or not self.secret or not self.device_sn:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                log.warning("cloud_vision: previous session worker still active; ignoring new session")
                return
            self._session_id = str(event.data.get("session_id") or "")
            self._work_dir = Path(str(event.data.get("work_dir") or ""))
            self._door_closed.clear()
            self._stop.clear()
            self._session_no = None
            self._last_error = None
            self._last_question = None
            self._last_candidate = None
            self._last_ended = None
            self._observe_attempts = 0
            self._last_retry_reason = None
            self._continuous_observe = False
            self._ring_cursor = None
            self._end_reason = "door_closed"
            self._phase = "starting"
            self._thread = threading.Thread(target=self._run_session, args=(self._session_id, self._work_dir),
                                            name="cloud-vision-" + self._session_id, daemon=True)
            self._thread.start()
            self._write_status()

    def _on_door_closed(self, event: Event) -> None:
        sid = str(event.data.get("session_id") or "")
        if sid != self._session_id:
            return
        reason = str(event.data.get("reason") or "")
        self._end_reason = "timeout" if any(x in reason for x in ("max_record", "timeout", "service_shutdown")) else "door_closed"
        self._door_closed.set()
        if self._thread is not None:
            self._thread.join(timeout=0.01)

    # ------------------------------------------------------------------
    # Session worker
    # ------------------------------------------------------------------
    def _run_session(self, session_id: str, work_dir: Path) -> None:
        ws = None
        session_created = False
        capture_thread = None
        capture_result: dict[str, Any] = {}
        t_session = time.monotonic()
        try:
            self._set_phase("starting")
            settings = self.get_settings()
            if not bool(settings.get("imageConsent", True)):
                # 设备设置「同意 -> 开关门时识别食材」已关闭：不连云端、不传视频
                self._set_phase("consent_disabled")
                log.info("cloud_vision: image consent disabled; skipping cloud session %s", session_id)
                return

            # 视频采集与 start/WS/Qwen 建连并行：不再等连接完成后才开始录 1.5s 片段。
            if self.observe_mode == "video":
                def _capture_worker() -> None:
                    try:
                        capture_result["value"] = self._capture_video(work_dir)
                    except Exception as cap_exc:  # noqa: BLE001
                        capture_result["error"] = cap_exc
                    capture_result["elapsed"] = time.monotonic() - t_session

                capture_thread = threading.Thread(
                    target=_capture_worker, name="cloud-vision-capture-" + session_id, daemon=True)
                capture_thread.start()

            t0 = time.monotonic()
            started = self._start_cloud_session(session_id)
            log.info("cloud_vision: timing start_api=%.2fs total=%.2fs",
                     time.monotonic() - t0, time.monotonic() - t_session)
            self._session_no = str(started.get("sessionNo") or "")
            if not self._session_no:
                raise CloudVisionError("start response did not contain sessionNo")
            self._write_status()
            session_created = True

            t0 = time.monotonic()
            self._set_phase("connecting")
            ws = self._ws_factory(self._ws_url(self._session_no),
                                  {"X-Ome-Device-Secret": self.secret, "tenant-id": self.tenant_id})
            ws.connect()
            self._ws = ws
            ws.send_json(self._hello())
            self._wait_for_type(ws, "ready", timeout=30.0)
            log.info("cloud_vision: timing ws_ready=%.2fs total=%.2fs",
                     time.monotonic() - t0, time.monotonic() - t_session)
            self._set_phase("ready")

            if self.observe_delay_s:
                time.sleep(self.observe_delay_s)
            self._set_phase("capturing")
            if self.observe_mode == "video":
                if capture_thread is not None:
                    capture_thread.join(timeout=self.video_timeout_s + 5.0)
                if "error" in capture_result:
                    raise capture_result["error"]
                video_b64 = str(capture_result.get("value") or "")
                if not video_b64:
                    raise CloudVisionError("video clip capture did not complete")
                log.info("cloud_vision: timing capture_done=%.2fs (parallel) total=%.2fs",
                         float(capture_result.get("elapsed", 0.0)), time.monotonic() - t_session)
                self._observe_attempts = 1
                self._set_phase("observing")
                payload = {"type": "observe", "video": video_b64}
                hint = self._action_hint()
                if hint:
                    payload["actionHint"] = hint
                    log.info("cloud_vision: sending observe with actionHint=%s", hint)
                t0 = time.monotonic()
                ws.send_json(payload)
                log.info("cloud_vision: timing observe_sent=%.2fs total=%.2fs",
                         time.monotonic() - t0, time.monotonic() - t_session)
            else:
                frames = self._capture_frames(work_dir)
                self._observe_attempts = 1
                self._set_phase("observing")
                payload = {"type": "observe", "frames": frames}
                hint = self._action_hint()
                if hint:
                    payload["actionHint"] = hint
                    log.info("cloud_vision: sending observe with actionHint=%s", hint)
                t0 = time.monotonic()
                ws.send_json(payload)
                log.info("cloud_vision: timing observe_sent=%.2fs total=%.2fs",
                         time.monotonic() - t0, time.monotonic() - t_session)
            self._converse(ws, work_dir)
            if self._phase != "ended":
                self._set_phase("outcome_done")

            self._wait_for_door_and_end(ws)
        except Exception as exc:  # noqa: BLE001
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            log.warning("cloud_vision: session %s failed: %s", session_id, exc)
            self._set_phase("failed")
            if ws is not None and session_created and not self._stop.is_set():
                try:
                    if not self._door_closed.is_set():
                        while not self._door_closed.wait(0.5) and not self._stop.is_set():
                            pass
                    if not self._stop.is_set():
                        self._send_end_and_wait(ws)
                except Exception as end_exc:  # noqa: BLE001
                    log.warning("cloud_vision: end after failure failed: %s", end_exc)
        finally:
            self._ws = None
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            self._write_status()

    def _start_cloud_session(self, session_id: str) -> dict:
        request_id = ("hw-" + session_id)[:64]
        result = self._http_post(self._api("/ome/vision/start"), {
            "deviceSn": self.device_sn,
            "zone": self.zone,
            "requestId": request_id,
        })
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(result, dict) or result.get("code") != 0 or not isinstance(data, dict):
            raise CloudVisionError("vision/start failed: %s" % (str(result)[:500]))
        return data

    def _api(self, path: str) -> str:
        return self.base_url + path

    # ------------------------------------------------------------------
    # Device settings (播报 / 提醒 / 同意)
    # ------------------------------------------------------------------
    def get_settings(self) -> dict:
        """Read the latest settings from the single owner (heartbeat_http).

        Settings are pushed in the ``/ome/device/events`` response and applied
        by heartbeat_http.  cloud_vision must not keep its own cache, write the
        shared file or pull a second channel; when heartbeat_http is absent we
        fall back to reading the cache file without writing it.
        """
        hb = self.manager.by_id.get("heartbeat_http") if self.manager is not None else None
        if hb is not None and hasattr(hb, "get_device_settings"):
            try:
                return normalize_device_settings(hb.get_device_settings())
            except Exception as exc:
                log.debug("cloud_vision: read heartbeat device settings failed: %s", exc)
        return load_device_settings(self.device_settings_path)

    def _action_hint(self) -> str | None:
        """Optional debug override sent as `actionHint` to the backend.

        The backend only falls back to actionHint when its frame-motion
        direction check cannot tell put_in from take_out, so normal automatic
        detection is unchanged.
        """
        path = Path(str(self.settings.get("sim_action_path", "") or
                        "/yuandianome/state/sim-action.json"))
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        hint = str(raw.get("action_hint") or "").strip()
        return hint if hint in ("put_in", "take_out") else None

    def _ws_url(self, session_no: str) -> str:
        base = self.base_url
        if base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        return base + "/ome/vision/voice?sessionNo=" + session_no

    def _post_json(self, url: str, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8",
            "tenant-id": self.tenant_id,
            "X-Ome-Device-Secret": self.secret,
        })
        try:
            with urlopen(req, timeout=self.request_timeout_s) as resp:
                raw = resp.read(2 * 1024 * 1024)
        except (HTTPError, URLError, OSError) as exc:
            raise CloudVisionError("POST %s failed: %s" % (url, exc))
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise CloudVisionError("POST %s returned non-JSON" % url) from exc

    # ------------------------------------------------------------------
    # WS conversation
    # ------------------------------------------------------------------
    @staticmethod
    def _hello() -> dict:
        return {
            "type": "hello",
            "protocolVersion": 1,
            "audio": {
                "input": {"format": "pcm_s16le", "sampleRate": 16000, "channels": 1, "frameMs": 60},
                "output": {"format": "pcm_s16le", "sampleRate": 24000, "channels": 1},
            },
            "features": ["observe", "voice_question", "abort"],
        }

    def _recv_json(self, ws, timeout: float) -> dict:
        kind, payload = ws.recv(timeout=timeout)
        if kind != "text":
            raise CloudVisionError("unexpected binary frame while waiting for JSON")
        try:
            return json.loads(payload)
        except ValueError as exc:
            raise CloudVisionError("server sent invalid JSON") from exc

    def _wait_for_type(self, ws, want: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise CloudVisionError("timeout waiting for WS message %s" % want)
            try:
                msg = self._recv_json(ws, min(1.0, left))
            except WebSocketTimeout:
                if self._stop.is_set():
                    raise CloudVisionError("service shutting down")
                continue
            t = msg.get("type")
            if t == "error":
                raise CloudVisionError("server error: %s" % msg.get("message"))
            if t == want:
                return msg
            if want == "ready" and t == "text_delta":
                continue

    def _start_audio_stream(self):
        if not vision_playback_allowed(self.get_settings()):
            log.debug("cloud_vision: playback muted by device settings (broadcast/nightMute)")
            return None
        try:
            return subprocess.Popen(
                [self.aplay, "-q", "-D", self.speaker_device, "-f", "S16_LE",
                 "-r", "24000", "-c", "1", "-t", "raw", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except Exception as exc:  # noqa: BLE001
            log.warning("cloud_vision: speaker stream start failed: %s", exc)
            return None

    def _finish_audio_stream(self, proc, kind: str | None) -> None:
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
            log.warning("cloud_vision: aplay stream timeout (kind=%s); killed", kind)
        err = b""
        try:
            if proc.stderr is not None:
                err = proc.stderr.read() or b""
        except Exception:
            pass
        if proc.returncode not in (0, None):
            log.warning("cloud_vision: aplay failed rc=%s: %s", proc.returncode,
                        err.decode("utf-8", "replace")[-300:])

    def _converse(self, ws, work_dir: Path) -> None:
        """Keep observing while the door stays open.

        After each handled item (committed candidate, answered question, aborted
        candidate) or an exhausted retry window, wait a short cooldown and capture
        a fresh observe clip so multiple items can be handled in one session.
        """
        self._continuous_observe = False
        outcome = self._converse_once(ws, work_dir)
        capture_failures = 0
        while outcome not in ("ended", "door_closed", "stop"):
            if self._door_closed.is_set() or self._stop.is_set():
                return
            self._set_phase("outcome_done")
            cooldown = (self.observe_idle_cooldown_s
                        if outcome == "exhausted" else self.observe_cooldown_s)
            log.info("cloud_vision: monitor continue (last=%s, cooldown=%.1fs)",
                     outcome, cooldown)
            if cooldown > 0 and self._door_closed.wait(cooldown):
                return
            if self._door_closed.is_set() or self._stop.is_set():
                return
            self._continuous_observe = True
            self._observe_attempts = 0
            try:
                payload = self._capture_observe_payload(work_dir)
            except Exception as exc:  # noqa: BLE001
                capture_failures += 1
                log.warning("cloud_vision: monitor capture failed (%d/3): %s",
                            capture_failures, exc)
                if capture_failures >= 3:
                    raise CloudVisionError(
                        "monitor capture failed repeatedly: %s" % exc) from exc
                outcome = "exhausted"
                continue
            capture_failures = 0
            if self._door_closed.is_set() or self._stop.is_set():
                return
            self._observe_attempts = 1
            ws.send_json(payload)
            log.info("cloud_vision: monitor observe sent (attempt 1/%d)",
                     self.observe_max_attempts)
            outcome = self._converse_once(ws, work_dir)

    def _converse_once(self, ws, work_dir: Path) -> str:
        speak_kind = None
        aplay_proc = None
        speak_bytes = 0
        speak_started = None
        continuous = self._continuous_observe
        deadline = time.monotonic() + self.turn_timeout_s
        try:
            while True:
                if self._door_closed.is_set():
                    return "door_closed"
                left = deadline - time.monotonic()
                if left <= 0:
                    raise CloudVisionError("vision conversation timed out")
                try:
                    kind, payload = ws.recv(timeout=min(1.0, left))
                except WebSocketTimeout:
                    if self._stop.is_set():
                        raise CloudVisionError("service shutting down")
                    if self._door_closed.is_set():
                        return "door_closed"
                    continue
                except WebSocketClosed as exc:
                    raise CloudVisionError(str(exc)) from exc
                if kind == "binary":
                    # Stream PCM into aplay as soon as chunks arrive instead of
                    # buffering the whole utterance until speak_done.
                    if aplay_proc is not None and aplay_proc.stdin is not None:
                        try:
                            aplay_proc.stdin.write(payload)
                            aplay_proc.stdin.flush()
                            speak_bytes += len(payload)
                        except (BrokenPipeError, OSError, ValueError) as exc:
                            log.warning("cloud_vision: aplay stream write failed: %s", exc)
                            aplay_proc = None
                    continue
                try:
                    msg = json.loads(payload)
                except ValueError:
                    continue
                t = msg.get("type")
                deadline = time.monotonic() + self.turn_timeout_s
                if t == "text_delta":
                    continue
                if t == "speak_start":
                    if aplay_proc is not None:
                        self._finish_audio_stream(aplay_proc, speak_kind)
                    speak_kind = msg.get("kind")
                    speak_bytes = 0
                    speak_started = time.monotonic()
                    aplay_proc = self._start_audio_stream()
                    continue
                if t == "speak_done":
                    if aplay_proc is not None:
                        self._finish_audio_stream(aplay_proc, speak_kind)
                        aplay_proc = None
                    if speak_started is not None:
                        log.info("cloud_vision: speak kind=%s bytes=%d elapsed=%.2fs (streamed)",
                                 speak_kind, speak_bytes, time.monotonic() - speak_started)
                    if speak_kind == "question":
                        if self._door_closed.is_set():
                            return "door_closed"
                        if bool(self.get_settings().get("voiceConsent", False)):
                            self._set_phase("recording_answer")
                            self._send_voice_answer(ws, work_dir)
                            self._set_phase("answering")
                        else:
                            # 未授权「语音上云解析」：不上传录音，候选由 App 端确认
                            log.info("cloud_vision: voice consent disabled; skipping answer upload")
                    speak_kind = None
                    continue
                if t == "question":
                    self._last_question = msg.get("question")
                    self._set_phase("question")
                    self._write_status()
                    continue
                if t == "observe_retry":
                    reason = str(msg.get("reason") or "unknown")
                    self._last_retry_reason = reason
                    log.warning("cloud_vision: observe retry requested (reason=%s, attempt=%d/%d)",
                                reason, self._observe_attempts, self.observe_max_attempts)
                    if self._door_closed.is_set() or self._stop.is_set():
                        return "door_closed"
                    if self._observe_attempts >= self.observe_max_attempts:
                        log.warning("cloud_vision: observe retries exhausted (%d attempts, last=%s); "
                                    "will keep monitoring while door stays open",
                                    self._observe_attempts, reason)
                        return "exhausted"
                    if not continuous:
                        self._set_phase("retrying")
                    if self.observe_retry_interval_s:
                        if self._door_closed.wait(self.observe_retry_interval_s):
                            return "door_closed"
                    if self._stop.is_set():
                        return "stop"
                    self._observe_attempts += 1
                    if not continuous:
                        self._set_phase("capturing")
                    payload = self._capture_observe_payload(work_dir)
                    if self._door_closed.is_set() or self._stop.is_set():
                        log.info("cloud_vision: door closed during observe retry; skipping send")
                        return "door_closed"
                    if not continuous:
                        self._set_phase("observing")
                    ws.send_json(payload)
                    log.info("cloud_vision: retry observe sent (attempt %d/%d reason=%s)",
                             self._observe_attempts, self.observe_max_attempts, reason)
                    deadline = time.monotonic() + self.turn_timeout_s
                    continue
                if t == "answer_ack":
                    self._last_candidate = msg
                    self._write_status()
                    if msg.get("status") == "cancelled":
                        self._set_phase("cancelled")
                    continue
                if t == "answer_done":
                    self._set_phase("answer_done")
                    return "resolved"
                if t == "candidate":
                    self._last_candidate = msg
                    self._write_status()
                    self._set_phase("recognized")
                    return "resolved"
                if t == "aborted":
                    self._set_phase("aborted")
                    return "resolved"
                if t == "ended":
                    self._last_ended = msg
                    return "ended"
                if t == "error":
                    raise CloudVisionError("server error: %s" % msg.get("message"))
        finally:
            if aplay_proc is not None:
                try:
                    aplay_proc.kill()
                except Exception:
                    pass

    def _capture_observe_payload(self, work_dir: Path) -> dict:
        if self.observe_mode == "video":
            video_b64 = self._capture_video(work_dir)
            if not video_b64:
                raise CloudVisionError("video clip capture did not complete")
            payload = {"type": "observe", "video": video_b64}
        else:
            payload = {"type": "observe", "frames": self._capture_frames(work_dir)}
        hint = self._action_hint()
        if hint:
            payload["actionHint"] = hint
            log.info("cloud_vision: sending observe with actionHint=%s", hint)
        return payload

    def _wait_for_door_and_end(self, ws) -> None:
        last_ping = time.monotonic()
        while not self._door_closed.wait(0.5):
            if self._stop.is_set():
                return
            now = time.monotonic()
            if now - last_ping >= 15.0:
                last_ping = now
                # 门一直开着时服务端可能长时间收不到消息，定期 ping 避免被空闲回收
                ws.send_json({"type": "ping"})
        self._send_end_and_wait(ws)

    def _send_end_and_wait(self, ws) -> None:
        self._set_phase("ending")
        ws.send_json({"type": "end", "reason": self._end_reason})
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            try:
                kind, payload = ws.recv(timeout=min(1.0, deadline - time.monotonic()))
            except WebSocketTimeout:
                continue
            if kind != "text":
                continue
            try:
                msg = json.loads(payload)
            except ValueError:
                continue
            if msg.get("type") == "ended":
                self._last_ended = msg
                self._set_phase("ended")
                return
            if msg.get("type") == "error":
                raise CloudVisionError("end rejected: %s" % msg.get("message"))
        raise CloudVisionError("timeout waiting for ended")

    # ------------------------------------------------------------------
    # Audio: play Qwen speech and capture answer from audio.pcm
    # ------------------------------------------------------------------
    def _play_pcm(self, pcm: bytes, rate: int) -> None:
        if not pcm:
            return
        if not vision_playback_allowed(self.get_settings()):
            log.debug("cloud_vision: playback muted by device settings (broadcast/nightMute)")
            return
        timeout = max(5.0, len(pcm) / float(rate * 2) + 5.0)
        try:
            cp = subprocess.run(
                [self.aplay, "-q", "-D", self.speaker_device, "-f", "S16_LE",
                 "-r", str(rate), "-c", "1", "-t", "raw", "-"],
                input=pcm, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
            if cp.returncode != 0:
                log.warning("cloud_vision: aplay failed rc=%s: %s", cp.returncode,
                            (cp.stderr or b"").decode("utf-8", "replace")[-300:])
        except Exception as exc:  # noqa: BLE001
            log.warning("cloud_vision: speaker playback failed: %s", exc)

    def _stereo_to_mono(self, raw: bytes) -> bytes:
        if self._mic_channels == 1:
            return raw if len(raw) % 2 == 0 else raw[:-1]
        if self._mic_channels != 2:
            raise CloudVisionError("unsupported microphone channel count: %s" % self._mic_channels)
        usable = len(raw) - (len(raw) % 4)
        left = bytearray()
        for i in range(0, usable, 4):
            left.extend(raw[i:i + 2])
        return bytes(left)

    @staticmethod
    def _left_rms(stereo_frame: bytes) -> float:
        """RMS of the left channel in one stereo S16_LE frame chunk."""
        usable = len(stereo_frame) - (len(stereo_frame) % 4)
        if usable <= 0:
            return 0.0
        samples = array("h")
        samples.frombytes(stereo_frame[:usable])
        if sys.byteorder != "little":
            samples.byteswap()
        left = samples[0::2]
        if not left:
            return 0.0
        total = 0.0
        for value in left:
            total += float(value) * float(value)
        return math.sqrt(total / len(left))

    def _send_voice_answer(self, ws, work_dir: Path) -> None:
        if not bool(self.get_settings().get("voiceConsent", False)):
            log.info("cloud_vision: voice consent disabled; refusing to upload microphone audio")
            return
        if self._mic_rate != 16000:
            raise CloudVisionError("microphone sample rate is %s; need 16000" % self._mic_rate)
        replay_pcm = self._replay_answer_pcm()
        if replay_pcm:
            duration = len(replay_pcm) / (self._mic_rate * 2.0)
            log.info("cloud_vision: answer recorded %.2fs (replay)", duration)
            self._send_audio_answer(ws, replay_pcm)
            return
        path = work_dir / "audio.pcm"
        if not path.exists():
            raise CloudVisionError("microphone file missing: %s" % path)
        start = path.stat().st_size
        record_started = time.monotonic()
        deadline = record_started + self.answer_record_s
        buf = bytearray()
        pos = start
        vad_enabled = self.answer_vad_enabled
        frame_bytes = int(self._mic_rate * 0.04) * 4  # 40 ms stereo S16_LE
        frame_s = 0.04
        pending = bytearray()
        speaking = False
        speech_s = 0.0
        silence_s = 0.0
        vad_stopped = False
        while time.monotonic() < deadline and not self._stop.is_set():
            try:
                with open(path, "rb") as fh:
                    fh.seek(pos)
                    chunk = fh.read()
            except OSError:
                break
            if chunk:
                buf.extend(chunk)
                pos += len(chunk)
                if vad_enabled:
                    pending.extend(chunk)
                    while len(pending) >= frame_bytes:
                        frame = bytes(pending[:frame_bytes])
                        del pending[:frame_bytes]
                        rms = self._left_rms(frame)
                        if not speaking:
                            if rms >= self.vad_onset_rms:
                                speaking = True
                                speech_s += frame_s
                                silence_s = 0.0
                        else:
                            if rms < self.vad_silence_rms:
                                silence_s += frame_s
                            else:
                                silence_s = 0.0
                                speech_s += frame_s
                            if (speech_s >= self.vad_min_speech_s
                                    and silence_s >= self.vad_silence_s):
                                vad_stopped = True
                                break
                    if vad_stopped:
                        break
            time.sleep(0.05)
        recorded_s = len(buf) / float(self._mic_rate * 4)
        log.info("cloud_vision: answer recorded %.2fs (vad=%s, stop=%s, speech=%.2fs, silence=%.2fs)",
                 recorded_s, "on" if vad_enabled else "off", vad_stopped, speech_s, silence_s)
        mono = self._stereo_to_mono(bytes(buf))
        if not mono:
            log.warning("cloud_vision: no microphone answer data captured")
            ws.send_json({"type": "audio_end"})
            return
        self._send_audio_answer(ws, mono)

    def _replay_answer_pcm(self) -> bytes | None:
        """Debug hook: answers from a queue file/dir instead of the microphone."""
        queue = Path(str(self.settings.get("answer_replay_dir", "") or
                          "/yuandianome/state/answer-replay.d"))
        files: list[Path] = []
        try:
            if queue.is_dir():
                files = sorted(p for p in queue.glob("*.pcm") if p.is_file())
        except OSError:
            files = []
        if files:
            path = files[0]
            try:
                raw = path.read_bytes()
                path.unlink()
            except OSError as exc:
                log.warning("cloud_vision: cannot consume answer replay %s: %s", path, exc)
                return None
            if raw:
                log.warning("cloud_vision: replaying recorded answer clip %s (%d bytes, %.2fs)",
                            path, len(raw), len(raw) / (self._mic_rate * 2.0))
                return raw if len(raw) % 2 == 0 else raw[:-1]
        replay = Path(str(self.settings.get("answer_replay_path", "") or
                          "/yuandianome/state/answer-replay.pcm"))
        try:
            raw = replay.read_bytes()
        except OSError:
            return None
        if raw:
            log.warning("cloud_vision: replaying recorded answer clip %s (%d bytes, %.2fs)",
                        replay, len(raw), len(raw) / (self._mic_rate * 2.0))
            return raw if len(raw) % 2 == 0 else raw[:-1]
        return None

    def _send_audio_answer(self, ws, mono: bytes) -> None:
        for i in range(0, len(mono), _PCM_CHUNK):
            ws.send_binary(mono[i:i + _PCM_CHUNK])
        ws.send_json({"type": "audio_end"})
        log.info("cloud_vision: sent answer PCM %.2fs", len(mono) / (self._mic_rate * 2.0))

    # ------------------------------------------------------------------
    # Video clip / five-frame capture
    # ------------------------------------------------------------------
    def _capture_video(self, work_dir: Path) -> str:
        """Stream-copy a short H.265 MPEG-TS clip; no decode/encode on the board."""
        replay = Path(str(self.settings.get("replay_video_path", "") or
                          "/yuandianome/state/observe-replay.ts"))
        if replay.exists():
            raw = replay.read_bytes()
            if raw:
                log.warning("cloud_vision: replaying recorded observe clip %s (%d bytes)",
                            replay, len(raw))
                return base64.b64encode(raw).decode()
        ring_clip = self._capture_video_from_ring()
        if ring_clip:
            return ring_clip
        if not self.rtsp_url:
            raise CloudVisionError("rtsp_url is not configured")
        urls = [self.rtsp_url]
        fallback = str(self.settings.get("fallback_rtsp_url", "") or "").strip()
        if fallback and fallback not in urls:
            urls.append(fallback)
        last_err: CloudVisionError | None = None
        for index, url in enumerate(urls):
            try:
                return self._capture_video_from(url, work_dir)
            except CloudVisionError as exc:
                last_err = exc
                if index + 1 < len(urls):
                    log.warning("cloud_vision: video capture failed from %s: %s; retrying %s",
                                url, exc, urls[index + 1])
        raise last_err or CloudVisionError("video clip capture failed")

    def _capture_video_from_ring(self) -> str | None:
        """Build the observe clip from the always-on pre-roll ring buffer.

        Each call takes the next contiguous ~video_clip_s window of complete
        TS segments after the previous cursor: no ffmpeg startup latency and no
        gaps between consecutive monitoring windows.  Falls back to a fresh
        RTSP capture when the ring is unavailable.
        """
        recorder = self._camera_recorder
        snapshot = getattr(recorder, "snapshot_clip_after", None)
        if not callable(snapshot):
            return None
        segment_s = max(0.1, float(getattr(recorder, "segment_s", 0.4)))
        wanted = max(2, int(math.ceil(self.video_clip_s / segment_s)))
        try:
            if self._ring_cursor is None:
                self._ring_cursor = recorder.last_complete_segment_name()
            if self._ring_cursor is None:
                return None
            deadline = time.monotonic() + max(self.video_clip_s + 3.0, 5.0)
            last_seen = self._ring_cursor
            last_change = time.monotonic()
            while True:
                current = recorder.last_complete_segment_name()
                if current and current != last_seen:
                    last_seen = current
                    last_change = time.monotonic()
                snap = snapshot(self._ring_cursor, wanted)
                if snap:
                    raw, last_name = snap
                    self._ring_cursor = last_name
                    log.info("cloud_vision: video clip from pre-roll ring %d bytes "
                             "(%d segs, last=%s)", len(raw), wanted, last_name)
                    return base64.b64encode(raw).decode()
                now = time.monotonic()
                if now >= deadline or now - last_change > 1.5 or self._stop.is_set():
                    log.info("cloud_vision: pre-roll ring not ready; falling back to RTSP capture")
                    return None
                time.sleep(0.1)
        except Exception as exc:  # noqa: BLE001
            log.warning("cloud_vision: pre-roll ring snapshot failed: %s", exc)
            return None

    def _capture_video_from(self, rtsp_url: str, work_dir: Path) -> str:
        out = Path(work_dir) / "vision_video"
        out.mkdir(parents=True, exist_ok=True)
        path = out / "observe.ts"
        if path.exists():
            path.unlink()
        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
               "-analyzeduration", "0", "-probesize", "4096",
               "-rtsp_transport", self.transport, "-i", rtsp_url,
               "-map", "0:v:0", "-an", "-c:v", "copy", "-t", str(self.video_clip_s),
               "-f", "mpegts", "-y", str(path)]
        log.info("cloud_vision: capturing %.1fs video clip (stream copy): %s",
                 self.video_clip_s, " ".join(cmd))
        try:
            cp = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=self.video_timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise CloudVisionError("video clip capture timed out") from exc
        if cp.returncode != 0 or not path.exists() or path.stat().st_size == 0:
            tail = (cp.stderr or b"").decode("utf-8", "replace")[-500:]
            raise CloudVisionError("video clip capture failed rc=%s: %s" % (cp.returncode, tail))
        raw = path.read_bytes()
        log.info("cloud_vision: video clip ready %d bytes", len(raw))
        return base64.b64encode(raw).decode()

    def _capture_frames(self, work_dir: Path) -> list[str]:
        if not self.rtsp_url:
            raise CloudVisionError("rtsp_url is not configured")
        out = Path(work_dir) / "vision_frames"
        out.mkdir(parents=True, exist_ok=True)
        for old in out.glob("frame_*.jpg"):
            old.unlink()
        vf = "fps=%s,scale=%s:-2" % (self.frame_fps, self.frame_width)
        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
               "-rtsp_transport", self.transport, "-i", self.rtsp_url,
               "-an", "-vf", vf, "-frames:v", "5", "-q:v", "3", "-y",
               str(out / "frame_%d.jpg")]
        log.info("cloud_vision: capturing 5 frames: %s", " ".join(cmd))
        try:
            cp = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=self.frame_timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise CloudVisionError("frame capture timed out") from exc
        files = sorted(out.glob("frame_*.jpg"))[:5]
        if cp.returncode != 0 or len(files) < 5 or any(p.stat().st_size == 0 for p in files):
            tail = (cp.stderr or b"").decode("utf-8", "replace")[-500:]
            raise CloudVisionError("frame capture failed rc=%s files=%d: %s" % (
                cp.returncode, len(files), tail))
        return [base64.b64encode(p.read_bytes()).decode() for p in files]

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def _set_phase(self, phase: str) -> None:
        self._phase = phase
        self._write_status()

    def _write_status(self) -> None:
        try:
            payload = {
                "session_id": self._session_id,
                "session_no": self._session_no,
                "phase": self._phase,
                "end_reason": self._end_reason,
                "last_question": self._last_question,
                "last_candidate": self._last_candidate,
                "last_ended": self._last_ended,
                "last_error": self._last_error,
                "observe_attempts": self._observe_attempts,
                "last_retry_reason": self._last_retry_reason,
                "updated_epoch": time.time(),
            }
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_name(self.status_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.status_path)
        except Exception:
            pass


PLUGIN = CloudVisionPlugin
