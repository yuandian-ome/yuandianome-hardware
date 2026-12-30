"""Event plugin: stream the live camera during an open-door session to the cloud.

On ``door.opened`` the plugin starts a second FFmpeg reader on the local rkipc
RTSP stream (stream copy, no transcode) and sends the MPEG-TS bytes to the
cloud over an HTTPS chunked PUT.  On ``door.closed`` (or a failed session) it
stops FFmpeg gracefully so the HTTP body ends cleanly.  The cloud side stores
one ``.ts`` file per open-door session under::

    /opt/yuandianome/live/<deviceSn>/<YYYY-MM-DD>/<sessionId>.ts

Event handlers only flip events/spawn a daemon thread; all network I/O happens
off the sensor loop.  This is intentionally independent from ``upload_http``
(which uploads the finalized MP4 after the door has closed).
"""

from __future__ import annotations

from collections import deque
import http.client
import json
import logging
import os
from pathlib import Path
import queue
import signal
import socket
import ssl
import subprocess
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

from .. import __version__
from ..events import DOOR_CLOSED, DOOR_OPENED, SESSION_FAILED
from ..identity import read_board_serial
from .base import Plugin

log = logging.getLogger(__name__)


class LivePushError(RuntimeError):
    """Raised when FFmpeg or the cloud HTTP endpoint fails a live push."""


class LivePushHttpPlugin(Plugin):
    plugin_id = "live_push_http"
    capability = None

    def __init__(self, settings=None):
        super().__init__(settings)
        s = self.settings
        self.url = str(s.get("url", "") or "").strip()
        self.secret = str(s.get("secret", "") or "")
        self.device_sn = str(s.get("device_sn", "") or "").strip() or read_board_serial()
        self.rtsp_url = str(s.get("rtsp_url", "rtsp://127.0.0.1/live/0") or "rtsp://127.0.0.1/live/0")
        self.ffmpeg = str(s.get("ffmpeg", "ffmpeg") or "ffmpeg")
        self.transport = str(s.get("transport", "tcp") or "tcp")
        self.timeout_s = max(1.0, float(s.get("timeout_s", 15.0)))
        self.stop_grace_s = max(0.5, float(s.get("stop_grace_s", 5.0)))
        self.verify_tls = bool(s.get("verify_tls", True))
        self.chunk_bytes = max(1024, int(s.get("chunk_bytes", 16384)))
        self.max_buffered_bytes = max(self.chunk_bytes, int(s.get("max_buffered_bytes", 8 * 1024 * 1024)))
        self.status_path = Path(s.get("status_path", "/yuandianome/state/live-push-status.json"))

        self._lock = threading.RLock()
        self._sessions: dict[str, threading.Event] = {}
        self._threads: set[threading.Thread] = set()
        self._closing = False
        self._status = {
            "last_result": "idle",
            "device_sn": self.device_sn,
            "url": self.url,
            "active_session_id": "",
            "last_session_id": "",
            "last_error": "",
            "last_http_status": None,
            "last_bytes": 0,
            "last_cloud_path": "",
            "last_duration_s": None,
            "last_started_epoch": None,
            "last_ended_epoch": None,
            "updated_epoch": None,
        }

    # ---------- lifecycle ----------
    @property
    def configured(self) -> bool:
        return bool(self.url and self.secret and self.device_sn)

    def startup(self) -> None:
        if not self.configured:
            log.info("live_push_http: url/secret/device identity not configured; plugin idle")
            return
        self._closing = False
        self._update_status(last_result="idle", last_error="")
        log.info("live_push_http: ready device_sn=%s rtsp=%s url=%s",
                 self.device_sn, self.rtsp_url, self.url)

    def shutdown(self) -> None:
        with self._lock:
            self._closing = True
            events = list(self._sessions.values())
            threads = list(self._threads)
        for stop in events:
            stop.set()
        deadline = time.monotonic() + self.stop_grace_s + 3.0
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    # ---------- event handling (must stay non-blocking) ----------
    def on_event(self, event) -> None:
        if not self.configured:
            return
        session_id = str((event.data or {}).get("session_id") or "")
        if not session_id:
            return
        if event.name == DOOR_OPENED:
            self._begin_stream(session_id)
        elif event.name in (DOOR_CLOSED, SESSION_FAILED):
            self._request_stop(session_id)

    def _begin_stream(self, session_id: str) -> None:
        with self._lock:
            if self._closing or session_id in self._sessions:
                return
            stop = threading.Event()
            self._sessions[session_id] = stop
            thread = threading.Thread(
                target=self._run_session, args=(session_id, stop),
                name="live-push-%s" % session_id[-13:], daemon=True)
            self._threads.add(thread)
        thread.start()

    def _request_stop(self, session_id: str) -> None:
        with self._lock:
            stop = self._sessions.get(session_id)
        if stop is not None and not stop.is_set():
            log.info("live_push_http: stop requested session=%s", session_id)
            stop.set()

    # ---------- status ----------
    def _update_status(self, **fields) -> None:
        # 状态文件很小，写入和原子替换放在同一把锁内，避免两个会话并发更新时
        # 共用同一个 .tmp 文件互相覆盖或 os.replace 找不到临时文件。
        with self._lock:
            self._status.update(fields)
            payload = dict(self._status)
            payload["updated_epoch"] = time.time()
            try:
                self.status_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.status_path.with_name(self.status_path.name + ".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.status_path)
            except OSError as exc:
                log.warning("live_push_http: could not write status %s: %s", self.status_path, exc)

    # ---------- FFmpeg command ----------
    def _build_command(self) -> list[str]:
        return [
            self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning",
            "-analyzeduration", "0", "-probesize", "4096",
            "-rtsp_transport", self.transport, "-i", self.rtsp_url,
            "-map", "0:v:0", "-an", "-c:v", "copy",
            "-flush_packets", "1", "-f", "mpegts", "pipe:1",
        ]

    @staticmethod
    def _drain_stderr(proc, tail) -> None:
        try:
            for line in proc.stderr:
                if isinstance(line, bytes):
                    line = line.decode("utf-8", "replace")
                tail.append(line.rstrip())
        except (OSError, ValueError):
            pass

    @staticmethod
    def _ask_ffmpeg_stop(proc) -> None:
        """SIGINT gives FFmpeg a graceful MPEG-TS flush on the Linux board."""
        try:
            if os.name == "nt":
                proc.terminate()
            else:
                proc.send_signal(signal.SIGINT)
        except (OSError, ValueError):
            try:
                proc.terminate()
            except OSError:
                pass

    def _watch_ffmpeg(self, proc, stop: threading.Event) -> None:
        while not stop.wait(0.05):
            if proc.poll() is not None:
                return
        if proc.poll() is not None:
            return
        self._ask_ffmpeg_stop(proc)
        deadline = time.monotonic() + self.stop_grace_s
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                log.exception('live push FFmpeg shutdown failed')

    # ---------- streaming ----------
    def _target(self, session_id: str) -> str:
        parts = urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise LivePushError("live URL must be an absolute http(s) URL")
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query["deviceSn"] = self.device_sn
        query["sessionId"] = session_id
        path = parts.path or "/"
        return path + "?" + urlencode(query)

    def _open_connection(self):
        parts = urlsplit(self.url)
        if parts.scheme == "https":
            context = ssl.create_default_context()
            if not self.verify_tls:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            return http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=self.timeout_s, context=context)
        return http.client.HTTPConnection(parts.hostname, parts.port, timeout=self.timeout_s)

    def _push_session(self, session_id: str, stop: threading.Event) -> dict:
        conn = None
        proc = None
        stderr_tail: deque[str] = deque(maxlen=8)
        chunks: queue.Queue = queue.Queue(
            maxsize=max(1, self.max_buffered_bytes // self.chunk_bytes))
        cancel = threading.Event()
        reader_state = {"error": None, "ended_early": False}

        def _reader() -> None:
            try:
                while True:
                    chunk = proc.stdout.read(self.chunk_bytes)
                    if not chunk:
                        if not stop.is_set():
                            reader_state["ended_early"] = True
                        break
                    while not cancel.is_set():
                        try:
                            chunks.put(chunk, timeout=0.2)
                            break
                        except queue.Full:
                            pass
                    else:
                        return
            except Exception as exc:  # surfaced on the upload thread below
                reader_state["error"] = exc
            finally:
                while not cancel.is_set():
                    try:
                        chunks.put(None, timeout=0.2)
                        break
                    except queue.Full:
                        pass

        try:
            # Start capture before connecting.  A TLS handshake can take over a
            # second on this WiFi link; the bounded queue keeps the first frames
            # of a short open-door session while the connection is established.
            proc = subprocess.Popen(self._build_command(), stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
            threading.Thread(target=self._watch_ffmpeg, args=(proc, stop),
                             name="live-push-watch", daemon=True).start()
            threading.Thread(target=self._drain_stderr, args=(proc, stderr_tail),
                             name="live-push-stderr", daemon=True).start()
            reader_thread = threading.Thread(target=_reader, name="live-push-reader", daemon=True)
            reader_thread.start()

            conn = self._open_connection()
            conn.connect()
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except (AttributeError, OSError):
                pass
            conn.putrequest("PUT", self._target(session_id), skip_accept_encoding=True)
            conn.putheader("User-Agent", "yuandianome/%s live-push" % __version__)
            conn.putheader("Content-Type", "video/mp2t")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.putheader("X-Ome-Device-Secret", self.secret)
            conn.putheader("Connection", "close")
            conn.endheaders()

            bytes_sent = 0
            while True:
                chunk = chunks.get()
                if chunk is None:
                    break
                try:
                    conn.send(b"%x\r\n" % len(chunk))
                    conn.send(chunk)
                    conn.send(b"\r\n")
                except (OSError, http.client.HTTPException) as exc:
                    raise LivePushError("upload connection failed after %d bytes: %s: %s" %
                                        (bytes_sent, type(exc).__name__, exc)) from exc
                bytes_sent += len(chunk)

            reader_thread.join(timeout=1.0)
            if reader_state["error"] is not None:
                raise LivePushError("video reader failed after %d bytes: %s: %s" %
                                    (bytes_sent, type(reader_state["error"]).__name__,
                                     reader_state["error"]))
            try:
                returncode = proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                returncode = proc.wait(timeout=2.0)
            if bytes_sent == 0:
                raise LivePushError("FFmpeg produced no video bytes (rc=%s): %s" %
                                    (returncode, " | ".join(stderr_tail)))
            if reader_state["ended_early"]:
                raise LivePushError("FFmpeg ended before the door closed (rc=%s): %s" %
                                    (returncode, " | ".join(stderr_tail)))
            conn.send(b"0\r\n\r\n")
            response = conn.getresponse()
            body = response.read(4096).decode("utf-8", "replace")
            if not 200 <= response.status < 300:
                raise LivePushError("live endpoint HTTP %s: %s" %
                                    (response.status, body[:300].replace("\n", " ")))
            cloud_path = ""
            try:
                data = json.loads(body).get("data") or {}
                cloud_path = str(data.get("file") or "")
            except (ValueError, AttributeError):
                pass
            return {"status": response.status, "bytes": bytes_sent,
                    "cloud_path": cloud_path, "response": body[:300]}
        except LivePushError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            detail = " | ".join(stderr_tail)
            raise LivePushError("%s: %s%s" % (type(exc).__name__, exc,
                                               (" | " + detail) if detail else "")) from exc
        finally:
            cancel.set()
            if proc is not None and proc.poll() is None:
                self._ask_ffmpeg_stop(proc)
                try:
                    proc.wait(timeout=self.stop_grace_s)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            if proc is not None:
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                    if proc.stderr is not None:
                        proc.stderr.close()
                except OSError:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def _run_session(self, session_id: str, stop: threading.Event) -> None:
        started_epoch = time.time()
        started = time.monotonic()
        if stop.is_set():
            self._update_status(last_result="cancelled", active_session_id="",
                                last_error="door closed before stream started")
            self._finish_session(session_id)
            return
        self._update_status(last_result="streaming", active_session_id=session_id,
                            last_session_id=session_id, last_started_epoch=started_epoch,
                            last_ended_epoch=None, last_error="", last_http_status=None,
                            last_bytes=0, last_cloud_path="", last_duration_s=None)
        log.info("live_push_http: streaming session=%s device_sn=%s", session_id, self.device_sn)
        try:
            result = self._push_session(session_id, stop)
            duration = round(time.monotonic() - started, 2)
            self._update_status(last_result="ok", active_session_id="",
                                last_ended_epoch=time.time(), last_duration_s=duration,
                                last_bytes=result["bytes"], last_http_status=result["status"],
                                last_cloud_path=result["cloud_path"], last_error="")
            log.info("live_push_http: saved session=%s bytes=%d duration=%.2fs http=%s cloud=%s",
                     session_id, result["bytes"], duration, result["status"], result["cloud_path"])
        except Exception as exc:  # keep the plugin alive even if this session failed
            duration = round(time.monotonic() - started, 2)
            self._update_status(last_result="failed", active_session_id="",
                                last_ended_epoch=time.time(), last_duration_s=duration,
                                last_error=str(exc))
            log.warning("live_push_http: session=%s failed after %.2fs: %s",
                        session_id, duration, exc)
        finally:
            self._finish_session(session_id)

    def _finish_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)
            self._threads.discard(threading.current_thread())


PLUGIN = LivePushHttpPlugin
