"""Always-on rolling pre-record for the RTSP camera.

FFmpeg keeps copying H.265 into small, keyframe-aligned MPEG-TS segments on
tmpfs.  Segment timestamps stay continuous across files, so selected files can
be joined by a fast byte copy into work_dir/video.ts before the normal
finalizer publishes the clip.  The old per-session recorder remains as a
fallback whenever the ring is not ready.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time

from .camera import CameraError, RtspCameraRecorder
from .microphone import AlsaMicrophoneRecorder, MicrophoneError

log = logging.getLogger(__name__)


class RollingCameraRecorder:
    """CameraRecorder-compatible wrapper around a continuously segmented stream."""

    def __init__(self, fallback: RtspCameraRecorder, *, ffmpeg: str,
                 rtsp_url: str, transport: str = "tcp",
                 pre_roll_s: float = 4.0, segment_s: float = 0.4,
                 ring_dir: str = "/dev/shm/yuandianome-video-ring"):
        self.fallback = fallback
        self.ffmpeg = ffmpeg
        self.rtsp_url = rtsp_url
        self.transport = transport
        self.pre_roll_s = float(pre_roll_s)
        self.segment_s = float(segment_s)
        self.ring_dir = Path(ring_dir)
        # A little more than pre_roll_s is retained so no partial boundary can
        # reduce the guaranteed history below the configured target.
        self.keep_segments = max(2, int(math.ceil(self.pre_roll_s / self.segment_s)) + 3)
        self.rotation_timeout_s = max(1.0, self.segment_s * 3.0)
        self._lock = threading.RLock()
        self._prune_stop = threading.Event()
        self._prune_thread: threading.Thread | None = None
        self._ring_proc: subprocess.Popen | None = None
        self._log_handle = None
        self._session_work: Path | None = None
        self._session_base_name: str | None = None
        self._fallback_active = False
        self._closed = False

    @property
    def running(self) -> bool:
        return self._ring_proc is not None and self._ring_proc.poll() is None

    def _segments(self) -> list[Path]:
        files = list(self.ring_dir.glob("seg-*.ts"))
        def number(p: Path) -> int:
            try:
                return int(p.stem.split("-")[1])
            except (IndexError, ValueError):
                return -1
        return sorted((p for p in files if number(p) >= 0), key=number)

    def _prune_locked(self) -> None:
        files = self._segments()
        for old in files[:-self.keep_segments]:
            try:
                old.unlink()
            except OSError as exc:
                log.warning("could not remove old pre-roll segment %s: %s", old, exc)

    def _prune_loop(self) -> None:
        while not self._prune_stop.wait(0.5):
            with self._lock:
                if self._closed:
                    return
                if self._session_work is None:
                    self._prune_locked()

    def _start_ring(self) -> None:
        if self._closed or self.running:
            return
        self.ring_dir.mkdir(parents=True, exist_ok=True)
        self._log_handle = open(self.ring_dir / "ffmpeg.log", "ab")
        cmd = [
            self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning",
            "-analyzeduration", "0", "-probesize", "4096",
            "-rtsp_transport", self.transport, "-i", self.rtsp_url,
            "-map", "0:v:0", "-an", "-c:v", "copy",
            "-flush_packets", "1",
            "-f", "segment", "-segment_format", "mpegts",
            "-segment_time", str(self.segment_s),
            "-y", str(self.ring_dir / "seg-%06d.ts"),
        ]
        log.info("pre-roll camera start: %s", " ".join(cmd))
        try:
            self._ring_proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=self._log_handle, start_new_session=True)
            log.info("pre-roll camera pid=%s", self._ring_proc.pid)
        except Exception:
            log.exception("could not start continuous pre-roll camera")
            self._ring_proc = None

    def startup(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.ring_dir.mkdir(parents=True, exist_ok=True)
            for p in self._segments():
                try:
                    p.unlink()
                except OSError:
                    pass
            self._start_ring()
            self._prune_thread = threading.Thread(target=self._prune_loop,
                                                  name="camera-preroll-prune", daemon=True)
            self._prune_thread.start()

    def start(self, work_dir: Path) -> None:
        work_dir = Path(work_dir)
        with self._lock:
            if self._session_work is not None:
                raise CameraError("rolling camera already has a session")
            self._prune_locked()
            files = self._segments()
            # Exclude the currently-written segment.  Select the same nominal
            # window as the audio ring so both streams start together.
            complete = files[:-1] if len(files) > 1 else []
            wanted = max(1, int(round(self.pre_roll_s / self.segment_s)))
            base = complete[-wanted:]
            self._session_work = work_dir
            self._fallback_active = self._ring_proc is None or self._ring_proc.poll() is not None \
                or not base
            self._session_base_name = base[0].name if base else None
            use_fallback = self._fallback_active
        if use_fallback:
            log.warning("pre-roll ring unavailable; using per-session camera fallback")
            try:
                self.fallback.start(work_dir)
            except Exception:
                with self._lock:
                    self._session_work = None
                    self._session_base_name = None
                    self._fallback_active = False
                raise
            return
        log.info("camera ready: pre-roll buffer in use (%s, %.1fs)",
                 self._session_base_name, len(base) * self.segment_s)

    def stop(self) -> Path | None:
        with self._lock:
            if self._fallback_active:
                self._fallback_active = False
                self._session_work = None
                self._session_base_name = None
                return self.fallback.stop()
            work = self._session_work
            if work is None:
                return None
            base_name = self._session_base_name
            before = {p.name for p in self._segments()}
            deadline = time.monotonic() + self.rotation_timeout_s
            chosen: list[Path] = []
            while time.monotonic() < deadline:
                current = self._segments()
                new_files = [p for p in current if p.name not in before]
                if new_files:
                    # The file that was active when stop() was called has now
                    # been closed; the new one is the next live segment.
                    first_new = new_files[0].name
                    chosen = [p for p in current
                              if base_name is not None and base_name <= p.name < first_new]
                    break
                if self._ring_proc is None or self._ring_proc.poll() is not None:
                    chosen = [p for p in current
                              if base_name is not None and p.name >= base_name]
                    break
                time.sleep(0.02)
            if not chosen:
                chosen = [p for p in self._segments()
                          if base_name is not None and p.name >= base_name]
                log.warning("pre-roll did not rotate before timeout; using %d current segments",
                            len(chosen))
            path = self._concat(chosen, work)
            self._session_work = None
            self._session_base_name = None
            return path

    def _concat(self, files: list[Path], work_dir: Path) -> Path | None:
        out = work_dir / "video.ts"
        if not files:
            log.error("pre-roll has no segments for session %s", work_dir)
            return None
        try:
            # Segments keep continuous MPEG-TS timestamps, so simple byte
            # concatenation is both valid and much faster than the FFmpeg
            # concat demuxer on this CPU (tens of ms instead of ~20 s).
            with open(out, "wb") as dst:
                for part in files:
                    with open(part, "rb") as src:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
            if out.stat().st_size == 0:
                log.error("pre-roll concat produced an empty file: %s", out)
                return None
            log.info("pre-roll video ready: %d segments, %.0f bytes, work=%s",
                     len(files), out.stat().st_size, work_dir)
            return out
        except Exception:
            log.exception("pre-roll concat failed for %s", work_dir)
            return None

    def abort(self) -> None:
        with self._lock:
            if self._fallback_active:
                self._fallback_active = False
                self._session_work = None
                self._session_base_name = None
                self.fallback.abort()
            else:
                self._session_work = None
                self._session_base_name = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._prune_stop.set()
            self._session_work = None
            self._session_base_name = None
            proc, self._ring_proc = self._ring_proc, None
        if self._prune_thread is not None:
            self._prune_thread.join(timeout=1.5)
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=4.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
        self.fallback.abort()
        self._finish_log()
        try:
            shutil.rmtree(self.ring_dir, ignore_errors=True)
        except Exception:
            pass

    def _finish_log(self) -> None:
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None


class RollingMicrophoneRecorder:
    """Keep a bounded raw-PCM ring from one continuous arecord process.

    start(work) snapshots the last ``pre_roll_s`` seconds and tees subsequent
    PCM into work/audio.pcm.  stop() closes that file but leaves the capture
    running for the next door event.  abort() removes the in-progress file.
    """

    def __init__(self, fallback: AlsaMicrophoneRecorder, pre_roll_s: float = 4.0):
        self.fallback = fallback
        self.pre_roll_s = float(pre_roll_s)
        self.sample_rate = int(fallback.sample_rate)
        self.channels = int(fallback.channels)
        self.frame_bytes = self.channels * 2
        self.buffer_bytes = max(
            self.frame_bytes,
            int(round(self.pre_roll_s * self.sample_rate * self.frame_bytes)))
        self.chunk_bytes = max(self.frame_bytes, (4096 // self.frame_bytes) * self.frame_bytes)
        self._buf: deque[bytes] = deque(
            maxlen=int(math.ceil(self.buffer_bytes / self.chunk_bytes)) + 2)
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._log_handle = None
        self._sink = None
        self._output: Path | None = None
        self._closed = False

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def startup(self) -> None:
        with self._lock:
            if self._closed or self.running:
                return
            self.fallback._configure()
            self._log_handle = open("/tmp/yuandianome-microphone-ring.log", "ab")
            cmd = [self.fallback.arecord, "-D", self.fallback.device,
                   "-f", "S16_LE", "-r", str(self.sample_rate),
                   "-c", str(self.channels), "-t", "raw", "-"]
            log.info("pre-roll microphone start: %s", " ".join(cmd))
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=self._log_handle, bufsize=-1)
            self._thread = threading.Thread(target=self._pump, name="microphone-preroll-pump",
                                           daemon=True)
            self._thread.start()
            log.info("pre-roll microphone pid=%s", self._proc.pid)

    def _pump(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while not self._closed:
                chunk = proc.stdout.read(self.chunk_bytes)
                if not chunk:
                    break
                with self._lock:
                    self._buf.append(chunk)
                    if self._sink is not None:
                        self._sink.write(chunk)
        except Exception:
            log.exception("pre-roll microphone reader failed")

    def start(self, work_dir: Path) -> None:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if self._sink is not None:
                raise MicrophoneError("rolling microphone already has a session")
            if not self.running:
                raise MicrophoneError("rolling microphone is not running")
            data = b"".join(self._buf)
            if len(data) > self.buffer_bytes:
                data = data[-self.buffer_bytes:]
            rem = len(data) % self.frame_bytes
            if rem:
                data = data[rem:]
            path = work_dir / "audio.pcm"
            if path.exists():
                path.unlink()
            self._sink = open(path, "wb")
            self._sink.write(data)
            self._sink.flush()
            self._output = path
            log.info("microphone ready: pre-roll %.2fs (%d bytes)", len(data) / (
                self.sample_rate * self.frame_bytes), len(data))

    def stop(self) -> Path | None:
        with self._lock:
            sink, self._sink = self._sink, None
            path, self._output = self._output, None
        if sink is not None:
            sink.close()
        if path is not None and path.exists() and path.stat().st_size > 0:
            log.info("microphone stopped size=%.0f bytes path=%s", path.stat().st_size, path)
            return path
        return None

    def abort(self) -> None:
        with self._lock:
            sink, self._sink = self._sink, None
            path, self._output = self._output, None
        if sink is not None:
            try:
                sink.close()
            except OSError:
                pass
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass

    def close(self) -> None:
        self.abort()
        with self._lock:
            self._closed = True
            proc, self._proc = self._proc, None
            thread, self._thread = self._thread, None
            log_handle, self._log_handle = self._log_handle, None
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
        if thread is not None:
            thread.join(timeout=1.0)
        if proc is not None and proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass
