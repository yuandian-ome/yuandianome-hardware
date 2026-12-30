import json
from pathlib import Path
import shutil
import unittest
import uuid
import subprocess
from unittest.mock import Mock, patch

from yuandianome.camera import RtspCameraRecorder
from yuandianome.microphone import AlsaMicrophoneRecorder
from yuandianome.plugins.live_push_http import LivePushHttpPlugin

from yuandianome.config import AppConfig, PluginEntry
from yuandianome.events import Event
from yuandianome.plugins.base import Plugin
from yuandianome.plugins.registry import (
    PluginError, PluginManager, PluginRegistry,
)
from yuandianome.plugins.speaker_alsa import AlsaSpeakerPlugin

_TMP = Path(__file__).resolve().parent.parent / ".test_tmp"
_TMP.mkdir(exist_ok=True)


class TestPlugin(Plugin):
    plugin_id = "test.echo"
    capability = "test.cap"

    def __init__(self, settings=None):
        super().__init__(settings)
        self.seen = []
        self.started = False
        self.stopped = False

    def startup(self):
        self.started = True

    def on_event(self, event):
        self.seen.append(event.name)

    def shutdown(self):
        self.stopped = True


class OtherPlugin(Plugin):
    plugin_id = "test.duplicate"
    capability = "test.cap"


class RaisingPlugin(Plugin):
    plugin_id = "test.raise"

    def on_event(self, event):
        raise RuntimeError("plugin failed")


class DummyProc:
    returncode = None

    def __init__(self):
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class PluginFrameworkTests(unittest.TestCase):
    def test_forced_shutdown_waits_after_kill(self):
        for device in (RtspCameraRecorder(), AlsaMicrophoneRecorder(), AlsaSpeakerPlugin()):
            with self.subTest(device=type(device).__name__):
                proc = Mock()
                device._proc = proc
                proc.poll.return_value = None
                proc.wait.side_effect = [subprocess.TimeoutExpired('capture', 1), -9]
                if isinstance(device, AlsaSpeakerPlugin):
                    device.shutdown()
                else:
                    device.abort()
                proc.kill.assert_called_once()
                self.assertEqual(proc.wait.call_count, 2)

    def test_live_push_watchdog_reaps_killed_process(self):
        plugin = LivePushHttpPlugin()
        plugin.stop_grace_s = 0
        proc = Mock()
        proc.poll.return_value = None
        plugin._watch_ffmpeg(proc, Mock())
        proc.kill.assert_called_once()
        proc.wait.assert_called_once_with(timeout=2.0)

    def test_builtin_plugins_are_auto_discovered(self):
        registry = PluginRegistry().discover()
        for plugin_id in ("distance_vl53l1x", "camera_rtsp",
                          "microphone_alsa", "speaker_alsa", "upload_http"):
            self.assertIn(plugin_id, registry.ids())
        self.assertEqual(registry.class_for("distance_vl53l1x").capability, "distance")
        self.assertEqual(registry.class_for("camera_rtsp").capability, "camera")
        self.assertEqual(registry.class_for("microphone_alsa").capability, "microphone")
        self.assertIsNone(registry.class_for("speaker_alsa").capability)
        self.assertIsNone(registry.class_for("upload_http").capability)

    def test_load_start_event_publish_and_shutdown(self):
        registry = PluginRegistry()
        registry.register(TestPlugin)
        manager = PluginManager(registry).load(
            [PluginEntry("test.echo", True, {"hello": "世界"})]).startup()
        plugin = manager.require("test.cap")
        self.assertEqual(plugin.settings["hello"], "世界")
        manager.emit(Event("door.opened", 1.0, {"session_id": "s1"}))
        self.assertEqual(plugin.seen, ["door.opened"])
        plugin.publish("keyword.detected", keyword="原点")
        self.assertEqual(plugin.seen, ["door.opened", "keyword.detected"])
        manager.shutdown()
        self.assertTrue(plugin.stopped)
        self.assertIsNone(manager.get("test.cap"))

    def test_one_bad_event_handler_does_not_break_others(self):
        registry = PluginRegistry()
        registry.register(TestPlugin)
        registry.register(RaisingPlugin)
        manager = PluginManager(registry).load([
            PluginEntry("test.echo", True, {}),
            PluginEntry("test.raise", True, {}),
        ]).startup()
        manager.emit(Event("tick", 2.0, {}))
        self.assertEqual(manager.require("test.cap").seen, ["tick"])

    def test_missing_and_duplicate_capability_are_reported(self):
        registry = PluginRegistry()
        registry.register(TestPlugin)
        registry.register(OtherPlugin)
        manager = PluginManager(registry).load([
            PluginEntry("test.echo", True, {}),
            PluginEntry("test.duplicate", True, {}),
        ]).startup()
        self.assertIn("test.duplicate", manager.failures)
        self.assertIs(manager.require("test.cap").__class__, TestPlugin)
        with self.assertRaises(PluginError):
            PluginManager(registry).load([]).require("nope")

    def test_disabled_plugin_is_not_constructed_or_started(self):
        registry = PluginRegistry()
        registry.register(TestPlugin)
        manager = PluginManager(registry).load([
            PluginEntry("test.echo", False, {})]).startup()
        self.assertEqual(manager.active_ids(), [])
        self.assertEqual(manager.by_id, {})

    def test_unknown_enabled_plugin_is_an_error_without_stopping_others(self):
        registry = PluginRegistry()
        registry.register(TestPlugin)
        manager = PluginManager(registry).load([
            PluginEntry("does_not_exist", True, {}),
            PluginEntry("test.echo", True, {}),
        ]).startup()
        self.assertIn("does_not_exist", manager.failures)
        self.assertEqual(manager.active_ids(), ["test.echo"])

    def test_legacy_and_new_config_both_map_to_plugins(self):
        d = _TMP / ("plugin_cfg_" + uuid.uuid4().hex)
        d.mkdir()
        try:
            legacy = {
                "distance": {"bus_path": "/dev/i2c-9"},
                "camera": {"rtsp_url": "rtsp://example/live/0"},
                "microphone": {"adc_gain": 2},
                "door": {"open_delta_mm": 55},
            }
            p = d / "legacy.json"
            p.write_text(json.dumps(legacy), encoding="utf-8")
            cfg = AppConfig.load(p)
            by_id = {e.id: e for e in cfg.plugins}
            self.assertEqual(by_id["distance_vl53l1x"].settings["bus_path"], "/dev/i2c-9")
            self.assertEqual(by_id["camera_rtsp"].settings["rtsp_url"], "rtsp://example/live/0")
            self.assertTrue(by_id["microphone_alsa"].enabled)
            self.assertFalse(by_id["speaker_alsa"].enabled)
            self.assertEqual(cfg.door.open_delta_mm, 55)
            p2 = d / "new.json"
            p2.write_text(cfg.to_json(), encoding="utf-8")
            cfg2 = AppConfig.load(p2)
            self.assertEqual([e.id for e in cfg2.plugins], [e.id for e in cfg.plugins])
            self.assertEqual(cfg2.door.open_delta_mm, 55)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class SpeakerPluginTests(unittest.TestCase):
    def test_event_mapping_starts_aplay_without_blocking(self):
        d = _TMP / ("speaker_" + uuid.uuid4().hex)
        d.mkdir()
        try:
            wav = d / "open.wav"
            wav.write_bytes(b"RIFF")
            plugin = AlsaSpeakerPlugin({
                "aplay": "aplay", "device": "hw:0,0",
                "sounds": {"door.opened": str(wav)},
            })
            proc = DummyProc()
            with patch("yuandianome.plugins.speaker_alsa.subprocess.Popen",
                       return_value=proc) as p:
                plugin.on_event(Event("door.opened", 1.0, {}))
            p.assert_called_once_with(
                ["aplay", "-q", "-D", "hw:0,0", str(wav)],
                stdout=-3, stderr=-3)
            self.assertIs(plugin._proc, proc)
            plugin.shutdown()
            self.assertTrue(proc.terminated)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_unmapped_events_and_missing_files_are_ignored(self):
        plugin = AlsaSpeakerPlugin({"sounds": {"session.saved": "/no/such/file.wav"}})
        with patch("yuandianome.plugins.speaker_alsa.subprocess.Popen") as p:
            plugin.on_event(Event("door.opened", 1.0, {}))
            plugin.on_event(Event("session.saved", 1.0, {}))
        p.assert_not_called()

    def test_default_speaker_mapping_has_distinct_open_and_close_prompts(self):
        from yuandianome.config import DEFAULT_SPEAKER_SETTINGS

        sounds = DEFAULT_SPEAKER_SETTINGS["sounds"]
        self.assertEqual(set(sounds), {"door.opened", "door.closed"})
        self.assertTrue(sounds["door.opened"].endswith("/door_open.wav"))
        self.assertTrue(sounds["door.closed"].endswith("/door_closed.wav"))
        self.assertNotEqual(sounds["door.opened"], sounds["door.closed"])
        self.assertEqual(DEFAULT_SPEAKER_SETTINGS["when"],
                         {"door.closed": {"reason": "distance_returned"}})
        for path in sounds.values():
            self.assertTrue((Path(__file__).resolve().parent.parent /
                             "deploy" / "sounds" / Path(path).name).is_file())

    def test_close_chime_only_plays_for_real_door_close(self):
        d = _TMP / ("speaker_" + uuid.uuid4().hex)
        d.mkdir()
        try:
            wav = d / "closed.wav"
            wav.write_bytes(b"RIFF")
            plugin = AlsaSpeakerPlugin({
                "sounds": {"door.closed": str(wav)},
                "when": {"door.closed": {"reason": "distance_returned"}},
            })
            proc = DummyProc()
            with patch("yuandianome.plugins.speaker_alsa.subprocess.Popen",
                       return_value=proc) as p:
                plugin.on_event(Event("door.closed", 1.0, {"reason": "max_record_s"}))
                plugin.on_event(Event("door.closed", 2.0, {"reason": "service_shutdown"}))
                p.assert_not_called()
                plugin.on_event(Event("door.closed", 3.0, {"reason": "distance_returned"}))
                p.assert_called_once_with(
                    ["aplay", "-q", "-D", "hw:0,0", str(wav)],
                    stdout=-3, stderr=-3)
            plugin.shutdown()
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
