from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
import unittest
import shutil
import uuid
from yuandianome.storage import FileStore

from yuandianome.events import Event
from yuandianome.plugins.upload_http import UploadHttpPlugin
from yuandianome.upload import ChunkedHttpUploader, UploadError

_TMP = Path(__file__).resolve().parent.parent / ".test_tmp"
_TMP.mkdir(exist_ok=True)


class RecordingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, fail_first=0):
        super().__init__(("127.0.0.1", 0), Handler)
        self.records = []
        self.fail_first = fail_first
        self.lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        data = bytearray()
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                left = size
                while left:
                    part = self.rfile.read(left)
                    if not part:
                        break
                    data.extend(part)
                    left -= len(part)
                self.rfile.read(2)
            chunked = True
        else:
            data = bytearray(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            chunked = False
        with self.server.lock:
            seq = len(self.server.records)
            self.server.records.append({"data": bytes(data), "headers": dict(self.headers),
                                        "path": self.path, "chunked": chunked})
        status = 500 if seq < self.server.fail_first else 201
        self.send_response(status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok" if status == 201 else b"no")

    def log_message(self, *args):
        pass


class StreamingHttpUploadTests(unittest.TestCase):
    def setUp(self):
        self.servers = []
        self.path = _TMP / ("upload-%s-%s.mp4" % (self._testMethodName, os.getpid()))
        self.data = os.urandom(131000)
        self.path.write_bytes(self.data)

    def tearDown(self):
        for s in self.servers:
            s.shutdown()
            s.server_close()
        try:
            self.path.unlink()
        except OSError:
            pass

    def serve(self, fail_first=0):
        s = RecordingServer(fail_first=fail_first)
        t = threading.Thread(target=s.serve_forever, daemon=True)
        t.start()
        self.servers.append(s)
        return s

    def test_restart_uploads_published_clip_without_saved_event(self):
        server = self.serve()
        root = Path(__file__).resolve().parent.parent / ".test_tmp" / uuid.uuid4().hex
        root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, root)
        store = FileStore(root / 'records', root / 'work')
        store.track_uploads = True
        clip = store.publish(store.work_dir, 'sid-restart', self.path, {})
        for _ in range(2):
            plugin = UploadHttpPlugin({
                'url': 'http://127.0.0.1:%d/upload' % server.server_address[1],
                'queue_path': str(root / 'queue.json'), 'status_path': str(root / 'status.json')})
            plugin.records_dir = store.records_dir
            plugin.startup()
            try:
                self.assertTrue(plugin.wait_until_idle(5))
            finally:
                plugin.shutdown()
            self.assertEqual(len(server.records), 1)
        self.assertEqual(server.records[0]['data'], self.data)
        self.assertEqual(server.records[0]['headers']['X-Session-Id'], 'sid-restart')
        self.assertFalse(clip.with_suffix('.mp4.pending').exists())

    def test_chunked_upload_preserves_bytes_and_headers(self):
        s = self.serve()
        url = "http://127.0.0.1:%d/upload?token=abc" % s.server_address[1]
        up = ChunkedHttpUploader(url, headers={"Authorization": "Bearer t"},
                                  chunk_bytes=9999, timeout_s=3)
        r = up.upload_file(self.path, extra_headers={"Idempotency-Key": "sid-1"})
        self.assertEqual(r.status, 201)
        self.assertEqual(r.bytes_sent, len(self.data))
        self.assertEqual(r.chunks, 14)
        rec = s.records[0]
        self.assertTrue(rec["chunked"])
        self.assertEqual(rec["data"], self.data)
        self.assertEqual(rec["path"], "/upload?token=abc")
        self.assertEqual(rec["headers"].get("Authorization"), "Bearer t")
        self.assertEqual(rec["headers"].get("Content-Type"), "video/mp4")
        self.assertEqual(rec["headers"].get("Idempotency-Key"), "sid-1")

    def test_http_error_raises_upload_error(self):
        s = self.serve(fail_first=1)
        up = ChunkedHttpUploader("http://127.0.0.1:%d/u" % s.server_address[1],
                                  timeout_s=3, chunk_bytes=4096)
        with self.assertRaises(UploadError):
            up.upload_file(self.path)

    def test_session_saved_event_uploads_in_background_and_writes_status(self):
        s = self.serve()
        q = _TMP / ("upload-queue-%s.json" % self._testMethodName)
        st = _TMP / ("upload-status-%s.json" % self._testMethodName)
        for p in (q, st):
            try:
                p.unlink()
            except OSError:
                pass
        plugin = UploadHttpPlugin({
            "url": "http://127.0.0.1:%d/upload" % s.server_address[1],
            "headers": {"X-Client": "board"}, "device_sn": "test-board-1",
            "chunk_bytes": 4096, "timeout_s": 3,
            "max_attempts": 1, "retry_base_s": 0.01,
            "queue_path": str(q), "status_path": str(st)})
        plugin.startup()
        try:
            plugin.on_event(Event("session.saved", 1.0, {
                "session_id": "sid-1", "path": str(self.path)}))
            self.assertTrue(plugin.wait_until_idle(5))
            deadline = time.monotonic() + 2
            status = {}
            while time.monotonic() < deadline:
                status = json.loads(st.read_text())
                if status.get("last_result") == "ok":
                    break
                time.sleep(0.02)
            self.assertEqual(status.get("last_result"), "ok")
            self.assertEqual(status.get("last_bytes"), len(self.data))
            self.assertEqual(status.get("pending"), 0)
            self.assertEqual(s.records[0]["data"], self.data)
            self.assertEqual(s.records[0]["headers"].get("X-Client"), "board")
            self.assertEqual(s.records[0]["headers"].get("X-Ome-Device-Sn"), "test-board-1")
            self.assertEqual(s.records[0]["headers"].get("X-Session-Id"), "sid-1")
            self.assertEqual(s.records[0]["headers"].get("X-Filename"), self.path.name)
            self.assertEqual(json.loads(q.read_text())["jobs"], [])
        finally:
            plugin.shutdown()
            for p in (q, st):
                try:
                    p.unlink()
                except OSError:
                    pass

    def test_failed_upload_is_retried_until_success(self):
        s = self.serve(fail_first=1)
        q = _TMP / ("upload-retry-q-%s.json" % self._testMethodName)
        st = _TMP / ("upload-retry-s-%s.json" % self._testMethodName)
        plugin = UploadHttpPlugin({
            "url": "http://127.0.0.1:%d/upload" % s.server_address[1],
            "chunk_bytes": 4096, "timeout_s": 3, "max_attempts": 3,
            "retry_base_s": 0.02, "retry_max_s": 0.05,
            "queue_path": str(q), "status_path": str(st)})
        plugin.startup()
        try:
            plugin.on_event(Event("session.saved", 1.0, {
                "session_id": "sid-retry", "path": str(self.path)}))
            self.assertTrue(plugin.wait_until_idle(5))
            self.assertEqual(len(s.records), 2)
            self.assertEqual(s.records[-1]["data"], self.data)
            status = json.loads(st.read_text())
            self.assertEqual(status["last_result"], "ok")
            self.assertEqual(status["last_attempts"], 2)
        finally:
            plugin.shutdown()
            for p in (q, st):
                try:
                    p.unlink()
                except OSError:
                    pass

    def test_failed_job_moves_behind_ready_uploads(self):
        s = self.serve(fail_first=1)
        q = _TMP / ("upload-fair-q-%s.json" % self._testMethodName)
        st = _TMP / ("upload-fair-s-%s.json" % self._testMethodName)
        plugin = UploadHttpPlugin({
            "url": "http://127.0.0.1:%d/upload" % s.server_address[1],
            "chunk_bytes": 4096, "timeout_s": 3, "max_attempts": 3,
            "retry_base_s": 0.4, "retry_max_s": 0.4,
            "queue_path": str(q), "status_path": str(st)})
        plugin.startup()
        try:
            second_path = _TMP / ("upload-fair-second-%s.mp4" % self._testMethodName)
            second_path.write_bytes(self.data)
            plugin.on_event(Event("session.saved", 1.0, {
                "session_id": "sid-fails-once", "path": str(self.path)}))
            plugin.on_event(Event("session.saved", 1.0, {
                "session_id": "sid-ready", "path": str(second_path)}))
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline and len(s.records) < 2:
                time.sleep(0.01)
            self.assertGreaterEqual(len(s.records), 2)
            self.assertEqual(s.records[1]["headers"].get("X-Session-Id"), "sid-ready")
            self.assertTrue(plugin.wait_until_idle(5))
        finally:
            plugin.shutdown()
            for p in (q, st):
                try:
                    p.unlink()
                except OSError:
                    pass
            try:
                second_path.unlink()
            except OSError:
                pass

    def test_empty_url_is_idle_and_does_not_queue(self):
        plugin = UploadHttpPlugin({"url": "", "queue_path": str(_TMP / "unused-q.json")})
        plugin.startup()
        plugin.on_event(Event("session.saved", 1.0, {
            "session_id": "sid-none", "path": str(self.path)}))
        plugin.shutdown()
        self.assertIsNone(plugin._thread)
        self.assertEqual(plugin._jobs, [])

    def test_pending_queue_resumes_after_restart(self):
        s = self.serve()
        q = _TMP / ("upload-resume-q-%s.json" % self._testMethodName)
        st = _TMP / ("upload-resume-s-%s.json" % self._testMethodName)
        q.write_text(json.dumps({"jobs": [
            {"session_id": "sid-persisted", "path": str(self.path), "attempts": 4}
        ]}), encoding="utf-8")
        plugin = UploadHttpPlugin({
            "url": "http://127.0.0.1:%d/upload" % s.server_address[1],
            "chunk_bytes": 8192, "timeout_s": 3, "max_attempts": 5,
            "queue_path": str(q), "status_path": str(st)})
        plugin.startup()
        try:
            self.assertTrue(plugin.wait_until_idle(5))
            self.assertEqual(len(s.records), 1)
            self.assertEqual(s.records[0]["data"], self.data)
            status = json.loads(st.read_text())
            self.assertEqual(status["last_result"], "ok")
            self.assertEqual(status["last_session_id"], "sid-persisted")
            self.assertEqual(status["last_attempts"], 5)
            self.assertEqual(json.loads(q.read_text())["jobs"], [])
        finally:
            plugin.shutdown()
            for p in (q, st):
                try:
                    p.unlink()
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
