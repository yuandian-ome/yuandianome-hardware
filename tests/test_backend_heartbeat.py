from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from yuandianome.device_settings import save_device_settings
from yuandianome.events import DOOR_CLOSED, DOOR_OPENED, Event
from yuandianome.identity import read_board_serial
from yuandianome.plugins.heartbeat_http import HeartbeatHttpPlugin, parse_iw_signal
from yuandianome.plugins.registry import PluginRegistry


_TMP = Path(__file__).resolve().parent.parent / ".test_tmp"
_TMP.mkdir(exist_ok=True)


class RecordingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, status=200, response_code=0, response_data=None):
        super().__init__(("127.0.0.1", 0), HeartbeatHandler)
        self.status = status
        self.response_code = response_code
        self.response_data = response_data
        self.records = []
        self.lock = threading.Lock()


class HeartbeatHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        with self.server.lock:
            self.server.records.append({
                "path": self.path,
                "headers": dict(self.headers),
                "body": raw,
            })
        message = "设备不存在" if self.server.response_code else ""
        payload = json.dumps({"code": self.server.response_code, "msg": message,
                              "data": self.server.response_data}).encode("utf-8")
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class HeartbeatHttpPluginTests(unittest.TestCase):
    def setUp(self):
        self.servers = []
        self.tmp_path = _TMP / ("heartbeat-%s-%s.json" % (self._testMethodName, uuid.uuid4().hex))

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        try:
            self.tmp_path.unlink()
        except OSError:
            pass
        for suffix in (".bound", ".bound.tmp", ".tmp", ".settings.json", ".settings.json.tmp"):
            try:
                Path(str(self.tmp_path) + suffix).unlink()
            except OSError:
                pass

    def serve(self, status=200, response_code=0, response_data=None):
        server = RecordingServer(status=status, response_code=response_code,
                                 response_data=response_data)
        self.servers.append(server)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    def make_plugin(self, server, **overrides):
        settings = {
            "url": "http://127.0.0.1:%d/app-api/ome/device/events" % server.server_address[1],
            "device_sn": "be9045c51a6fdca2",
            "secret": "local-dev-secret",
            "tenant_id": "1",
            "interval_s": 0.05,
            "timeout_s": 1.0,
            "retry_base_s": 0.05,
            "retry_max_s": 0.1,
            "power": "wall_usb",
            "firmware": "test-firmware",
            "status_path": str(self.tmp_path),
            "bound_state_path": str(self.tmp_path) + ".bound",
            "settings_path": str(self.tmp_path) + ".settings.json",
        }
        settings.update(overrides)
        return HeartbeatHttpPlugin(settings)

    def wait_for_records(self, server, count, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with server.lock:
                if len(server.records) >= count:
                    return True
            time.sleep(0.01)
        return False

    def wait_for_event(self, server, event_type, timeout=2.0, start=0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with server.lock:
                records = server.records[start:]
            for record in records:
                payload = json.loads(record["body"].decode("utf-8"))
                if payload.get("type") == event_type:
                    return payload
            time.sleep(0.01)
        return None

    def event_types(self, server, start=0):
        with server.lock:
            records = server.records[start:]
        return [json.loads(r["body"].decode("utf-8")).get("type") for r in records]

    def test_door_events_report_and_respect_alert_door_switch(self):
        server = self.serve()
        plugin = self.make_plugin(server, interval_s=10.0)
        plugin._read_wifi_signal = lambda: None
        plugin.startup()
        try:
            self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
            self.assertIsNotNone(self.wait_for_event(server, "power"))
            plugin.on_event(Event(DOOR_OPENED, 1.0, {"session_id": "sess-1"}))
            opened = self.wait_for_event(server, "door_opened")
            self.assertIsNotNone(opened)
            self.assertEqual(opened["sessionNo"], "sess-1")
            self.assertEqual(opened["deviceSn"], "be9045c51a6fdca2")
            plugin.on_event(Event(DOOR_CLOSED, 2.0, {"session_id": "sess-1"}))
            closed = self.wait_for_event(server, "door_closed")
            self.assertIsNotNone(closed)
            self.assertEqual(closed["sessionNo"], "sess-1")
            time.sleep(0.2)
            self.assertNotIn("abnormal_open", self.event_types(server))

            plugin.apply_device_settings({"alertDoor": False})
            with server.lock:
                mark = len(server.records)
            plugin.on_event(Event(DOOR_OPENED, 3.0, {"session_id": "sess-2"}))
            time.sleep(0.25)
            self.assertNotIn("door_opened", self.event_types(server, mark))
            self.assertNotIn("abnormal_open", self.event_types(server, mark))
        finally:
            plugin.shutdown()

    def test_power_and_last_gasp_reporting_respects_alert_power(self):
        server = self.serve()
        plugin = self.make_plugin(server, interval_s=10.0)
        plugin._read_wifi_signal = lambda: None
        plugin.startup()
        try:
            self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
            power = self.wait_for_event(server, "power")
            self.assertIsNotNone(power)
            self.assertEqual(power["power"], "wall_usb")
            self.assertTrue(plugin.report_last_gasp())
            last_gasp = self.wait_for_event(server, "last_gasp")
            self.assertIsNotNone(last_gasp)
        finally:
            plugin.shutdown()

    def test_alert_power_switch_off_suppresses_power_and_last_gasp(self):
        server = self.serve()
        save_device_settings(Path(str(self.tmp_path) + ".settings.json"),
                             {"alertPower": False})
        plugin = self.make_plugin(server, interval_s=10.0)
        plugin._read_wifi_signal = lambda: None
        plugin.startup()
        try:
            self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
            self.assertFalse(plugin.report_last_gasp())
            time.sleep(0.15)
            self.assertNotIn("power", self.event_types(server))
            self.assertNotIn("last_gasp", self.event_types(server))
        finally:
            plugin.shutdown()

    def test_heartbeat_payload_headers_and_status_file(self):
        server = self.serve()
        plugin = self.make_plugin(server)
        plugin._read_wifi_signal = lambda: -50
        plugin.startup()
        try:
            self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
            self.assertTrue(self.wait_for_records(server, 1))
            with server.lock:
                record = server.records[0]
            self.assertEqual(record["path"], "/app-api/ome/device/events")
            headers = {key.lower(): value for key, value in record["headers"].items()}
            self.assertEqual(headers.get("x-ome-device-secret"), "local-dev-secret")
            self.assertEqual(headers.get("tenant-id"), "1")
            payload = json.loads(record["body"].decode("utf-8"))
            self.assertEqual(payload["deviceSn"], "be9045c51a6fdca2")
            self.assertNotIn("deviceId", payload)
            self.assertEqual(payload["type"], "heartbeat")
            self.assertEqual(payload["zone"], "cold_front")
            self.assertEqual(payload["power"], "wall_usb")
            self.assertEqual(payload["firmware"], "test-firmware")
            self.assertEqual(payload["signal"], -50)
            self.assertTrue(payload["eventId"].startswith("heartbeat-be9045c51a6fdca2-"))
            self.assertRegex(payload["deviceTime"], r"^\d{4}-\d{2}-\d{2}T.*Z$")
            self.assertNotIn("secret", payload)
            status = json.loads(self.tmp_path.read_text(encoding="utf-8"))
            self.assertEqual(status["device_sn"], "be9045c51a6fdca2")
            self.assertEqual(status["last_result"], "ok")
            self.assertIsNotNone(status["last_ok_epoch"])
        finally:
            plugin.shutdown()
        self.assertFalse(plugin._thread.is_alive())

    def test_heartbeat_response_settings_are_stored(self):
        server = self.serve(response_data={"settings": {
            "broadcast": "off", "nightMute": False, "alertDoor": False,
            "alertPower": True,
            "imageConsent": False, "voiceConsent": True, "roommateAck": True,
        }})
        plugin = self.make_plugin(server)
        plugin._read_wifi_signal = lambda: -50
        plugin.startup()
        try:
            self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
            deadline = time.monotonic() + 2.0
            settings = plugin.get_device_settings()
            while time.monotonic() < deadline and settings.get("broadcast") != "off":
                time.sleep(0.01)
                settings = plugin.get_device_settings()
            self.assertEqual(settings["broadcast"], "off")
            self.assertFalse(settings["nightMute"])
            self.assertFalse(settings["imageConsent"])
            self.assertTrue(settings["voiceConsent"])
            self.assertTrue(settings["alertPower"])
            saved = json.loads((Path(str(self.tmp_path) + ".settings.json"))
                               .read_text(encoding="utf-8"))
            self.assertEqual(saved["broadcast"], "off")
            self.assertFalse(saved["alertDoor"])
            self.assertTrue(saved["roommateAck"])
        finally:
            plugin.shutdown()

    def test_board_serial_reader_handles_device_tree_nul(self):
        serial_file = _TMP / ("serial-%s" % uuid.uuid4().hex)
        serial_file.write_bytes(b"be9045c51a6fdca2\x00")
        try:
            self.assertEqual(read_board_serial([str(serial_file)]), "be9045c51a6fdca2")
            self.assertEqual(read_board_serial([str(serial_file) + ".missing"]), "")
        finally:
            serial_file.unlink()

    def test_iw_signal_parser(self):
        self.assertEqual(parse_iw_signal("Connected to aa:bb:cc:dd:ee:ff (on wlan0)\n"
                                         "\tSSID: 1603\n\tsignal: -50 dBm\n"), -50)
        self.assertEqual(parse_iw_signal("Not connected."), None)
        self.assertEqual(parse_iw_signal(""), None)

    def test_failed_heartbeat_retries_without_blocking(self):
        server = self.serve(status=500)
        plugin = self.make_plugin(server, retry_base_s=0.05, retry_max_s=0.1)
        plugin.startup()
        try:
            self.assertTrue(self.wait_for_records(server, 2))
            self.assertGreaterEqual(plugin._failures, 1)
            status = json.loads(self.tmp_path.read_text(encoding="utf-8"))
            self.assertEqual(status["last_result"], "error")
            self.assertIn("HTTP 500", status["last_error"])
        finally:
            plugin.shutdown()

    def test_unbound_device_triggers_wifi_reset_only_once(self):
        server = self.serve(response_code=0)
        plugin = self.make_plugin(server, interval_s=0.05, retry_base_s=0.05, retry_max_s=0.1)
        plugin._read_wifi_signal = lambda: None
        calls = []

        class Done:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return Done()

        with patch("yuandianome.plugins.heartbeat_http.subprocess.run", side_effect=fake_run):
            plugin.startup()
            try:
                self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
                self.assertTrue(plugin._was_bound)
                server.response_code = 1020001005
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if any("yuandianome.wifi_provision" in c for c in calls):
                        break
                    time.sleep(0.01)
                time.sleep(0.2)
                reset_calls = [c for c in calls if "yuandianome.wifi_provision" in c]
                restart_calls = [c for c in calls if c and c[0] == "/etc/init.d/S99zwifimgr"]
                self.assertEqual(len(reset_calls), 1)
                self.assertEqual(len(restart_calls), 1)
                self.assertTrue(plugin._unbind_reset_done)
                self.assertFalse(plugin._was_bound)
            finally:
                plugin.shutdown()

    def test_never_bound_sn_does_not_reset_wifi(self):
        server = self.serve(response_code=1020001005)
        plugin = self.make_plugin(server, interval_s=0.05, retry_base_s=0.05, retry_max_s=0.1)
        plugin._read_wifi_signal = lambda: None
        calls = []
        with patch("yuandianome.plugins.heartbeat_http.subprocess.run",
                   side_effect=lambda cmd, *a, **k: calls.append(cmd)):
            plugin.startup()
            try:
                self.assertTrue(self.wait_for_records(server, 2))
                time.sleep(0.1)
                self.assertEqual(calls, [])
                self.assertFalse(plugin._was_bound)
                self.assertFalse(plugin._unbind_reset_done)
            finally:
                plugin.shutdown()

    def test_new_release_id_resets_without_successful_heartbeat_then_does_not_loop(self):
        """The add-then-unbind-before-first-heartbeat race seen on the real board."""
        server = self.serve(response_code=1020001005, response_data={"releaseId": 2})
        plugin = self.make_plugin(server, interval_s=0.05, retry_base_s=0.05, retry_max_s=0.1)
        plugin._read_wifi_signal = lambda: None
        # Simulate the state after a previous admin-delete reset: never had a
        # successful heartbeat since that reset, same reset flag already used.
        plugin._was_bound = False
        plugin._unbind_reset_done = True
        plugin._handled_release_id = "1"
        calls = []

        class Done:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(cmd, *args, **kwargs):
            calls.append(list(cmd))
            return Done()

        with patch("yuandianome.plugins.heartbeat_http.subprocess.run", side_effect=fake_run):
            plugin.startup()
            try:
                self.assertTrue(self.wait_for_records(server, 3))
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and not calls:
                    time.sleep(0.01)
                time.sleep(0.2)
                reset_calls = [c for c in calls if "yuandianome.wifi_provision" in c]
                restart_calls = [c for c in calls if c and c[0] == "/etc/init.d/S99zwifimgr"]
                self.assertEqual(len(reset_calls), 1, calls)
                self.assertEqual(len(restart_calls), 1, calls)
                self.assertEqual(plugin._handled_release_id, "2")
                self.assertFalse(plugin._was_bound)
                saved = json.loads((Path(str(self.tmp_path) + ".bound")).read_text(encoding="utf-8"))
                self.assertEqual(saved.get("handled_release_id"), "2")
                self.assertFalse(saved.get("was_bound"))
            finally:
                plugin.shutdown()

    def test_same_release_id_after_reset_does_not_repeat_reset(self):
        server = self.serve(response_code=1020001005, response_data={"releaseId": 2})
        plugin = self.make_plugin(server, interval_s=0.05, retry_base_s=0.05, retry_max_s=0.1)
        plugin._read_wifi_signal = lambda: None
        plugin._was_bound = False
        plugin._handled_release_id = "2"
        plugin._unbind_reset_done = True
        calls = []
        with patch("yuandianome.plugins.heartbeat_http.subprocess.run",
                   side_effect=lambda cmd, *a, **k: calls.append(cmd)):
            plugin.startup()
            try:
                self.assertTrue(self.wait_for_records(server, 2))
                time.sleep(0.1)
                self.assertEqual(calls, [])
            finally:
                plugin.shutdown()

    def test_generic_device_not_found_does_not_reset_even_after_bound(self):
        server = self.serve(response_code=0)
        plugin = self.make_plugin(server, interval_s=0.05, retry_base_s=0.05, retry_max_s=0.1)
        plugin._read_wifi_signal = lambda: None
        calls = []
        with patch("yuandianome.plugins.heartbeat_http.subprocess.run",
                   side_effect=lambda cmd, *a, **k: calls.append(cmd)):
            plugin.startup()
            try:
                self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
                self.assertTrue(plugin._was_bound)
                server.response_code = 1020001000
                self.assertTrue(self.wait_for_records(server, 2))
                time.sleep(0.1)
                self.assertEqual(calls, [])
                self.assertTrue(plugin._was_bound)
                self.assertFalse(plugin._unbind_reset_done)
            finally:
                plugin.shutdown()

    def test_heartbeat_reports_diagnostics_for_self_check(self):
        server = self.serve()

        class Stub:
            def __init__(self, **attrs):
                self.__dict__.update(attrs)

        class Manager:
            def __init__(self):
                self.capabilities = {
                    "distance": Stub(latest_distance_cm=lambda: 3),
                    "camera": Stub(running=True, recorder=Stub(pre_roll_s=4.0)),
                    "microphone": Stub(running=False, recorder=Stub(pre_roll_s=4.0)),
                }
                self.by_id = {"speaker_alsa": Stub(aplay="aplay")}

            def get(self, capability):
                return self.capabilities.get(capability)

        plugin = self.make_plugin(server)
        plugin.manager = Manager()
        plugin._read_wifi_signal = lambda: -62
        plugin._read_storage_pct = lambda: 73
        with patch("yuandianome.plugins.heartbeat_http.shutil.which",
                   return_value="/usr/bin/aplay"):
            plugin.startup()
            try:
                self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
                self.assertTrue(self.wait_for_records(server, 1))
                with server.lock:
                    payload = json.loads(server.records[0]["body"].decode("utf-8"))
                self.assertEqual(payload["tofCm"], 3)
                self.assertEqual(payload["storagePct"], 73)
                self.assertEqual(payload["cameraStatus"], "normal")
                self.assertEqual(payload["micStatus"], "abnormal")
                self.assertEqual(payload["speakerStatus"], "normal")
            finally:
                plugin.shutdown()

    def test_heartbeat_omits_unknown_plugin_status_without_manager(self):
        server = self.serve()
        plugin = self.make_plugin(server)
        plugin._read_wifi_signal = lambda: None
        plugin.startup()
        try:
            self.assertTrue(plugin.wait_for_first_heartbeat(2.0))
            self.assertTrue(self.wait_for_records(server, 1))
            with server.lock:
                payload = json.loads(server.records[0]["body"].decode("utf-8"))
            for key in ("cameraStatus", "micStatus", "speakerStatus", "tofCm"):
                self.assertNotIn(key, payload)
        finally:
            plugin.shutdown()

    def test_plugin_is_discovered_and_default_entry_is_disabled(self):
        registry = PluginRegistry().discover()
        self.assertIn("heartbeat_http", registry.ids())
        from yuandianome.config import default_plugin_entries
        entries = {entry.id: entry for entry in default_plugin_entries()}
        self.assertIn("heartbeat_http", entries)
        self.assertFalse(entries["heartbeat_http"].enabled)


if __name__ == "__main__":
    unittest.main()
