"""Camera-only module: records the running rkipc RTSP video stream to MPEG-TS.

It knows nothing about distance measurement or microphone capture.
Video is stream-copied (H.265, no CPU re-encode).  The RTSP SDP advertises an
empty audio track, so we explicitly map video only and pass -an.
"""

from __future__ import annotations

import logging
import signal
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)


class CameraError(RuntimeError):
    pass


class RtspCameraRecorder:
    def __init__(self, rtsp_url: str = "rtsp://127.0.0.1/live/0", ffmpeg: str = "ffmpeg",
                 transport: str = "tcp", ready_timeout_s: float = 8.0,
                 ready_min_bytes: int = 32768, stop_timeout_s: float = 10.0):
        self.rtsp_url = rtsp_url
        self.ffmpeg = ffmpeg
        self.transport = transport
        self.ready_timeout_s = ready_timeout_s
        self.ready_min_bytes = ready_min_bytes
        self.stop_timeout_s = stop_timeout_s
        self._proc: subprocess.Popen | None = None
        self._log_handle = None
        self._output: Path | None = None
        self._log_path: Path | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, work_dir: Path) -> None:
        if self.running:
            raise CameraError("camera recorder already running")
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        self._output = work_dir / "video.ts"
        self._log_path = work_dir / "camera.log"
        if self._output.exists():
            self._output.unlink()
        self._log_handle = open(self._log_path, "wb")
        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning",
               # The local RTSP source already announces HEVC in SDP. Without
               # these options ffmpeg waits up to ~5 s in stream analysis
               # before emitting the first byte; measured first data drops
               # from ~5.56 s to ~1.42 s with these low-latency input options.
               "-analyzeduration", "0", "-probesize", "4096",
               "-rtsp_transport", self.transport, "-i", self.rtsp_url,
               "-map", "0:v:0", "-an", "-c:v", "copy", "-f", "mpegts",
               # Flush each packet instead of letting FFmpeg keep up to
               # 256 KiB pending. start() watches the file size; without this
               # the first visible write waits for a full buffer (seconds at
               # low bitrate) even though frames are already being captured.
               "-flush_packets", "1",
               "-y", str(self._output)]
        log.info("camera start: %s", " ".join(cmd))
        self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                      stdout=self._log_handle, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + self.ready_timeout_s
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                tail = self._log_tail()
                self._cleanup_after_failure()
                raise CameraError("ffmpeg exited before stream was ready (%s): %s" %
                                  (self._proc.returncode if self._proc else "?", tail))
            try:
                if self._output.exists() and self._output.stat().st_size >= self.ready_min_bytes:
                    log.info("camera ready: %.0f bytes after %.2fs",
                             self._output.stat().st_size,
                             self.ready_timeout_s - max(0.0, deadline - time.monotonic()))
                    return
            except OSError:
                pass
            time.sleep(0.05)
        tail = self._log_tail()
        self.abort()
        raise CameraError("timeout waiting for camera stream/bytes: " + tail)

    def _log_tail(self, limit: int = 600) -> str:
        if not self._log_path or not self._log_path.exists():
            return ""
        try:
            return self._log_path.read_text(errors="replace")[-limit:]
        except OSError:
            return ""

    def _finish_log(self) -> None:
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    def _cleanup_after_failure(self) -> None:
        self._finish_log()
        self._proc = None

    def stop(self) -> Path | None:
        proc = self._proc
        if proc is None:
            self._finish_log()
            return None
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=self.stop_timeout_s)
            except subprocess.TimeoutExpired:
                log.warning("camera ffmpeg did not stop on SIGINT; terminating")
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        rc = proc.returncode
        self._finish_log()
        self._proc = None
        path = self._output
        if path and path.exists() and path.stat().st_size > 0:
            log.info("camera stopped rc=%s size=%.0f bytes path=%s", rc, path.stat().st_size, path)
            return path
        log.warning("camera stopped with no data rc=%s: %s", rc, self._log_tail())
        return None

    def abort(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    log.exception('camera abort failed')
        self._finish_log()
        self._proc = None
