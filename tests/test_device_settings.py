from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from yuandianome.device_settings import (
    DEFAULT_DEVICE_SETTINGS, alert_enabled, broadcast_mode, door_events_enabled,
    door_prompt_allowed, load_device_settings, night_mute_active,
    normalize_device_settings, save_device_settings, vision_playback_allowed,
)
from yuandianome.events import Event
from yuandianome.plugins.speaker_alsa import AlsaSpeakerPlugin


def _epoch_at(hour: int) -> float:
    return time.mktime((2026, 1, 1, hour, 0, 0, 0, 0, -1))


class DeviceSettingsHelperTests(unittest.TestCase):
    def test_defaults_cover_all_categories(self):
        self.assertEqual(DEFAULT_DEVICE_SETTINGS["broadcast"], "expiry")
        self.assertTrue(DEFAULT_DEVICE_SETTINGS["nightMute"])
        self.assertTrue(DEFAULT_DEVICE_SETTINGS["alertDoor"])
        self.assertTrue(DEFAULT_DEVICE_SETTINGS["alertPower"])
        self.assertNotIn("alertAbnormal", DEFAULT_DEVICE_SETTINGS)
        self.assertTrue(DEFAULT_DEVICE_SETTINGS["imageConsent"])
        self.assertFalse(DEFAULT_DEVICE_SETTINGS["voiceConsent"])
        self.assertFalse(DEFAULT_DEVICE_SETTINGS["roommateAck"])

    def test_normalize_validates_types_and_merges(self):
        merged = normalize_device_settings({
            "broadcast": "bogus",
            "nightMute": 0,
            "imageConsent": False,
            "voiceConsent": 1,
        }, {"broadcast": "off", "nightMute": True, "alertDoor": False})
        self.assertEqual(merged["broadcast"], "off")
        self.assertFalse(merged["nightMute"])
        self.assertFalse(merged["alertDoor"])
        self.assertFalse(merged["imageConsent"])
        self.assertTrue(merged["voiceConsent"])

        cleaned = normalize_device_settings({"broadcast": "normal", "unknown": 1})
        self.assertEqual(cleaned["broadcast"], "normal")
        self.assertNotIn("unknown", cleaned)
        self.assertEqual(broadcast_mode(None), "normal")

    def test_save_and_load_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "device-settings.json"
            self.assertTrue(save_device_settings(path, {"broadcast": "quiet", "imageConsent": False}))
            loaded = load_device_settings(path)
            self.assertEqual(loaded["broadcast"], "quiet")
            self.assertFalse(loaded["imageConsent"])
            self.assertIn("updated_epoch", path.read_text(encoding="utf-8"))
            missing = load_device_settings(Path(tmp) / "missing.json")
            self.assertEqual(missing["broadcast"], "expiry")

    def test_alert_switch_mapping_and_door_event_gate(self):
        self.assertTrue(alert_enabled(None, "door_open_timeout"))
        self.assertTrue(alert_enabled(DEFAULT_DEVICE_SETTINGS, "offline"))
        self.assertFalse(alert_enabled({"alertDoor": False}, "door_open_timeout"))
        self.assertFalse(alert_enabled({"alertPower": False}, "offline"))
        self.assertTrue(alert_enabled({"alertPower": False}, "unknown_type"))
        self.assertTrue(door_events_enabled({"alertDoor": True}))
        self.assertFalse(door_events_enabled({"alertDoor": False}))
        self.assertTrue(door_events_enabled(None))

    def test_night_mute_and_broadcast_policy(self):
        self.assertTrue(night_mute_active({"nightMute": True}, _epoch_at(23)))
        self.assertTrue(night_mute_active({"nightMute": True}, _epoch_at(6)))
        self.assertFalse(night_mute_active({"nightMute": True}, _epoch_at(12)))
        self.assertFalse(night_mute_active({"nightMute": False}, _epoch_at(23)))
        self.assertFalse(night_mute_active(None, _epoch_at(23)))

        day = _epoch_at(12)
        night = _epoch_at(23)
        self.assertTrue(door_prompt_allowed({"broadcast": "normal", "nightMute": False}, day))
        self.assertTrue(door_prompt_allowed({"broadcast": "expiry", "nightMute": False}, day))
        self.assertTrue(door_prompt_allowed({"broadcast": "normal", "nightMute": True}, day))
        self.assertFalse(door_prompt_allowed({"broadcast": "quiet", "nightMute": False}, day))
        self.assertFalse(door_prompt_allowed({"broadcast": "off", "nightMute": False}, day))
        self.assertFalse(door_prompt_allowed({"broadcast": "expiry", "nightMute": True}, night))
        self.assertTrue(door_prompt_allowed({"broadcast": "expiry", "nightMute": False}, night))
        self.assertTrue(door_prompt_allowed(None, night))

        self.assertFalse(vision_playback_allowed({"broadcast": "off", "nightMute": False}, day))
        self.assertFalse(vision_playback_allowed({"broadcast": "quiet", "nightMute": False}, day))
        self.assertTrue(vision_playback_allowed({"broadcast": "expiry", "nightMute": False}, day))
        self.assertFalse(vision_playback_allowed({"broadcast": "normal", "nightMute": True}, night))


class SpeakerSettingsGateTests(unittest.TestCase):
    def test_speaker_muted_by_broadcast_off_and_respects_night_mute(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "door.wav"
            wav.write_bytes(b"RIFF")
            settings_file = Path(tmp) / "device-settings.json"
            save_device_settings(settings_file, {
                "broadcast": "off", "nightMute": False,
            })
            plugin = AlsaSpeakerPlugin({
                "aplay": "aplay",
                "device": "hw:0,0",
                "sounds": {"door_opened": str(wav)},
                "device_settings_path": str(settings_file),
            })
            with patch("yuandianome.plugins.speaker_alsa.subprocess.Popen") as popen:
                plugin.on_event(Event("door_opened", 1.0, {}))
                popen.assert_not_called()

                save_device_settings(settings_file, {
                    "broadcast": "normal", "nightMute": False,
                })
                plugin.on_event(Event("door_opened", 2.0, {}))
                popen.assert_called_once()

            plugin2 = AlsaSpeakerPlugin({
                "aplay": "aplay",
                "device": "hw:0,0",
                "sounds": {"door_opened": str(wav)},
                "device_settings_path": str(Path(tmp) / "missing.json"),
            })
            with patch("yuandianome.plugins.speaker_alsa.subprocess.Popen") as popen:
                plugin2.on_event(Event("door_opened", 3.0, {}))
                popen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
