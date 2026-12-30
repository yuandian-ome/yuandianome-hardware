import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from yuandianome.door import DoorState, DoorStateMachine
from yuandianome.interfaces import DistanceReading
from yuandianome.plugins.distance_vl53l1x import VL53L1XPlugin


class FakeSource:
    values = {}
    fail_open = set()

    def __init__(self, bus_path, address):
        if bus_path in self.fail_open:
            raise OSError("no sensor on " + bus_path)
        self.bus_path = bus_path
        self.address = address
        self.closed = False

    def read(self, timeout_s=0.25):
        valid, mm = self.values.get(self.bus_path, (True, 10))
        return DistanceReading(valid, mm if valid else None, 9 if valid else 0, 1.0)

    def close(self):
        self.closed = True


class DualDistanceTests(unittest.TestCase):
    def setUp(self):
        FakeSource.values = {}
        FakeSource.fail_open = set()
        self.patcher = patch("yuandianome.plugins.distance_vl53l1x.VL53L1XDistanceSource",
                             FakeSource)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_legacy_single_sensor_configuration_still_works(self):
        FakeSource.values["/dev/i2c-2"] = (True, 12)
        plugin = VL53L1XPlugin({"bus_path": "/dev/i2c-2", "address": 41})
        reading = plugin.read()
        self.assertEqual(reading.distance_mm, 12)
        self.assertEqual(reading.sensors[0].name, "distance")
        self.assertIsNone(reading.sensors[0].baseline_mm)
        plugin.finalize_baseline(12)
        self.assertEqual(plugin._baselines, (12.0,))
        plugin.shutdown()
        self.assertTrue(plugin.sources[0].closed)

    def test_two_buses_keep_same_address_and_use_each_own_baseline(self):
        FakeSource.values.update({"/dev/i2c-2": (True, 10), "/dev/i2c-1": (True, 30)})
        plugin = VL53L1XPlugin({"devices": [
            {"name": "left", "bus_path": "/dev/i2c-2", "address": 41},
            {"name": "right", "bus_path": "/dev/i2c-1", "address": 41},
        ]})
        for _ in range(3):
            self.assertEqual(plugin.read().distance_mm, 30)
        plugin.finalize_baseline(30)
        self.assertEqual(plugin._baselines, (10.0, 30.0))

        # Only the left sensor rises: its delta over its own baseline is used.
        FakeSource.values["/dev/i2c-2"] = (True, 40)
        FakeSource.values["/dev/i2c-1"] = (True, 32)
        reading = plugin.read()
        self.assertTrue(reading.valid)
        self.assertEqual(reading.distance_mm, 60)
        self.assertEqual([s.name for s in reading.sensors], ["left", "right"])
        self.assertEqual([s.baseline_mm for s in reading.sensors], [10.0, 30.0])

        # Only the right sensor rises: logical OR must still trigger it.
        FakeSource.values["/dev/i2c-2"] = (True, 10)
        FakeSource.values["/dev/i2c-1"] = (True, 91)
        self.assertEqual(plugin.read().distance_mm, 91)

        FakeSource.values["/dev/i2c-2"] = (False, 0)
        self.assertEqual(plugin.read().distance_mm, 91)
        FakeSource.values["/dev/i2c-1"] = (False, 0)
        missing = plugin.read()
        self.assertFalse(missing.valid)
        self.assertIn("left:", missing.error)
        self.assertIn("right:", missing.error)
        plugin.shutdown()

    def test_missing_second_sensor_does_not_disable_the_connected_sensor(self):
        FakeSource.values["/dev/i2c-2"] = (True, 10)
        FakeSource.fail_open.add("/dev/i2c-1")
        plugin = VL53L1XPlugin({"devices": [
            {"name": "left", "bus_path": "/dev/i2c-2", "address": 41},
            {"name": "right", "bus_path": "/dev/i2c-1", "address": 41},
        ]})
        self.assertIsNone(plugin.sources[1])
        reading = plugin.read()
        self.assertTrue(reading.valid)
        self.assertEqual(reading.distance_mm, 10)
        self.assertFalse(reading.sensors[1].valid)
        self.assertIn("no sensor", reading.sensors[1].error)
        plugin.finalize_baseline(10)
        self.assertEqual(plugin._baselines, (10.0, None))
        # The uncalibrated sensor stays excluded until the service is restarted
        # so it can take part in a proper closed-door baseline calibration.
        FakeSource.fail_open.clear()
        plugin._last_open_attempt[1] = -1e9
        FakeSource.values["/dev/i2c-1"] = (True, 30)
        reading = plugin.read()
        self.assertEqual(reading.distance_mm, 10)
        self.assertTrue(reading.sensors[1].valid)
        self.assertIsNone(reading.sensors[1].baseline_mm)
        plugin.shutdown()

    def test_fixed_baseline_applies_to_all_sensors_when_auto_is_disabled(self):
        FakeSource.values.update({"/dev/i2c-2": (True, 10), "/dev/i2c-1": (True, 30)})
        plugin = VL53L1XPlugin({"devices": [
            {"name": "left", "bus_path": "/dev/i2c-2", "address": 41},
            {"name": "right", "bus_path": "/dev/i2c-1", "address": 41},
        ]})
        plugin.finalize_baseline(14, calibrated=False)
        self.assertEqual(plugin._baselines, (14.0, 14.0))
        self.assertEqual(plugin.read().distance_mm, 30)
        plugin.shutdown()

    def test_either_door_opens_and_only_both_closed_stops_the_one_session(self):
        FakeSource.values.update({"/dev/i2c-2": (True, 10), "/dev/i2c-1": (True, 20)})
        plugin = VL53L1XPlugin({"devices": [
            {"name": "left", "bus_path": "/dev/i2c-2", "address": 41},
            {"name": "right", "bus_path": "/dev/i2c-1", "address": 41},
        ]})
        for _ in range(3):
            plugin.read()
        plugin.finalize_baseline(20)
        detector = DoorStateMachine(baseline_mm=20, open_delta_mm=60,
                                    close_delta_mm=30, open_hold_s=0.2,
                                    close_hold_s=0.2, window_samples=3)

        def feed(left, right, start, count=12):
            FakeSource.values["/dev/i2c-2"] = (True, left)
            FakeSource.values["/dev/i2c-1"] = (True, right)
            events = []
            now = start
            for _ in range(count):
                event = detector.update(plugin.read(), now)
                if event is not None:
                    events.append(event.kind)
                now += 0.1
            return events, now

        events, t = feed(10, 20, 0.0, 4)
        self.assertEqual(events, [])

        # Only the left door opens: one session starts.
        events, t = feed(71, 20, t)
        self.assertEqual(events, ["opened"])
        self.assertEqual(detector.state, DoorState.OPEN)

        # The other door opens while the first is already open: no new event.
        events, t = feed(71, 90, t)
        self.assertEqual(events, [])
        self.assertEqual(detector.state, DoorState.OPEN)

        # The first door closes while the second is still open: keep recording.
        events, t = feed(10, 90, t)
        self.assertEqual(events, [])
        self.assertEqual(detector.state, DoorState.OPEN)

        # Only when both doors are closed does the one session finish.
        events, t = feed(10, 20, t)
        self.assertEqual(events, ["closed"])
        self.assertEqual(detector.state, DoorState.CLOSED)
        plugin.shutdown()

    def test_sim_distance_file_overrides_sensors_and_calibrates_baseline(self):
        with tempfile.TemporaryDirectory() as d:
            sim = Path(d) / "sim-distance.json"
            sim.write_text(json.dumps({"distance_mm": 27}), encoding="utf-8")
            plugin = VL53L1XPlugin({
                "sim_distance_path": str(sim),
                "devices": [
                    {"name": "left", "bus_path": "/dev/i2c-2", "address": 41},
                    {"name": "right", "bus_path": "/dev/i2c-1", "address": 41},
                ],
            })
            for _ in range(20):
                reading = plugin.read()
            self.assertEqual(reading.distance_mm, 27.0)
            self.assertEqual([s.distance_mm for s in reading.sensors], [27.0, 27.0])
            plugin.finalize_baseline(reading.distance_mm)
            self.assertEqual(plugin._baselines, (27.0, 27.0))
            sim.write_text(json.dumps({"distance_mm": 300}), encoding="utf-8")
            self.assertEqual(plugin.read().distance_mm, 300.0)
            sim.write_text("not json", encoding="utf-8")
            FakeSource.values.update({"/dev/i2c-2": (True, 27), "/dev/i2c-1": (True, 27)})
            self.assertEqual(plugin.read().distance_mm, 27.0)
            sim.unlink()
            self.assertEqual(plugin.read().distance_mm, 27.0)
            plugin.shutdown()


if __name__ == "__main__":
    unittest.main()
