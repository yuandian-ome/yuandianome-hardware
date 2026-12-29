"""Real-time connected call plugin: camera frames upstream + speaker talkback.

The phone (WeChat mini program) starts a call through the App API.  This
plugin keeps a long-poll request open against the backend
(``GET /ome/call/device/incoming``) so the call is picked up immediately.

During a call:
  * one FFmpeg process reads the local rkipc RTSP stream and emits JPEG frames
    on stdout; each complete JPEG is uploaded to ``/ome/call/device/frame``
    (the backend keeps only the latest frame for the phone to poll);
  * one thread long-polls ``/ome/call/device/audio/next`` and pipes the
    received 16 kHz mono S16_LE PCM straight into ``aplay`` on the board's
    speaker, so the phone microphone is heard in the kitchen;
  * one control thread watches ``/ome/call/device/state`` for hang-up / timeout,
    and every loop is non-blocking with respect to the 10 Hz door sensor loop.

Only the Python standard library is used, matching the other HTTP plugins.
The board's FFmpeg has no libx264; decoding H.265 to low-rate JPEG frames is
the same path used by the cloud-vision frame mode and works on RV1106.
"""

from __future__ import annotations

import collections
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import ssl
import subprocess
import threading
import time
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .. import __version__
from ..identity import read_board_serial
from .base import Plugin

log = logging.getLogger("yuandianome.plugins.call")

_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"
_MAX_FRAME_BUFFER = 4 * 1024 * 1024


class CallError(RuntimeError):
    """Raised when the call backend or local media pipeline fails."""


class CallHttpPlugin(Plugin):
    plugin_id = "call_http"
    capability = None

    def __init__(self, settings: Mapping[str, Any] | None = None):
        super().__init__(settings)
        s = self.settings
        self.base_url = str(s.get("base_url", "") or "").strip().rstrip("/")
        self.secret = str(s.get("secret", "") or "")
        self.device_sn = str(s.get("device_sn", "") or "").strip()
        self.tenant_id = str(s.get("tenant_id", "1") or "1")
        self.rtsp_url = str(s.get("rtsp_url", "rtsp://127.0.0.1/live/0") or
                            "rtsp://127.0.0.1/live/0")
        self.ffmpeg = str(s.get("ffmpeg", "ffmpeg") or "ffmpeg")
        self.transport = str(s.get("transport", "tcp") or "tcp")
        self.fps = max(1, int(s.get("fps", 4)))
        self.frame_width = max(160, int(s.get("frame_width", 640)))
        self.jpeg_quality = min(31, max(2, int(s.get("jpeg_quality", 7))))
        self.aplay = str(s.get("aplay", "aplay") or "aplay")
        self.speaker_device = str(s.get("speaker_device", "hw:0,0") or "hw:0,0")
        self.sample_rate = max(8000, int(s.get("sample_rate", 16000)))
        # Low-latency ALSA buffer; falls back to plain aplay flags if unsupported.
        self.aplay_buffer_ms = max(0, int(s.get("aplay_buffer_ms", 240)))
        self.aplay_period_ms = max(0, int(s.get("aplay_period_ms", 20)))
        self._aplay_low_latency = self.aplay_buffer_ms > 0 or self.aplay_period_ms > 0
        self._frame_cond = threading.Condition()
        self._pending_frame: bytes | None = None
        self.poll_timeout_s = max(2.0, float(s.get("poll_timeout_s", 20.0)))
        self.audio_poll_timeout_s = max(0.5, float(s.get("audio_poll_timeout_s", 2.0)))
        self.max_call_s = max(10.0, float(s.get("max_call_s", 600.0)))
        self.request_timeout_s = max(2.0, float(s.get("request_timeout_s", 10.0)))
        self.stop_grace_s = max(0.5, float(s.get("stop_grace_s", 2.0)))
        self.verify_tls = bool(s.get("verify_tls", True))
        self.status_path = Path(s.get("status_path", "/yuandianome/state/call-status.json"))

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._call_stop = threading.Event()
        self._call_id: str | None = None
        self._outcome: dict[str, Any] | None = None
        self._outcome_lock = threading.Lock()
        self._ffmpeg_proc = None
        self._aplay_proc = None
        self._aplay_lock = threading.Lock()
        self._frames_sent = 0
        self._audio_bytes_played = 0
        self._last_error = ""
        self._status: dict[str, Any] = {
            "phase": "idle",
            "device_sn": self.device_sn,
            "base_url": self.base_url,
            "active_call_id": "",
            "last_call_id": "",
            "last_result": "idle",
            "last_error": "",
            "frames_sent": 0,
            "audio_bytes_played": 0,
            "last_started_epoch": None,
            "last_ended_epoch": None,
            "updated_epoch": None,
        }

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.secret and self.device_sn)

    def startup(self) -> None:
        # Reuse the heartbeat plugin's cloud URL / secret / SN, like cloud_vision.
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
            log.info("call_http: base_url/secret/device_sn not configured; plugin idle")
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._incoming_loop,
                                        name="ome-call-incoming", daemon=True)
        self._thread.start()
        self._set_status(phase="idle", last_result="idle", last_error="",
                         device_sn=self.device_sn, base_url=self.base_url)
        log.info("call_http: ready base=%s device_sn=%s rtsp=%s fps=%d width=%d",
                 self.base_url, self.device_sn, self.rtsp_url, self.fps, self.frame_width)

    def shutdown(self) -> None:
        self._stop.set()
        self._call_stop.set()
        for attr in ("_ffmpeg_proc", "_aplay_proc"):
            proc = getattr(self, attr, None)
            if proc is not None:
                self._terminate_process(proc, close_stdin=(attr == "_aplay_proc"))
                setattr(self, attr, None)
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=3.0)

    # ------------------------------------------------------------------
    # incoming long-poll loop
    # ------------------------------------------------------------------
    def _incoming_loop(self) -> None:
        retry_delay = 0.0
        while not self._stop.is_set():
            try:
                result = self._get_json(
                    "/ome/call/device/incoming",
                    {"deviceSn": self.device_sn, "timeout": int(self.poll_timeout_s * 1000)},
                    timeout=self.poll_timeout_s + 8.0,
                )
                retry_delay = 0.0
                if not isinstance(result, dict) or result.get("code") != 0:
                    raise CallError("call/incoming failed: %s" % str(result)[:240])
                data = result.get("data")
                if isinstance(data, dict) and data.get("callId"):
                    call_id = str(data["callId"])
                    log.info("call_http: incoming callId=%s", call_id)
                    self._run_call(call_id)
                # data=None means long-poll timeout; loop immediately
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                self._last_error = "%s: %s" % (type(exc).__name__, exc)
                self._set_status(phase="idle", last_result="error", last_error=self._last_error)
                log.warning("call_http: incoming poll failed: %s", exc)
                retry_delay = min(5.0, retry_delay * 2.0 if retry_delay else 1.0)
                self._stop.wait(retry_delay)

    # ------------------------------------------------------------------
    # one call session
    # ------------------------------------------------------------------
    def _run_call(self, call_id: str) -> None:
        started_epoch = time.time()
        started = time.monotonic()
        self._call_id = call_id
        self._call_stop = threading.Event()
        with self._outcome_lock:
            self._outcome = None
        self._frames_sent = 0
        self._audio_bytes_played = 0
        self._last_error = ""
        self._set_status(phase="ringing", active_call_id=call_id, last_call_id=call_id,
                         last_result="ringing", last_error="",
                         last_started_epoch=started_epoch, frames_sent=0,
                         audio_bytes_played=0)

        ffmpeg = None
        aplay = None
        threads: list[threading.Thread] = []
        accepted = False
        try:
            accept = self._post_json("/ome/call/device/accept", {
                "callId": call_id,
                "deviceSn": self.device_sn,
            })
            self._check_code(accept, "call/accept")
            accepted = True
            data = accept.get("data") if isinstance(accept, dict) else None
            if isinstance(data, dict) and data.get("status") in ("ended", "failed"):
                raise CallError(str(data.get("error") or "通话已结束"))

            aplay = self._spawn(self._build_aplay_command(), pipe_stdin=True)
            if aplay is None:
                log.warning("call_http: aplay unavailable; talkback playback disabled")
            ffmpeg = self._spawn(self._build_ffmpeg_command(), pipe_stdin=False)
            if ffmpeg is None:
                raise CallError("设备摄像头进程启动失败")
            with self._aplay_lock:
                self._aplay_proc = aplay
            with self._frame_cond:
                self._pending_frame = None
            self._ffmpeg_proc = ffmpeg
            self._set_status(phase="active", active_call_id=call_id)

            # Decouple ffmpeg reading from HTTP upload: the reader always keeps
            # only the newest JPEG, so slow networks drop stale frames instead
            # of letting latency build up inside the pipe.
            threads = [
                threading.Thread(target=self._frame_reader, args=(call_id, ffmpeg),
                                 name="ome-call-frames", daemon=True),
                threading.Thread(target=self._frame_uploader, args=(call_id,),
                                 name="ome-call-upload", daemon=True),
                threading.Thread(target=self._audio_worker, args=(call_id, aplay),
                                 name="ome-call-audio", daemon=True),
                threading.Thread(target=self._control_worker, args=(call_id,),
                                 name="ome-call-control", daemon=True),
            ]
            for thread in threads:
                thread.start()

            while not self._stop.is_set() and not self._call_stop.is_set():
                if time.monotonic() - started > self.max_call_s:
                    self._finish_call("ended", "通话时长已达上限")
                    break
                self._call_stop.wait(0.2)
            if self._stop.is_set() and not self._call_stop.is_set():
                self._finish_call("ended", None)

            outcome = self._current_outcome()
            if accepted:
                payload = {
                    "callId": call_id,
                    "deviceSn": self.device_sn,
                    "reason": outcome.get("reason") or "ended",
                    "message": outcome.get("message") or "",
                }
                try:
                    self._post_json("/ome/call/device/end", payload, timeout=5.0)
                except Exception as exc:  # noqa: BLE001
                    log.debug("call_http: device/end failed: %s", exc)
        except Exception as exc:  # noqa: BLE001
            self._last_error = "%s: %s" % (type(exc).__name__, exc)
            log.warning("call_http: call %s failed: %s", call_id, exc)
            if accepted:
                try:
                    self._post_json("/ome/call/device/end", {
                        "callId": call_id,
                        "deviceSn": self.device_sn,
                        "reason": "error",
                        "message": str(exc)[:200],
                    }, timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self._call_stop.set()
            with self._frame_cond:
                self._pending_frame = None
                self._frame_cond.notify_all()
            if ffmpeg is not None:
                self._terminate_process(ffmpeg)
            with self._aplay_lock:
                proc, self._aplay_proc = self._aplay_proc, None
            if proc is not None:
                self._terminate_process(proc, close_stdin=True)
            self._ffmpeg_proc = None
            for thread in threads:
                if thread.is_alive():
                    thread.join(timeout=self.stop_grace_s + 1.0)
            self._call_id = None
            outcome = self._current_outcome()
            normal = accepted and outcome.get("reason") in (None, "ended", "normal")
            self._set_status(
                phase="idle", active_call_id="", last_ended_epoch=time.time(),
                last_result="ok" if normal else "failed",
                last_error=self._last_error or ("" if normal else str(outcome.get("message") or "")),
                frames_sent=self._frames_sent, audio_bytes_played=self._audio_bytes_played,
            )
            log.info("call_http: call %s ended (frames=%d audio_bytes=%d)",
                     call_id, self._frames_sent, self._audio_bytes_played)

    # ------------------------------------------------------------------
    # media workers
    # ------------------------------------------------------------------
    def _is_stopping(self) -> bool:
        return self._stop.is_set() or self._call_stop.is_set()

    def _frame_reader(self, call_id: str, proc) -> None:
        buffer = bytearray()
        stderr_tail: collections.deque[str] = collections.deque(maxlen=8)
        self._drain_stderr(proc, stderr_tail)
        try:
            while not self._is_stopping():
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                buffer.extend(chunk)
                while True:
                    start = buffer.find(_JPEG_SOI)
                    if start < 0:
                        if len(buffer) > 1:
                            del buffer[:-1]
                        break
                    if start > 0:
                        del buffer[:start]
                    end = buffer.find(_JPEG_EOI, 2)
                    if end < 0:
                        if len(buffer) > _MAX_FRAME_BUFFER:
                            del buffer[:]
                        break
                    frame = bytes(buffer[:end + 2])
                    del buffer[:end + 2]
                    if len(frame) < 100:
                        continue
                    # Keep only the newest complete frame; overwriting drops
                    # stale frames when upload cannot keep up with the camera.
                    with self._frame_cond:
                        self._pending_frame = frame
                        self._frame_cond.notify()
        except Exception as exc:  # noqa: BLE001
            log.debug("call_http: frame reader stopped: %s", exc)
        finally:
            if not self._is_stopping():
                rc = proc.poll()
                detail = " | ".join(stderr_tail)
                log.warning("call_http: camera ffmpeg ended early rc=%s: %s", rc, detail)
                self._finish_call("camera_failed", "设备摄像头异常，无法显示画面")

    def _frame_uploader(self, call_id: str) -> None:
        try:
            while not self._is_stopping():
                with self._frame_cond:
                    while self._pending_frame is None and not self._is_stopping():
                        self._frame_cond.wait(0.25)
                    if self._is_stopping():
                        return
                    frame = self._pending_frame
                    self._pending_frame = None
                if frame is None:
                    continue
                if not self._upload_frame(call_id, frame):
                    return
                self._frames_sent += 1
        except Exception as exc:  # noqa: BLE001
            log.debug("call_http: frame uploader stopped: %s", exc)

    def _upload_frame(self, call_id: str, frame: bytes) -> bool:
        try:
            with self._request(
                "POST", "/ome/call/device/frame",
                params={"deviceSn": self.device_sn, "callId": call_id},
                data=frame, content_type="image/jpeg", timeout=5.0,
            ) as resp:
                raw = resp.read(4096)
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            if isinstance(payload, dict) and payload.get("code") == 0:
                return True
            # Backend no longer knows this call (expired/ended) -> stop streaming.
            log.info("call_http: frame upload rejected: %s", str(payload)[:200])
            self._finish_call("ended", None)
            return False
        except HTTPError as exc:
            if exc.code in (400, 401, 403, 404, 410):
                log.info("call_http: frame upload HTTP %s; stopping", exc.code)
                self._finish_call("ended", None)
                return False
            log.debug("call_http: transient frame upload HTTP %s", exc.code)
            return True
        except (URLError, OSError, ValueError) as exc:
            log.debug("call_http: transient frame upload failure: %s", exc)
            return True

    def _audio_worker(self, call_id: str, aplay) -> None:
        while not self._stop.is_set() and not self._call_stop.is_set():
            try:
                with self._request(
                    "GET", "/ome/call/device/audio/next",
                    params={
                        "deviceSn": self.device_sn,
                        "callId": call_id,
                        "timeout": int(self.audio_poll_timeout_s * 1000),
                    },
                    timeout=self.audio_poll_timeout_s + 6.0,
                ) as resp:
                    call_status = str(resp.headers.get("X-Ome-Call-Status") or "").lower()
                    chunk = resp.read() if resp.status == 200 else b""
            except HTTPError as exc:
                if exc.code in (404, 410):
                    self._finish_call("ended", None)
                    return
                log.debug("call_http: audio poll HTTP %s", exc.code)
                self._wait_call(0.5)
                continue
            except (URLError, OSError, ValueError) as exc:
                if self._stop.is_set() or self._call_stop.is_set():
                    return
                log.debug("call_http: audio poll failed: %s", exc)
                self._wait_call(0.5)
                continue
            if chunk:
                if aplay is not None and self._play_pcm(aplay, chunk):
                    self._audio_bytes_played += len(chunk)
            if call_status in ("ended", "failed"):
                self._finish_call("ended", None)
                return

    def _control_worker(self, call_id: str) -> None:
        while not self._stop.is_set() and not self._call_stop.is_set():
            try:
                result = self._get_json(
                    "/ome/call/device/state",
                    {"deviceSn": self.device_sn, "callId": call_id},
                    timeout=5.0,
                )
                if not isinstance(result, dict) or result.get("code") != 0:
                    self._finish_call("ended", None)
                    return
                data = result.get("data") if isinstance(result.get("data"), dict) else {}
                status = str(data.get("status") or "")
                if status == "ended":
                    self._finish_call("ended", None)
                    return
                if status == "failed":
                    self._finish_call("failed", data.get("error"))
                    return
            except HTTPError as exc:
                if exc.code in (404, 410):
                    self._finish_call("ended", None)
                    return
                log.debug("call_http: state poll HTTP %s", exc.code)
            except (URLError, OSError, ValueError) as exc:
                log.debug("call_http: state poll failed: %s", exc)
            self._wait_call(1.5)

    # ------------------------------------------------------------------
    # playback / processes
    # ------------------------------------------------------------------
    def _write_aplay(self, proc, chunk: bytes) -> bool:
        if proc is None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(chunk)
            proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError) as exc:
            log.debug("call_http: aplay write failed: %s", exc)
            return False

    def _play_pcm(self, aplay, chunk: bytes) -> bool:
        with self._aplay_lock:
            proc = self._aplay_proc
            if proc is not None and proc.poll() is not None:
                self._terminate_process(proc, close_stdin=True)
                self._aplay_proc = None
                proc = None
            if proc is None:
                proc = self._spawn(self._build_aplay_command(), pipe_stdin=True)
                self._aplay_proc = proc
            if self._write_aplay(proc, chunk):
                return True
            # The board's aplay may not support --buffer-time/--period-time
            # (or the process died): retry once with plain ALSA flags.
            if self._aplay_low_latency:
                log.info("call_http: aplay low-latency flags failed; falling back to defaults")
                self._aplay_low_latency = False
                self._terminate_process(proc, close_stdin=True)
                proc = self._spawn(self._build_aplay_command(), pipe_stdin=True)
                self._aplay_proc = proc
                return self._write_aplay(proc, chunk)
            self._terminate_process(proc, close_stdin=True)
            self._aplay_proc = None
            return False

    def _build_ffmpeg_command(self) -> list[str]:
        vf = "fps=%d,scale=%d:-2" % (self.fps, self.frame_width)
        return [
            self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-analyzeduration", "0", "-probesize", "4096",
            "-rtsp_transport", self.transport, "-i", self.rtsp_url,
            "-an", "-vf", vf, "-f", "image2pipe", "-c:v", "mjpeg",
            "-q:v", str(self.jpeg_quality), "pipe:1",
        ]

    def _build_aplay_command(self, low_latency: bool | None = None) -> list[str]:
        cmd = [self.aplay, "-q"]
        if low_latency is None:
            low_latency = self._aplay_low_latency
        if low_latency:
            if self.aplay_buffer_ms > 0:
                cmd.append("--buffer-time=%d" % (self.aplay_buffer_ms * 1000))
            if self.aplay_period_ms > 0:
                cmd.append("--period-time=%d" % (self.aplay_period_ms * 1000))
        cmd += [
            "-D", self.speaker_device,
            "-f", "S16_LE", "-r", str(self.sample_rate), "-c", "1", "-t", "raw", "-",
        ]
        return cmd

    def _spawn(self, cmd: list[str], pipe_stdin: bool):
        exe = cmd[0]
        if shutil.which(exe) is None and not Path(exe).is_file():
            log.warning("call_http: executable not found: %s", exe)
            return None
        try:
            return subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if pipe_stdin else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if pipe_stdin else subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            log.warning("call_http: could not start %s: %s", exe, exc)
            return None

    def _terminate_process(self, proc, close_stdin: bool = False) -> None:
        if proc is None:
            return
        try:
            if close_stdin and proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
            if proc.poll() is None:
                if os.name == "nt":
                    proc.terminate()
                else:
                    try:
                        proc.send_signal(signal.SIGINT)
                    except Exception:  # noqa: BLE001
                        proc.terminate()
            try:
                proc.wait(timeout=self.stop_grace_s)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
        for name in ("stdin", "stdout", "stderr"):
            stream = getattr(proc, name, None)
            if stream is not None:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass

    @staticmethod
    def _drain_stderr(proc, tail: collections.deque) -> None:
        def _reader():
            try:
                for line in proc.stderr:
                    if isinstance(line, bytes):
                        line = line.decode("utf-8", "replace")
                    tail.append(line.rstrip())
            except (OSError, ValueError):
                pass
        threading.Thread(target=_reader, name="ome-call-stderr", daemon=True).start()

    # ------------------------------------------------------------------
    # outcome / status
    # ------------------------------------------------------------------
    def _finish_call(self, reason: str, message: str | None) -> None:
        with self._outcome_lock:
            if self._outcome is None:
                self._outcome = {"reason": reason, "message": message}
        self._call_stop.set()
        with self._frame_cond:
            self._frame_cond.notify_all()

    def _current_outcome(self) -> dict[str, Any]:
        with self._outcome_lock:
            return dict(self._outcome) if self._outcome else {}

    def _wait_call(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if self._stop.is_set() or self._call_stop.is_set():
                return
            wait = min(0.25, deadline - time.monotonic())
            if wait > 0:
                time.sleep(wait)

    def _set_status(self, phase: str = "idle", **fields: Any) -> None:
        with self._state_lock:
            self._status["phase"] = phase
            self._status.update(fields)
            self._status["device_sn"] = self.device_sn
            self._status["base_url"] = self.base_url
            payload = dict(self._status)
            payload["updated_epoch"] = time.time()
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_name(self.status_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.status_path)
        except OSError as exc:
            log.debug("call_http: could not write status %s: %s", self.status_path, exc)

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------
    def _ssl_context(self):
        if self.verify_tls:
            return None
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _api_url(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        url = self.base_url + path
        if params:
            query = {k: v for k, v in params.items() if v is not None}
            if query:
                url += ("&" if "?" in url else "?") + urlencode(query)
        return url

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Ome-Device-Secret": self.secret,
            "tenant-id": self.tenant_id,
            "User-Agent": "yuandianome/%s call" % __version__,
        }
        if extra:
            headers.update(extra)
        return headers

    def _request(self, method: str, path: str, params: Mapping[str, Any] | None = None,
                 payload: Any = None, data: bytes | None = None,
                 content_type: str | None = None, timeout: float | None = None):
        body = None
        headers = self._headers()
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        elif data is not None:
            body = data
            headers["Content-Type"] = content_type or "application/octet-stream"
        request = Request(self._api_url(path, params), data=body, method=method, headers=headers)
        return urlopen(request, timeout=timeout or self.request_timeout_s,
                       context=self._ssl_context())

    def _get_json(self, path: str, params: Mapping[str, Any] | None = None,
                  timeout: float | None = None) -> Any:
        with self._request("GET", path, params=params, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024)
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _post_json(self, path: str, payload: Mapping[str, Any],
                   timeout: float | None = None) -> Any:
        with self._request("POST", path, payload=payload, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024)
        return json.loads(raw.decode("utf-8")) if raw else {}

    @staticmethod
    def _check_code(result: Any, what: str) -> None:
        if not isinstance(result, dict) or result.get("code") != 0:
            msg = ""
            if isinstance(result, dict):
                msg = str(result.get("msg") or result.get("message") or "")
            raise CallError("%s failed: %s" % (what, (msg or str(result))[:240]))


PLUGIN = CallHttpPlugin
