"""Door-session orchestration.

Depends only on the neutral protocols in interfaces.py.  It does not import
the VL53L1X driver, ALSA commands or ffmpeg command construction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Callable
import json
import logging
import os
from pathlib import Path
import shutil
import threading
import time

from .interfaces import CameraRecorder, DistanceReading, DistanceSource, FinalizeResult, MicrophoneRecorder
from .door import DoorEvent, DoorState, DoorStateMachine
from .events import (
    DOOR_CLOSED, DOOR_OPENED, Event, SESSION_FAILED, SESSION_SAVED, SESSION_STARTED,
)
from .storage import FileStore

log = logging.getLogger(__name__)


@dataclass
class ActiveSession:
    session_id: str
    work_dir: Path
    started_at: float
    started_epoch: float
    camera_started: bool = False
    microphone_started: bool = False
    errors: list[str] = field(default_factory=list)


class CaptureStart:
    """Start camera and microphone concurrently; record each side's result."""

    def __init__(self, camera, microphone, work_dir: Path, started_at: float):
        self.camera = camera
        self.microphone = microphone
        self.work_dir = Path(work_dir)
        self.started_at = started_at
        self.camera_started = False
        self.microphone_started = False
        self.errors: list[str] = []
        self.saw_candidate = False
        self._pending = 2
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._threads: list[threading.Thread] = []

    def begin(self) -> None:
        for name, device in (("camera", self.camera), ("microphone", self.microphone)):
            thread = threading.Thread(target=self._start_one, args=(name, device),
                                      name="capture-" + name, daemon=True)
            self._threads.append(thread)
            thread.start()

    def _start_one(self, name: str, device) -> None:
        try:
            device.start(self.work_dir)
            with self._lock:
                if name == "camera":
                    self.camera_started = True
                else:
                    self.microphone_started = True
        except Exception as exc:
            with self._lock:
                self.errors.append("%s: %s: %s" % (name, type(exc).__name__, exc))
            log.exception("%s start failed", name)
        finally:
            with self._lock:
                self._pending -= 1
                if self._pending == 0:
                    self._done.set()

    def wait(self) -> None:
        self._done.wait()
        for thread in self._threads:
            thread.join()


class YuandianomeController:
    def __init__(self, distance: DistanceSource, camera: CameraRecorder,
                 microphone: MicrophoneRecorder, finalizer, storage: FileStore,
                 detector: DoorStateMachine, max_record_s: float = 180.0,
                 status_path: str | None = None,
                 event_sink: Callable[[Event], None] | None = None,
                 status_interval_s: float = 5.0):
        self.distance = distance
        self.camera = camera
        self.microphone = microphone
        self.finalizer = finalizer
        self.storage = storage
        self.detector = detector
        self.max_record_s = float(max_record_s)
        self.status_path = Path(status_path) if status_path else None
        self.status_interval_s = max(1.0, float(status_interval_s))
        self.session: ActiveSession | None = None
        self.last_reading: DistanceReading | None = None
        self.last_event: str | None = None
        self.last_saved_path: str | None = None
        self.last_error: str | None = None
        self._last_status_at = 0.0
        self._event_sink = event_sink or (lambda _event: None)
        self._finalizer_threads: set[threading.Thread] = set()
        self._finalizer_lock = threading.Lock()
        # A raw distance above threshold starts a speculative capture before
        # the median+hold decision is complete. It is promoted to a session
        # when the door confirms, or stopped/deleted if the candidate clears.
        self._prearm: CaptureStart | None = None
        self._prearm_guard = False

    def _emit(self, name: str, at: float, **data) -> None:
        try:
            self._event_sink(Event(name, float(at), data))
        except Exception:
            log.exception("event sink failed for %s", name)

    # ---------- status ----------
    def status_dict(self) -> dict:
        s = self.session
        return {
            "state": self.detector.state.value,
            "recording": bool(s is not None),
            "prearm": bool(self._prearm is not None and s is None),
            "baseline_mm": self.detector.baseline_mm,
            "open_threshold_mm": self.detector.baseline_mm + self.detector.open_delta_mm,
            "close_threshold_mm": self.detector.baseline_mm + self.detector.close_delta_mm,
            "session": None if s is None else {
                "id": s.session_id, "work_dir": str(s.work_dir),
                "camera_started": s.camera_started, "microphone_started": s.microphone_started,
                "elapsed_s": None if s is None else round(max(0.0, time.monotonic() - s.started_at), 2),
            },
            "distance_mm": None if self.last_reading is None else self.last_reading.distance_mm,
            "distance_valid": False if self.last_reading is None else self.last_reading.valid,
            "distance_status": None if self.last_reading is None else self.last_reading.raw_status,
            "distance_error": None if self.last_reading is None else self.last_reading.error,
            "distance_sensors": [
                {
                    "name": sample.name,
                    "bus_path": sample.bus_path,
                    "address": sample.address,
                    "valid": sample.valid,
                    "distance_mm": sample.distance_mm,
                    "raw_status": sample.raw_status,
                    "error": sample.error,
                    "baseline_mm": sample.baseline_mm,
                }
                for sample in (getattr(self.last_reading, "sensors", ()) or ())
            ],
            "last_median_mm": self.detector.last_median_mm,
            "last_event": self.last_event,
            "last_saved_path": self.last_saved_path,
            "last_error": self.last_error,
            "updated_epoch": time.time(),
        }

    def _write_status(self, force: bool = False, now: float | None = None) -> None:
        if self.status_path is None:
            return
        now = time.monotonic() if now is None else now
        if not force and (now - self._last_status_at) < self.status_interval_s:
            return
        self._last_status_at = now
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_suffix(self.status_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self.status_dict(), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.status_path)
        except Exception as exc:
            log.warning("could not write status file: %s", exc)

    # ---------- session lifecycle ----------
    def _make_session_id(self, wall: float) -> str:
        base = time.strftime("%Y%m%d-%H%M%S", time.gmtime(wall))
        ms = int((wall % 1.0) * 1000)
        return "%s-%03d" % (base, ms)

    def _begin_session(self, event: DoorEvent) -> None:
        if self.session is not None:
            log.warning("opened event while a session is active; ignored")
            return
        wall = time.time()
        sid = self._make_session_id(wall)
        prearmed = self._prearm
        self._prearm = None
        if prearmed is not None:
            # The capture processes were already launched from this work_dir
            # as soon as the raw distance crossed the threshold.
            launch = prearmed
            work = launch.work_dir
        else:
            try:
                work = self.storage.new_work_dir(sid)
            except Exception as exc:
                self.last_error = "cannot create work directory: %s" % exc
                log.error(self.last_error)
                self._emit(SESSION_FAILED, event.at, session_id=sid,
                           reason="work_dir_failed", error=self.last_error)
                self._write_status(force=True)
                return
            launch = CaptureStart(self.camera, self.microphone, work, event.at)
            launch.begin()
        s = ActiveSession(sid, work, event.at, wall)
        self.session = s
        log.info("SESSION START id=%s distance_median=%s mm baseline=%.1f mm prearmed=%s",
                 sid, event.median_mm, self.detector.baseline_mm,
                 prearmed is not None)
        # Emitted before waiting for capture startup, so an output plugin can
        # react immediately (its own handler must be non-blocking).
        self._emit(DOOR_OPENED, event.at, session_id=sid,
                   median_mm=event.median_mm, baseline_mm=self.detector.baseline_mm)
        # Publish "recording" immediately at confirmation. The startup
        # threads may still finish a few tens of milliseconds later.
        self._write_status(force=True, now=event.at)
        launch.wait()
        s.camera_started = launch.camera_started
        s.microphone_started = launch.microphone_started
        s.errors.extend(launch.errors)
        if not s.camera_started and not s.microphone_started:
            self.last_error = "both camera and microphone failed to start"
            log.error(self.last_error)
            self._emit(SESSION_FAILED, event.at, session_id=sid,
                       reason="capture_start_failed", error=self.last_error)
            self.session = None
        else:
            self._emit(SESSION_STARTED, event.at, session_id=sid, work_dir=str(work),
                       camera_started=s.camera_started,
                       microphone_started=s.microphone_started, errors=list(s.errors))
        self.last_event = "session_started"
        self._write_status(force=True)

    # ---------- speculative pre-arm ----------
    def _maybe_start_prearm(self, reading: DistanceReading, at: float) -> None:
        threshold = self.detector.baseline_mm + self.detector.open_delta_mm
        valid = bool(reading.valid and reading.distance_mm is not None)
        low = valid and reading.distance_mm <= self.detector.baseline_mm + self.detector.close_delta_mm
        if low:
            self._prearm_guard = False
        if (self.session is not None or self._prearm is not None or self._prearm_guard
                or self.detector.state is not DoorState.CLOSED):
            return
        if not valid or reading.distance_mm <= threshold:
            return
        self._prearm_guard = True
        try:
            work = self.storage.new_work_dir("prearm-%d" % time.time_ns())
        except Exception as exc:
            log.warning("could not create pre-arm work dir: %s", exc)
            return
        launch = CaptureStart(self.camera, self.microphone, work, at)
        self._prearm = launch
        launch.begin()
        log.info("PREARM start raw_mm=%s threshold=%.1fmm work=%s",
                 reading.distance_mm, threshold, work)

    def _check_prearm(self, reading: DistanceReading, at: float) -> None:
        launch = self._prearm
        if launch is None or self.session is not None:
            return
        if self.detector.open_candidate:
            launch.saw_candidate = True
            return
        valid = bool(reading.valid and reading.distance_mm is not None)
        still_high = valid and reading.distance_mm > (
            self.detector.baseline_mm + self.detector.open_delta_mm)
        if launch.saw_candidate or not still_high:
            self._cancel_prearm(at, "not_confirmed")

    def _cancel_prearm(self, at: float, reason: str) -> None:
        launch = self._prearm
        self._prearm = None
        if launch is None:
            return
        log.info("PREARM cancel reason=%s age=%.2fs",
                 reason, max(0.0, at - launch.started_at))
        launch.wait()
        try:
            self.microphone.abort()
        except Exception:
            log.exception("microphone abort failed while cancelling pre-arm")
        try:
            self.camera.abort()
        except Exception:
            log.exception("camera abort failed while cancelling pre-arm")
        shutil.rmtree(launch.work_dir, ignore_errors=True)
        self.last_event = "prearm_cancelled"
        self._write_status(force=True, now=at)

    def _finish_session(self, reason: str, at: float) -> None:
        s = self.session
        if s is None:
            return
        log.info("SESSION STOP id=%s reason=%s", s.session_id, reason)
        # Microphone first, per desired behavior, then close the camera recording.
        audio_path = None
        video_path = None
        try:
            audio_path = self.microphone.stop()
        except Exception as exc:
            s.errors.append("microphone stop: %s: %s" % (type(exc).__name__, exc))
            log.exception("microphone stop failed")
        try:
            video_path = self.camera.stop()
        except Exception as exc:
            s.errors.append("camera stop: %s: %s" % (type(exc).__name__, exc))
            log.exception("camera stop failed")

        # Both capture processes are now closed; an output plugin may safely
        # play a prompt without it being recorded by this session.
        self._emit(DOOR_CLOSED, at, session_id=s.session_id, reason=reason,
                   median_mm=self.detector.last_median_mm)
        ended_wall = time.time()
        metadata = {
            "session_id": s.session_id,
            "started_epoch": s.started_epoch,
            "ended_epoch": ended_wall,
            "door_open_duration_s": round(max(0.0, at - s.started_at), 3),
            "end_reason": reason,
            "baseline_mm": self.detector.baseline_mm,
            "open_delta_mm": self.detector.open_delta_mm,
            "close_delta_mm": self.detector.close_delta_mm,
            "camera_started": s.camera_started,
            "microphone_started": s.microphone_started,
            "video_recorded": bool(video_path and video_path.exists()),
            "audio_recorded": bool(audio_path and audio_path.exists()),
            "errors": list(s.errors),
        }
        # Detach the closed session immediately so the 10 Hz sensor loop remains
        # responsive while ffmpeg and publication work runs in the background.
        self.session = None
        self._write_status(force=True)
        worker = threading.Thread(
            target=self._finalize_and_publish,
            args=(s, metadata, at),
            name="finalize-" + s.session_id,
            daemon=True,
        )
        with self._finalizer_lock:
            self._finalizer_threads.add(worker)
        worker.start()

    def _finalize_and_publish(self, s: ActiveSession, metadata: dict, at: float) -> None:
        try:
            result: FinalizeResult = self.finalizer.finalize(s.work_dir)
        except Exception as exc:
            error = "finalize raised %s: %s" % (type(exc).__name__, exc)
            result = FinalizeResult(None, None, None, error)
            log.exception("session finalizer raised; keeping raw work dir %s", s.work_dir)
        metadata["finalize_error"] = result.error
        if result.path:
            metadata["media_duration_s"] = result.duration_s
            try:
                saved = self.storage.publish(s.work_dir, s.session_id, result.path, metadata)
                self.last_saved_path = str(saved)
                self.last_error = None
                self.last_event = "session_saved"
                log.info("SESSION SAVED id=%s path=%s size=%d door_open=%.2fs media_duration=%.2fs",
                         s.session_id, saved, saved.stat().st_size,
                         metadata["door_open_duration_s"], metadata["media_duration_s"] or 0.0)
                self._emit(SESSION_SAVED, at, session_id=s.session_id, path=str(saved),
                           size_bytes=saved.stat().st_size,
                           media_duration_s=metadata["media_duration_s"],
                           door_open_duration_s=metadata["door_open_duration_s"],
                           end_reason=metadata["end_reason"])
                try:
                    shutil.rmtree(s.work_dir)
                except OSError as exc:
                    log.warning("could not delete work dir %s: %s", s.work_dir, exc)
            except Exception as exc:
                self.last_error = "publish failed: %s: %s" % (type(exc).__name__, exc)
                self.last_event = "session_publish_failed"
                self._emit(SESSION_FAILED, at, session_id=s.session_id,
                           reason="publish_failed", error=self.last_error)
                log.exception("publish failed; keeping raw work dir %s", s.work_dir)
        else:
            self.last_error = result.error or "finalize failed"
            self.last_event = "session_finalize_failed"
            self._emit(SESSION_FAILED, at, session_id=s.session_id,
                       reason="finalize_failed", error=self.last_error)
            log.error("SESSION FINALIZE FAILED id=%s error=%s (raw files kept in %s)",
                      s.session_id, self.last_error, s.work_dir)
        self._write_status(force=True)
        with self._finalizer_lock:
            self._finalizer_threads.discard(threading.current_thread())

    def wait_for_finalizers(self, timeout: float = 5.0) -> None:
        """Wait for detached finalize jobs, primarily for orderly shutdown/tests."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._finalizer_lock:
                workers = list(self._finalizer_threads)
            if not workers:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            for worker in workers:
                worker.join(min(remaining, 0.1))

    # ---------- public loop entry points ----------
    def handle(self, reading: DistanceReading, now: float | None = None) -> DoorEvent | None:
        at = float(reading.timestamp if now is None else now)
        self.last_reading = reading
        self._maybe_start_prearm(reading, at)
        event = self.detector.update(reading, at)
        if event is not None:
            log.info("DOOR EVENT %s reason=%s median_mm=%s state=%s",
                     event.kind, event.reason, event.median_mm, self.detector.state.value)
            if event.kind == "opened":
                self._begin_session(event)
            elif event.kind == "closed":
                self._finish_session(event.reason, event.at)
        if self._prearm is not None and self.session is None:
            self._check_prearm(reading, at)
        if self.session is not None and (at - self.session.started_at) >= self.max_record_s:
            forced = self.detector.force_end(at, "max_record_s")
            if forced is not None:
                log.warning("recording reached max_record_s=%.1fs; saving and waiting for door return",
                            self.max_record_s)
                self._finish_session(forced.reason, forced.at)
        self._write_status(now=at)
        return event

    def shutdown(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self.session is not None:
            self.detector.force_end(now, "service_shutdown")
            self._finish_session("service_shutdown", now)
        if self._prearm is not None:
            self._cancel_prearm(now, "service_shutdown")
        self.wait_for_finalizers()
        self._write_status(force=True, now=now)
