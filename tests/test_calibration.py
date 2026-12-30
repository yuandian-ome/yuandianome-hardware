import unittest
from unittest.mock import Mock, patch

from yuandianome.config import AppConfig
from yuandianome.main import _startup_baseline

from yuandianome.calibration import CalibrationError, calibrate_closed_baseline
from yuandianome.interfaces import DistanceReading


class Values:
    def __init__(self, values):
        self.values = iter(values)
        self.calls = 0

    def read(self, timeout_s=0.25):
        self.calls += 1
        v = next(self.values, None)
        return DistanceReading(v is not None, v, 9 if v is not None else 0, 0.0)


class CalibrationTests(unittest.TestCase):
    @patch('yuandianome.main.calibrate_closed_baseline')
    def test_retry_then_recover_or_stop(self, calibrate):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = [False, False, True]
        result = object()
        calibrate.side_effect = [CalibrationError(), OSError(), result, CalibrationError()]
        self.assertIs(_startup_baseline(AppConfig(), Values([]), 0.25, stop), result)
        self.assertIsNone(_startup_baseline(AppConfig(), Values([]), 0.25, stop))
        self.assertEqual([entry.args[0] for entry in stop.wait.call_args_list], [1, 2, 1])

    def test_median_of_startup_samples(self):
        src = Values([10, 11, 12, 13, 14, 15, 16, 17, 18, 19])
        cal = calibrate_closed_baseline(src, samples=9, period_s=0, timeout_s=1)
        self.assertEqual(cal.samples, 9)
        self.assertEqual(cal.baseline_mm, 14.0)
        self.assertEqual(cal.spread_mm, 8.0)
        self.assertEqual(cal.invalid_samples, 0)

    def test_invalid_readings_are_not_used(self):
        src = Values([None, 20, None, 22, 24, 21])
        cal = calibrate_closed_baseline(src, samples=3, period_s=0, timeout_s=1)
        self.assertEqual(cal.baseline_mm, 22.0)
        self.assertEqual(cal.invalid_samples, 2)

    def test_raises_when_cannot_get_enough_valid_samples(self):
        src = Values([None, None, None])
        with self.assertRaises(CalibrationError):
            calibrate_closed_baseline(src, samples=3, period_s=0, timeout_s=0.001)

    def test_zero_distance_is_a_valid_closed_door_measurement(self):
        src = Values([0, 0, 1, 0, 0])
        cal = calibrate_closed_baseline(src, samples=5, period_s=0, timeout_s=1)
        self.assertEqual(cal.baseline_mm, 0.0)


if __name__ == "__main__":
    unittest.main()
