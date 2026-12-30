import unittest

from yuandianome.door import DoorState, DoorStateMachine
from yuandianome.interfaces import DistanceReading


def reading(mm, t, valid=True, status=9):
    return DistanceReading(valid, mm, status, t)


class DoorStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.sm = DoorStateMachine(baseline_mm=14, open_delta_mm=60, close_delta_mm=30,
                                   open_hold_s=0.6, close_hold_s=1.2, window_samples=5)

    def feed(self, values, start=0.0, dt=0.1, valid=True):
        event = None
        t = start
        for mm in values:
            event = self.sm.update(reading(mm, t, valid=valid), t)
            t += dt
        return event, t

    def test_opens_only_after_filter_and_dwell(self):
        event, t = self.feed([14] * 10)
        self.assertIsNone(event)
        self.assertEqual(self.sm.state, DoorState.CLOSED)
        event, t = self.feed([100] * 4, start=t)
        self.assertIsNone(event)
        self.assertEqual(self.sm.state, DoorState.CLOSED)
        # filtered median becomes 100 only after 3 high samples, then 0.6s dwell
        events = []
        for _ in range(10):
            events.append(self.sm.update(reading(100, t), t))
            t += 0.1
            if events[-1] is not None:
                break
        opened = [e for e in events if e is not None]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].kind, "opened")
        self.assertEqual(opened[0].reason, "distance_increased")
        self.assertEqual(self.sm.state, DoorState.OPEN)

    def test_hysteresis_does_not_close_in_deadband(self):
        self.feed([14] * 6)
        t = 0.6
        event = None
        for _ in range(40):
            event = self.sm.update(reading(100, t), t)
            t += 0.1
            if event:
                break
        self.assertEqual(event.kind, "opened")
        # 14+30=44 is the close threshold; 60 is outside it and must not close.
        events = []
        for _ in range(50):
            events.append(self.sm.update(reading(60, t), t))
            t += 0.1
        self.assertFalse(any(events))
        self.assertEqual(self.sm.state, DoorState.OPEN)
        events = []
        for _ in range(30):
            events.append(self.sm.update(reading(20, t), t))
            t += 0.1
            if events[-1]:
                break
        closed = [e for e in events if e is not None]
        self.assertEqual([e.kind for e in closed], ["closed"])
        self.assertEqual(self.sm.state, DoorState.CLOSED)

    def test_invalid_reading_breaks_dwell_but_does_not_close_open_session(self):
        self.feed([14] * 6)
        t = 0.6
        for _ in range(20):
            e = self.sm.update(reading(100, t), t)
            t += 0.1
            if e:
                break
        self.assertEqual(self.sm.state, DoorState.OPEN)
        # Invalid while open must never be interpreted as distance zero.
        event, t2 = self.feed([None] * 20, start=t, valid=False)
        self.assertIsNone(event)
        self.assertEqual(self.sm.state, DoorState.OPEN)
        # A valid return to baseline with the normal dwell closes it.
        events = []
        for _ in range(30):
            events.append(self.sm.update(reading(14, t2), t2))
            t2 += 0.1
            if events[-1]:
                break
        self.assertIn("closed", [e.kind for e in events if e])

    def test_timeout_latches_once_until_confirmed_return(self):
        self.feed([100] * 20)
        self.assertIsNone(self.sm.update(reading(None, 3, False)))
        self.assertIsNone(self.sm.update(reading(100, 12)))
        self.assertIsNone(self.sm.update(reading(None, 13, False)))
        self.assertIsNone(self.sm.update(reading(None, 22, False)))
        event = self.sm.update(reading(float('nan'), 23))
        self.assertEqual((event.kind, event.reason), ('closed', 'sensor_timeout'))
        self.assertIsNone(self.sm.update(reading(None, 40, False)))
        self.feed([100] * 20, start=41)
        self.assertEqual(self.sm.state, DoorState.LATCHED)
        self.feed([14] * 25, start=44)
        self.assertEqual(self.sm.state, DoorState.CLOSED)

    def test_max_duration_latches_until_door_returns(self):
        self.feed([14] * 6)
        t = 0.6
        for _ in range(20):
            e = self.sm.update(reading(100, t), t)
            t += 0.1
            if e:
                break
        self.assertEqual(self.sm.state, DoorState.OPEN)
        ev = self.sm.force_end(t, "max_record_s")
        self.assertEqual((ev.kind, ev.reason), ("closed", "max_record_s"))
        self.assertEqual(self.sm.state, DoorState.LATCHED)
        events = []
        for _ in range(30):
            events.append(self.sm.update(reading(100, t), t))
            t += 0.1
        self.assertFalse(any(events))
        self.assertEqual(self.sm.state, DoorState.LATCHED)
        events = []
        for _ in range(25):
            events.append(self.sm.update(reading(14, t), t))
            t += 0.1
        self.assertFalse(any(events))
        self.assertEqual(self.sm.state, DoorState.CLOSED)

        # Re-armed by the closed-door reading: a subsequent opening works normally.
        reopened = None
        for _ in range(20):
            reopened = self.sm.update(reading(100, t), t)
            t += 0.1
            if reopened is not None:
                break
        self.assertIsNotNone(reopened)
        self.assertEqual(reopened.kind, "opened")
        self.assertEqual(self.sm.state, DoorState.OPEN)


if __name__ == "__main__":
    unittest.main()
