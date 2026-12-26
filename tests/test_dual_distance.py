import unittest
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
