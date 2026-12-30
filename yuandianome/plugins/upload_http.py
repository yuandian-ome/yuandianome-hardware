"""Event plugin: stream-upload finalized session MP4 files to HTTP(S).

The handler only queues a job; a background worker does the network I/O so
door sampling and recording never wait for the network.  Pending jobs survive
service restarts through a small JSON queue file.  An upload is retried with
exponential backoff; success is any 2xx response.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time

from ..events import SESSION_SAVED
from ..identity import read_board_serial
from ..storage import sync_directory
from ..upload import ChunkedHttpUploader
from .base import Plugin

log = logging.getLogger(__name__)


class UploadHttpPlugin(Plugin):
    plugin_id = "upload_http"
    capability = None

    def __init__(self, settings=None):
        super().__init__(settings)
        s = self.settings
        self.url = str(s.get("url", "") or "").strip()
        self.headers = dict(s.get("headers") or {})
        device_sn = str(s.get("device_sn", "") or "").strip() or read_board_serial()
        if device_sn:
            self.headers.setdefault("X-Ome-Device-Sn", device_sn)
        service_secret = str(s.get("service_secret", "") or "").strip()
        if not service_secret:
            service_secret = os.environ.get("REPLAY_SERVICE_SECRET", "").strip()
        if service_secret:
            self.headers.setdefault("X-Ome-Replay-Secret", service_secret)
        self.timeout_s = float(s.get("timeout_s", 30.0))
        self.chunk_bytes = int(s.get("chunk_bytes", 65536))
        self.max_attempts = int(s.get("max_attempts", 5))
        self.retry_base_s = float(s.get("retry_base_s", 2.0))
        self.retry_max_s = float(s.get("retry_max_s", 60.0))
        self.queue_path = Path(s.get("queue_path", "/yuandianome/state/upload-queue.json"))
        self.status_path = Path(s.get("status_path", "/yuandianome/state/upload-status.json"))
        self._uploader: ChunkedHttpUploader | None = None
        self._cond = threading.Condition()
        self._stop_event = threading.Event()
        self._jobs: list[dict] = []
        self.records_dir: Path | None = None
        self._active: str | None = None
        self._thread: threading.Thread | None = None
        self._last_status: dict = {"last_result": "idle"}

    # ---------- persistence ----------
    def _load_queue(self) -> None:
        if not self.queue_path.exists():
            return
        try:
            data = json.loads(self.queue_path.read_text(encoding="utf-8"))
            jobs = data.get("jobs", data) if isinstance(data, dict) else data
            loaded = []
            for j in jobs:
                if isinstance(j, dict) and j.get("path") and j.get("session_id"):
                    j = dict(j)
                    j["attempts"] = max(0, int(j.get("attempts", 0)))
                    j["next_attempt_epoch"] = max(0.0, float(j.get("next_attempt_epoch", 0.0)))
                    loaded.append(j)
            self._jobs = loaded
            log.info("upload queue loaded: %d pending", len(self._jobs))
        except Exception as exc:
            log.warning("could not read upload queue %s: %s", self.queue_path, exc)

    def _save_queue_locked(self) -> bool:
        try:
            self.queue_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.queue_path.with_name(self.queue_path.name + ".tmp")
            with tmp.open('w', encoding='utf-8') as stream:
                json.dump({'jobs': self._jobs}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.queue_path)
            sync_directory(self.queue_path.parent)
            return True
        except Exception as exc:
            log.warning("could not save upload queue: %s", exc)
            return False

    def _recover_pending(self) -> None:
        if self.records_dir is None:
            return
        queued = {Path(job['path']).resolve() for job in self._jobs}
        markers = []
        for marker in self.records_dir.glob('????-??-??/yuandianome_*.mp4.pending'):
            path = marker.with_suffix('')
            if marker.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                continue
            session_id = path.stem.removeprefix('yuandianome_')
            if not session_id:
                continue
            if path.resolve() not in queued:
                self._jobs.append({'session_id': session_id, 'path': str(path),
                                   'enqueued_epoch': time.time(), 'attempts': 0})
                queued.add(path.resolve())
            markers.append(marker)
        if markers and self._save_queue_locked():
            for marker in markers:
                self._clear_marker(marker)

    @staticmethod
    def _clear_marker(marker: Path) -> None:
        try:
            marker.unlink(missing_ok=True)
            sync_directory(marker.parent)
        except OSError as exc:
            log.warning('could not clear upload marker %s: %s', marker, exc)

    def protected_upload_paths(self) -> list[Path]:
        """Files queued or currently uploading must survive storage quota pruning."""
        with self._cond:
            return [Path(job["path"]) for job in self._jobs if job.get("path")]

    def _write_status(self, **fields) -> None:
        with self._cond:
            self._last_status.update(fields)
            payload = dict(self._last_status)
            payload["pending"] = len(self._jobs)
            payload["active_session_id"] = self._active
            payload["updated_epoch"] = time.time()
            # Keep the whole read-modify-write inside the condition lock: the
            # event thread and upload worker can otherwise race on the shared
            # temp file (especially noticeable on Windows).  Status is tiny.
            try:
                self.status_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.status_path.with_name(self.status_path.name + ".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.status_path)
            except Exception as exc:
                log.warning("could not write upload status: %s", exc)

    # ---------- plugin lifecycle ----------
    def startup(self) -> None:
        if not self.url:
            log.info("upload_http: url is empty; uploader idle")
            return
        self._uploader = ChunkedHttpUploader(
            self.url, headers=self.headers, timeout_s=self.timeout_s,
            chunk_bytes=self.chunk_bytes,
            verify_tls=bool(self.settings.get("verify_tls", True)),
            method=str(self.settings.get("method", "POST")),
            content_type=str(self.settings.get("content_type", "video/mp4")))
        self._load_queue()
        self._recover_pending()
        self._write_status(last_result="idle", last_session_id=None, last_error=None)
        self._thread = threading.Thread(target=self._worker, name="upload-http", daemon=True)
        self._thread.start()
        log.info("upload_http: worker started pending=%d queue=%s", len(self._jobs),
                 self.queue_path)

    def on_event(self, event) -> None:
        if event.name != SESSION_SAVED or self._uploader is None:
            return
        path = str(event.data.get("path") or "")
        session_id = str(event.data.get("session_id") or Path(path).stem)
        if not path or not Path(path).is_file():
            log.warning("upload_http: session.saved has no readable file: %s", path)
            return
        job = {"session_id": session_id, "path": path,
               "enqueued_epoch": time.time(), "attempts": 0}
        with self._cond:
            if any(j.get("path") == path for j in self._jobs) or self._active == session_id:
                return
            self._jobs.append(job)
            if self._save_queue_locked() and self.records_dir is not None:
                self._clear_marker(Path(path).with_suffix('.mp4.pending'))
            self._write_status(last_result="queued", last_session_id=session_id,
                               last_error=None)
            self._cond.notify_all()
        log.info("UPLOAD QUEUED session=%s path=%s", session_id, path)

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            with self._cond:
                job = None
                while job is None and not self._stop_event.is_set():
                    now = time.time()
                    ready = next((item for item in self._jobs
                                  if float(item.get("next_attempt_epoch", 0.0)) <= now), None)
                    if ready is not None:
                        job = ready
                        self._active = job["session_id"]
                        break
                    delay = min((max(0.05, float(item.get("next_attempt_epoch", 0.0)) - now)
                                 for item in self._jobs), default=1.0)
                    self._cond.wait(min(delay, 1.0))
                if self._stop_event.is_set():
                    return
            path = Path(job["path"])
            if not path.is_file():
                self._drop_job(job, "file_missing")
                continue
            attempts = int(job.get("attempts", 0))
            if self.max_attempts > 0 and attempts >= self.max_attempts:
                self._drop_job(job, "max_attempts_exhausted")
                continue
            self._write_status(last_result="uploading", last_session_id=job["session_id"],
                               last_error=None)
            extra = {"Idempotency-Key": job["session_id"],
                     "X-Session-Id": job["session_id"],
                     "X-Filename": path.name,
                     "Content-Disposition": 'attachment; filename="%s"' % path.name}
            try:
                result = self._uploader.upload_file(path, extra_headers=extra)
            except Exception as exc:
                with self._cond:
                    job["attempts"] = int(job.get("attempts", 0)) + 1
                    attempts = job["attempts"]
                    exhausted = self.max_attempts > 0 and attempts >= self.max_attempts
                    if exhausted:
                        if job in self._jobs:
                            self._jobs.remove(job)
                    else:
                        delay = min(self.retry_max_s,
                                    self.retry_base_s * (2 ** min(attempts - 1, 20)))
                        job["next_attempt_epoch"] = time.time() + max(0.0, delay)
                        if job in self._jobs:
                            self._jobs.remove(job)
                        self._jobs.append(job)
                    self._active = None
                    self._save_queue_locked()
                    self._write_status(last_result="failed" if exhausted else "retrying",
                                       last_session_id=job["session_id"],
                                       last_error=str(exc), last_attempts=attempts)
                    self._cond.notify_all()
                log.warning("UPLOAD ERROR session=%s attempt=%d/%s: %s",
                            job["session_id"], attempts, self.max_attempts or "inf", exc)
                if exhausted:
                    self._publish("upload.failed", session_id=job["session_id"],
                                  error=str(exc), attempts=attempts)
                continue
            with self._cond:
                if job in self._jobs:
                    self._jobs.remove(job)
                self._active = None
                if self.records_dir is not None and path.with_suffix('.mp4.pending').exists():
                    self._clear_marker(path.with_suffix('.mp4.pending'))
                self._save_queue_locked()
                self._write_status(last_result="ok", last_session_id=job["session_id"],
                                   last_error=None, last_status=result.status,
                                   last_bytes=result.bytes_sent, last_chunks=result.chunks,
                                   last_elapsed_s=round(result.elapsed_s, 3),
                                   last_attempts=int(job.get("attempts", 0)) + 1)
                self._cond.notify_all()
            log.info("UPLOAD OK session=%s status=%d bytes=%d chunks=%d elapsed=%.2fs",
                     job["session_id"], result.status, result.bytes_sent,
                     result.chunks, result.elapsed_s)
            self._publish("upload.completed", session_id=job["session_id"],
                          status=result.status, bytes=result.bytes_sent)

    def _drop_job(self, job: dict, reason: str) -> None:
        with self._cond:
            if job not in self._jobs:
                return
            self._jobs.remove(job)
            self._active = None
            self._save_queue_locked()
            self._write_status(last_result="dropped", last_session_id=job["session_id"],
                               last_error=reason)
            self._cond.notify_all()
        log.error("UPLOAD DROPPED session=%s reason=%s", job["session_id"], reason)
        self._publish("upload.failed", session_id=job["session_id"], error=reason)

    def _publish(self, name: str, **data) -> None:
        try:
            self.publish(name, **data)
        except Exception:
            log.exception("could not publish %s", name)

    def wait_until_idle(self, timeout_s: float = 10.0) -> bool:
        """Testing/helper: wait until the queue has drained or timeout."""
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while self._jobs or self._active is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.2))
        return True

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=self.timeout_s + 1.0)


PLUGIN = UploadHttpPlugin
