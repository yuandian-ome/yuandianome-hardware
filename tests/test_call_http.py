"""Tests for the real-time call plugin (camera frames + speaker talkback)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from yuandianome.config import default_plugin_entries
from yuandianome.plugins.call_http import CallHttpPlugin
from yuandianome.plugins.registry import PluginRegistry


class FakeMediaScripts:
    def __init__(self, directory: Path):
        self.ffmpeg = directory / "fake_ffmpeg.py"
        self.ffmpeg.write_text(
            "import sys, time\n"
            "out = sys.stdout.buffer\n"
            "frame = b'\\xff\\xd8' + (b'\\x01' * 160) + b'\\xff\\xd9'\n"
            "while True:\n"
            "    out.write(frame)\n"
            "    out.flush()\n"
            "    time.sleep(0.04)\n",
            encoding="utf-8",
        )
        self.aplay = directory / "fake_aplay.py"
        self.aplay.write_text(
            "import os, sys\n"
            "path = sys.argv[1]\n"
            "with open(path, 'ab') as fh:\n"
            "    while True:\n"
            "        chunk = os.read(0, 4096)\n"
            "        if not chunk:\n"
            "            break\n"
            "        fh.write(chunk)\n"
            "        fh.flush()\n",
            encoding="utf-8",
        )
        self.audio_out = directory / "played.pcm"


class FakeCallServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.lock = threading.Lock()
        self.pending_calls = deque()
        self.frames = []
        self.audio_chunks = deque()
        self.ended = False
        self.accepted = False
        self.device_end_payloads = []
        self.incoming_requests = 0
        super().__init__(("127.0.0.1", 0), FakeCallHandler)


class FakeCallHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, payload, status=200):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _parse(self):
        parsed = urlsplit(self.path)
        return parsed.path, parse_qs(parsed.query)

    def do_GET(self):
        server = self.server
        path, query = self._parse()
        if path.endswith("/ome/call/device/incoming"):
            with server.lock:
                server.incoming_requests += 1
                if server.pending_calls:
                    call_id = server.pending_calls.popleft()
                    data = {"callId": call_id, "status": "ringing"}
                else:
                    data = None
            if data is None:
                time.sleep(0.2)
            self._send_json({"code": 0, "data": data})
            return
        if path.endswith("/ome/call/device/audio/next"):
            deadline = time.monotonic() + min(float(query.get("timeout", ["100"])[0]) / 1000.0, 0.5)
            while True:
                with server.lock:
                    if server.audio_chunks:
                        chunk = server.audio_chunks.popleft()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("X-Ome-Call-Status", "failed" if server.ended else "active")
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    if server.ended:
                        self.send_response(204)
                        self.send_header("X-Ome-Call-Status", "ended")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                if time.monotonic() >= deadline:
                    self.send_response(204)
                    self.send_header("X-Ome-Call-Status", "active")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                time.sleep(0.02)
        if path.endswith("/ome/call/device/state"):
            with server.lock:
                status = "ended" if server.ended else "active"
            self._send_json({"code": 0, "data": {"status": status, "error": None}})
            return
        self._send_json({"code": 404, "msg": "not found"}, status=404)

    def do_POST(self):
        server = self.server
        path, _ = self._parse()
        body = self._read_body()
        if path.endswith("/ome/call/device/accept"):
            with server.lock:
                server.accepted = True
            self._send_json({"code": 0, "data": {"status": "active"}})
            return
        if path.endswith("/ome/call/device/frame"):
            with server.lock:
                server.frames.append(body)
            self._send_json({"code": 0, "data": True})
            return
        if path.endswith("/ome/call/device/end"):
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except ValueError:
                payload = {}
            with server.lock:
                server.device_end_payloads.append(payload)
            self._send_json({"code": 0, "data": {"status": "ended"}})
            return
        self._send_json({"code": 404, "msg": "not found"}, status=404)


class CallHttpPluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ome-call-test-")
        self.tmpdir = Path(self.tmp.name)
        self.server = FakeCallServer()
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.media = FakeMediaScripts(self.tmpdir)
        self.plugin = CallHttpPlugin({
            "base_url": "http://127.0.0.1:%d/app-api" % self.server.server_address[1],
            "secret": "unit-test-secret",
            "device_sn": "testsn",
            "status_path": str(self.tmpdir / "call-status.json"),
            "poll_timeout_s": 2.0,
            "audio_poll_timeout_s": 0.3,
            "request_timeout_s": 3.0,
            "stop_grace_s": 0.5,
        })
        self.plugin._build_ffmpeg_command = lambda: [sys.executable, str(self.media.ffmpeg)]
        self.plugin._build_aplay_command = lambda *args: [
            sys.executable, str(self.media.aplay), str(self.media.audio_out),
        ]

    def tearDown(self):
        self.plugin.shutdown()
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)
        self.tmp.cleanup()

    def wait_until(self, predicate, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.03)
        return False

    def test_plugin_is_discovered_and_disabled_by_default(self):
        registry = PluginRegistry().discover()
        self.assertIn("call_http", registry.ids())
        entries = {entry.id: entry for entry in default_plugin_entries()}
        self.assertIn("call_http", entries)
        self.assertFalse(entries["call_http"].enabled)
        self.assertEqual(entries["call_http"].settings.get("base_url"), "")

    def test_media_commands_prefer_low_latency(self):
        plugin = CallHttpPlugin({
            "rtsp_url": "rtsp://127.0.0.1/live/0",
            "fps": 4, "frame_width": 640, "jpeg_quality": 7,
        })
        ffmpeg = plugin._build_ffmpeg_command()
        self.assertIn("nobuffer", ffmpeg)
        self.assertIn("low_delay", ffmpeg)
        self.assertEqual(ffmpeg[ffmpeg.index("-i") + 1], "rtsp://127.0.0.1/live/0")
        aplay = plugin._build_aplay_command()
        self.assertIn("--buffer-time=240000", aplay)
        self.assertIn("--period-time=20000", aplay)
        self.assertNotIn("--buffer-time=240000", plugin._build_aplay_command(False))

    def test_call_streams_frames_plays_audio_and_stops_on_hangup(self):
        pcm = b"\x01\x02\x03\x04" * 256
        self.server.audio_chunks.append(pcm)
        self.server.pending_calls.append("call-1")
        self.plugin.startup()

        self.assertTrue(self.wait_until(lambda: self.server.accepted), "device did not accept call")
        self.assertTrue(
            self.wait_until(lambda: len(self.server.frames) >= 2),
            "no camera frames uploaded",
        )
        self.assertTrue(
            self.wait_until(lambda: self.media.audio_out.exists()
                            and self.media.audio_out.stat().st_size >= len(pcm)),
            "audio was not piped to aplay",
        )
        self.assertEqual(self.media.audio_out.read_bytes(), pcm)
        # Every uploaded frame is a complete JPEG produced by the fake ffmpeg.
        frame = self.server.frames[0]
        self.assertTrue(frame.startswith(b"\xff\xd8"))
        self.assertTrue(frame.endswith(b"\xff\xd9"))

        with self.server.lock:
            self.server.ended = True
        self.assertTrue(
            self.wait_until(lambda: self.plugin._call_id is None),
            "call session did not stop after backend hangup",
        )
        self.assertTrue(
            self.wait_until(lambda: len(self.server.device_end_payloads) >= 1),
            "device did not report call end",
        )
        self.assertEqual(self.server.device_end_payloads[0].get("callId"), "call-1")
        self.assertEqual(self.server.device_end_payloads[0].get("reason"), "ended")
        self.assertTrue(self.wait_until(
            lambda: self.plugin._status.get("phase") == "idle"
            and self.plugin._status.get("active_call_id") == ""))
        status = json.loads(Path(self.plugin.status_path).read_text(encoding="utf-8"))
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["last_call_id"], "call-1")
        self.assertGreaterEqual(status["frames_sent"], 2)
        self.assertGreaterEqual(status["audio_bytes_played"], len(pcm))


if __name__ == "__main__":
    unittest.main()
