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
import os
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


def _proc_cmdline(proc_root: Path, pid: int) -> list[str]:
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def _is_orphan_media_process(argv: list[str]) -> bool:
    if not argv:
        return False
    exe = os.path.basename(argv[0]).lower()
    joined = " ".join(argv)
    if "ffmpeg" in exe:
        # 只清理本服务遗留的录制/抽帧进程，避免误杀板端其它工具。
        return any(marker in joined for marker in (
            "yuandianome", "seg-%06d.ts", "video.ts",
            "rtsp://127.0.0.1", "rtsp://localhost",
        ))
    if exe == "arecord":
        return any("S16_LE" in arg for arg in argv) or ("-t" in argv and "raw" in argv)
    return False


def cleanup_orphan_media_processes(proc_root: str = "/proc") -> list[int]:
    """Kill stale ffmpeg/arecord left by a previous crashed supervisor/recorder.

    The singleton lock only protects our own Python processes; an FFmpeg child
    reparented to init would otherwise keep writing the ring dir or holding
    /dev/video / ALSA open across restarts.
    """
    root = Path(proc_root)
    if not root.is_dir():
        return []
    own_pid = os.getpid()
    victims: dict[int, list[str]] = {}
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == own_pid:
            continue
        argv = _proc_cmdline(root, pid)
        if _is_orphan_media_process(argv):
            victims[pid] = argv
    for pid, argv in victims.items():
        try:
            os.kill(pid, signal.SIGTERM)
            log.warning("cleaning orphan media process pid=%s cmd=%s", pid, " ".join(argv))
        except ProcessLookupError:
            pass
        except OSError as exc:
            log.warning("could not stop orphan media process pid=%s: %s", pid, exc)
    if not victims:
        return []
    deadline = time.monotonic() + 1.0
    remaining = set(victims)
    while remaining and time.monotonic() < deadline:
        for pid in list(remaining):
            if not (root / str(pid)).exists():
                remaining.discard(pid)
        if remaining:
            time.sleep(0.05)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
            log.warning("force-killed orphan media process pid=%s", pid)
        except (ProcessLookupError, OSError):
            pass
    return sorted(victims)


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
        self._session_spool: list[Path] = []
        self._fallback_active = False
        self._closed = False
        self._started = False
        self._last_ring_restart_at = 0.0
        self._ring_restart_interval_s = 3.0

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

    @staticmethod
    def _seg_number(path: Path) -> int:
        try:
            return int(path.stem.split("-")[1])
        except (IndexError, ValueError):
            return -1

    def _all_complete_segments_locked(self) -> list[Path]:
        """Spooled session segments plus completed ring segments, sorted by number."""
        by_name: dict[str, Path] = {}
        if self._session_work is not None:
            spool = self._session_work / "pre-roll-segments"
            try:
                for p in spool.glob("seg-*.ts"):
                    if self._seg_number(p) >= 0:
                        by_name[p.name] = p
            except OSError:
                pass
        for p in getattr(self, "_session_spool", []):
            if self._seg_number(p) >= 0:
                by_name[p.name] = p
        ring_files = self._segments()
        complete_ring = ring_files[:-1] if len(ring_files) > 1 else []
        for p in complete_ring:
            by_name.setdefault(p.name, p)
        return sorted(by_name.values(), key=self._seg_number)

    def last_complete_segment_name(self) -> str | None:
        with self._lock:
            if self._closed or not getattr(self, "_started", True) or self._fallback_active:
                return None
            files = self._all_complete_segments_locked()
            return files[-1].name if files else None

    def snapshot_clip_after(self, after_name: str | None,
                            segments: int) -> tuple[bytes, str] | None:
        """Join the newest `segments` complete segments strictly after `after_name`.

        Returns (mpegts_bytes, last_segment_name) or None if not enough fresh
        complete segments are available yet.  Segments stay contiguous in TS
        timestamps, so byte concatenation is a valid clip (same as session stop).
        """
        wanted = max(2, int(segments))
        with self._lock:
            if self._closed or not getattr(self, "_started", True) or self._fallback_active:
                return None
            ordered = self._all_complete_segments_locked()
            if after_name is not None:
                after_num = self._seg_number(Path(after_name))
                ordered = [p for p in ordered if self._seg_number(p) > after_num]
            if len(ordered) < wanted:
                return None
            chosen = ordered[-wanted:]
            nums = [self._seg_number(p) for p in chosen]
            start = len(chosen) - 1
            while start > 0 and nums[start] == nums[start - 1] + 1:
                start -= 1
            chosen = chosen[start:]
            if len(chosen) < wanted:
                return None
            buf = bytearray()
            for path in chosen:
                try:
                    with open(path, "rb") as fh:
                        buf.extend(fh.read())
                except OSError:
                    return None
            if not buf:
                return None
            return bytes(buf), chosen[-1].name

    def _prune_locked(self) -> None:
        files = self._segments()
        for old in files[:-self.keep_segments]:
            try:
                old.unlink()
            except OSError as exc:
                log.warning("could not remove old pre-roll segment %s: %s", old, exc)

    def _spool_session_locked(self) -> None:
        """Move completed session segments out of tmpfs while the door is open."""
        work = self._session_work
        base_name = self._session_base_name
        if work is None or base_name is None:
            return
        files = self._segments()
        complete = files[:-1] if len(files) > 1 else []
        spool_dir = work / "pre-roll-segments"
        for segment in complete:
            if segment.name < base_name:
                try:
                    segment.unlink()
                except OSError:
                    pass
                continue
            target = spool_dir / segment.name
            if target.exists():
                continue
            try:
                spool_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(segment), str(target))
                self._session_spool.append(target)
            except OSError as exc:
                log.warning("could not spool active pre-roll segment %s: %s", segment, exc)

    def _prune_loop(self) -> None:
        while not self._prune_stop.wait(0.5):
            with self._lock:
                if self._closed:
                    return
                if self._session_work is None:
                    self._ensure_ring_locked()
                    self._prune_locked()
                else:
                    self._spool_session_locked()

    def _ensure_ring_locked(self) -> None:
        """Restart a dead pre-roll FFmpeg while idle, mirroring microphone self-healing."""
        if not self._started or self._closed:
            return
        proc = self._ring_proc
        if proc is not None and proc.poll() is None:
            return
        now = time.monotonic()
        if now - self._last_ring_restart_at < self._ring_restart_interval_s:
            return
        self._last_ring_restart_at = now
        if proc is not None:
            log.warning("pre-roll camera exited code=%s; restarting ring", proc.poll())
            self._ring_proc = None
        else:
            log.warning("pre-roll camera is not running; restarting ring")
        # 旧片段时间戳中断且文件名会从 seg-000000 重新开始，必须先清空避免拼接串帧
        for segment in self._segments():
            try:
                segment.unlink()
            except OSError as exc:
                log.warning("could not remove stale ring segment %s: %s", segment, exc)
        self._finish_log()
        self._start_ring()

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
                stderr=self._log_handle)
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
            self._started = True
            self._last_ring_restart_at = time.monotonic()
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
            self._session_spool = []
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
            chosen = list(dict.fromkeys(self._session_spool + chosen))
            chosen.sort(key=lambda p: p.name)
            path = self._concat(chosen, work)
            self._session_work = None
            self._session_base_name = None
            self._session_spool = []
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
            self._started = False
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
        self._restart_stop = threading.Event()

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def startup(self) -> None:
        with self._lock:
            if self._closed or self.running:
                return
            self.fallback._configure()
            self._log_handle = open("/tmp/yuandianome-microphone-ring.log", "ab")
            self._spawn_capture_locked()
            self._thread = threading.Thread(target=self._pump, name="microphone-preroll-pump",
                                           daemon=True)
            self._thread.start()
            log.info("pre-roll microphone pid=%s", self._proc.pid)

    def _spawn_capture_locked(self) -> None:
        cmd = [self.fallback.arecord, "-D", self.fallback.device,
               "-f", "S16_LE", "-r", str(self.sample_rate),
               "-c", str(self.channels), "-t", "raw", "-"]
        log.info("pre-roll microphone start: %s", " ".join(cmd))
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=self._log_handle, bufsize=-1)

    def _pump(self) -> None:
        while not self._closed:
            proc = self._proc
            if proc is None or proc.stdout is None:
                break
            try:
                while not self._closed and proc.poll() is None:
                    chunk = proc.stdout.read(self.chunk_bytes)
                    if not chunk:
                        break
                    with self._lock:
                        self._buf.append(chunk)
                        if self._sink is not None:
                            self._sink.write(chunk)
            except Exception:
                log.exception("pre-roll microphone reader failed")
            if self._closed:
                break
            with self._lock:
                if self._proc is proc:
                    self._proc = None
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            if self._restart_stop.wait(1.0) or self._closed:
                break
            try:
                with self._lock:
                    if self._closed:
                        break
                    self.fallback._configure()
                    self._spawn_capture_locked()
                    log.warning("pre-roll microphone capture restarted pid=%s", self._proc.pid)
            except Exception:
                log.exception("could not restart pre-roll microphone")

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
            self._restart_stop.set()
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
