"""Tests for the open-door live MPEG-TS push plugin (stdlib only)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from yuandianome.events import DOOR_CLOSED, DOOR_OPENED, SESSION_FAILED, Event
from yuandianome.plugins.live_push_http import LivePushHttpPlugin
from yuandianome.plugins.registry import PluginRegistry


class FakeFfmpegScript:
    """A child process that behaves like the FFmpeg stdout side of the plugin."""

    def __init__(self, directory: Path):
        self.path = directory / "fake_live_ffmpeg.py"
        self.path.write_text(
            "import signal, sys, time\n"
            "stop = False\n"
            "def on_stop(signum, frame):\n"
            "    global stop\n"
            "    stop = True\n"
            "signal.signal(signal.SIGINT, on_stop)\n"
            "out = sys.stdout.buffer\n"
            "packet = bytes([0x47]) + bytes(187)\n"
            "while not stop:\n"
            "    try:\n"
            "        out.write(packet * 32)\n"
            "        out.flush()\n"
            "    except (BrokenPipeError, OSError):\n"
            "        break\n"
            "    time.sleep(0.01)\n",
            encoding="utf-8",
        )


class ChunkedRecordingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ChunkedHandler)
        self.put_started = threading.Event()
        self.put_data = threading.Event()
        self.put_done = threading.Event()
        self.requests = []
        self.response_body = {"code": 200, "data": {"file": "testsn/2026-12-25/test-session.ts"}}
        self.response_status = 201


class ChunkedHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_PUT(self):
        server = self.server
        server.put_started.set()
        length_text = self.headers.get("Transfer-Encoding", "")
        chunks = []
        if "chunked" in length_text.lower():
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";", 1)[0], 16)
                if size == 0:
                    # consume optional trailer and the final CRLF
                    while self.rfile.readline().strip():
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
                server.put_data.set()
        body = b"".join(chunks)
        parsed = urlsplit(self.path)
        server.requests.append({
            "path": parsed.path,
            "query": parse_qs(parsed.query),
            "headers": dict(self.headers.items()),
            "body": body,
        })
        payload = json.dumps(server.response_body).encode("utf-8")
        self.send_response(server.response_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        server.put_done.set()


class LivePushHttpPluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ome-live-test-")
        self.tmpdir = Path(self.tmp.name)
        self.server = ChunkedRecordingServer()
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.fake = FakeFfmpegScript(self.tmpdir)
        self.plugin = LivePushHttpPlugin({
            "url": "http://127.0.0.1:%d/api/live/stream" % self.server.server_address[1],
            "secret": "unit-test-secret",
            "device_sn": "testsn",
            "status_path": str(self.tmpdir / "live-push-status.json"),
        })
        self.plugin._build_command = lambda: [sys.executable, str(self.fake.path)]

    def tearDown(self):
        self.plugin.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)
        self.tmp.cleanup()

    def wait_until(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_plugin_is_discovered_and_disabled_by_default(self):
        registry = PluginRegistry().discover()
        self.assertIn("live_push_http", registry.ids())
        from yuandianome.config import default_plugin_entries
        entries = {entry.id: entry for entry in default_plugin_entries()}
        self.assertIn("live_push_http", entries)
        self.assertFalse(entries["live_push_http"].enabled)
        self.assertEqual(entries["live_push_http"].settings.get("url"), "")

    def test_door_opened_streams_then_door_closed_finishes(self):
        self.plugin.startup()
        self.plugin.on_event(Event(DOOR_OPENED, time.monotonic(), {"session_id": "test-session"}))
        self.assertTrue(self.server.put_started.wait(4), "plugin did not connect to endpoint")
        self.assertTrue(self.wait_until(lambda: len(self.server.requests) == 0))
        # Let the fake FFmpeg generate several chunks while the door is open.
        time.sleep(0.25)
        self.plugin.on_event(Event(DOOR_CLOSED, time.monotonic(), {"session_id": "test-session"}))
        self.assertTrue(self.server.put_done.wait(5), "upload did not finish after door.closed")
        self.assertTrue(self.wait_until(lambda: not self.plugin._sessions))
        self.assertEqual(len(self.server.requests), 1)
        req = self.server.requests[0]
        self.assertEqual(req["path"], "/api/live/stream")
        self.assertEqual(req["query"].get("deviceSn"), ["testsn"])
        self.assertEqual(req["query"].get("sessionId"), ["test-session"])
        self.assertEqual(req["headers"].get("X-Ome-Device-Secret"), "unit-test-secret")
        self.assertEqual(req["headers"].get("Content-Type"), "video/mp2t")
        self.assertGreater(len(req["body"]), 188)
        self.assertEqual(len(req["body"]) % 188, 0)
        status = json.loads(Path(self.plugin.status_path).read_text(encoding="utf-8"))
        self.assertEqual(status["last_result"], "ok")
        self.assertEqual(status["last_session_id"], "test-session")
        self.assertEqual(status["last_bytes"], len(req["body"]))
        self.assertEqual(status["last_http_status"], 201)
        self.assertIn("test-session.ts", status["last_cloud_path"])

    def test_session_failed_stops_stream(self):
        self.plugin.startup()
        self.plugin.on_event(Event(DOOR_OPENED, time.monotonic(), {"session_id": "fail-session"}))
        self.assertTrue(self.server.put_started.wait(4))
        self.assertTrue(self.server.put_data.wait(4), "fake FFmpeg produced no chunks before failure")
        self.plugin.on_event(Event(SESSION_FAILED, time.monotonic(), {"session_id": "fail-session"}))
        self.assertTrue(self.server.put_done.wait(5))
        self.assertTrue(self.wait_until(lambda: not self.plugin._sessions))

    def test_short_door_session_survives_a_slow_connection_handshake(self):
        original_open = self.plugin._open_connection

        def delayed_open():
            time.sleep(0.4)
            return original_open()

        self.plugin._open_connection = delayed_open
        self.plugin.startup()
        self.plugin.on_event(Event(DOOR_OPENED, time.monotonic(), {"session_id": "short-session"}))
        # Close before the delayed connection is established.  Capture must have
        # started immediately and its first chunks must be flushed after connect.
        time.sleep(0.15)
        self.plugin.on_event(Event(DOOR_CLOSED, time.monotonic(), {"session_id": "short-session"}))
        self.assertTrue(self.server.put_done.wait(5), "short session was not uploaded")
        self.assertTrue(self.wait_until(lambda: not self.plugin._sessions))
        self.assertEqual(len(self.server.requests), 1)
        self.assertGreater(len(self.server.requests[0]["body"]), 188)
        status = json.loads(Path(self.plugin.status_path).read_text(encoding="utf-8"))
        self.assertEqual(status["last_result"], "ok", status.get("last_error"))

    def test_no_stream_when_not_configured(self):
        p = LivePushHttpPlugin({"url": "", "secret": "", "device_sn": "testsn",
                                "status_path": str(self.tmpdir / "status.json")})
        p.startup()
        p.on_event(Event(DOOR_OPENED, time.monotonic(), {"session_id": "none"}))
        time.sleep(0.05)
        self.assertEqual(p._sessions, {})
        self.assertFalse(Path(p.status_path).exists())


if __name__ == "__main__":
    unittest.main()
