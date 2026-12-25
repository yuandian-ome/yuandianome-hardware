import unittest

from yuandianome.vision_gate import ActivityEventGate


class ActivityEventGateTests(unittest.TestCase):
    def test_first_to_last_activity_ignores_noise_below_threshold(self):
        g = ActivityEventGate(threshold=0.01, quiet_s=2.0)
        g.feed(0.0, 0.0)
        g.feed(1.0, 0.01)
        g.feed(1.5, 0.0)
        g.feed(2.0, 0.02)
        g.feed(2.5, 0.0)
        self.assertEqual(len(g.events), 0)
        g.feed(4.0, 0.0)
        self.assertEqual(len(g.events), 1)
        self.assertEqual(g.events[0]["start_s"], 1.0)
        self.assertEqual(g.events[0]["end_s"], 2.0)
        self.assertEqual(g.events[0]["changed_frames"], 2)
        self.assertAlmostEqual(g.events[0]["duration_s"], 1.0)

    def test_short_noise_does_not_reset_the_end(self):
        g = ActivityEventGate(threshold=0.01, quiet_s=1.0)
        g.feed(0.0, 0.05)
        g.feed(0.5, 0.0)
        self.assertEqual(g.feed(0.9, 0.0), [])
        self.assertEqual(len(g.feed(1.0, 0.0)), 1)
        self.assertEqual(g.events[0]["end_s"], 0.0)
        self.assertEqual(g.events[0]["start_s"], 0.0)

    def test_new_activity_after_end_starts_new_event(self):
        g = ActivityEventGate(threshold=0.01, quiet_s=1.0)
        g.feed(0.0, 0.05)
        g.feed(1.0, 0.0)
        g.feed(2.0, 0.05)
        g.feed(3.0, 0.0)
        self.assertEqual([e["start_s"] for e in g.events], [0.0, 2.0])

    def test_flush_closes_at_last_activity(self):
        g = ActivityEventGate(threshold=0.01, quiet_s=5.0)
        g.feed(0.0, 0.05)
        g.feed(0.6, 0.0)
        e = g.flush()
        self.assertEqual(e["end_s"], 0.0)
        self.assertIsNone(g.current)


if __name__ == "__main__":
    unittest.main()
