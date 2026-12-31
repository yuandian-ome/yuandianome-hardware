from pathlib import Path
from types import SimpleNamespace
import uuid
import unittest

from yuandianome.prerecord import RollingCameraRecorder, RollingMicrophoneRecorder
from yuandianome.config import AppConfig

_TMP = Path(__file__).resolve().parent.parent / ".test_tmp"
_TMP.mkdir(exist_ok=True)


class DummyProc:
    def poll(self):
        return None


class DummyCamera:
    def __init__(self):
        self.started = False
        self.work = None

    def start(self, work):
        self.started = True
        self.work = Path(work)

    def stop(self):
        self.started = False
        return self.work / "video.ts"

    def abort(self):
        self.started = False


class RollingCameraTests(unittest.TestCase):
    def make(self, ring):
        return RollingCameraRecorder(DummyCamera(), ffmpeg="ffmpeg",
                                     rtsp_url="rtsp://example/live/0",
                                     pre_roll_s=4.0, segment_s=0.4, ring_dir=ring)

    def test_falls_back_when_ring_has_no_segments(self):
        ring = _TMP / ("no_ring_" + uuid.uuid4().hex)
        work = _TMP / ("no_ring_work_" + uuid.uuid4().hex)
        work.mkdir()
        rec = self.make(ring)
        rec.start(work)
        self.assertTrue(rec._fallback_active)
        self.assertTrue(rec.fallback.started)
        rec.stop()
        self.assertFalse(rec.fallback.started)

    def test_uses_last_complete_segments_and_abort_keeps_ring(self):
        ring = _TMP / ("ring_" + uuid.uuid4().hex)
        ring.mkdir()
        work = _TMP / ("ring_work_" + uuid.uuid4().hex)
        work.mkdir()
        for i in range(13):
            (ring / ("seg-%06d.ts" % i)).write_bytes(b"x")
        rec = self.make(ring)
        rec._ring_proc = DummyProc()
        rec.start(work)
        self.assertEqual(rec._session_base_name, "seg-000002.ts")
        rec.abort()
        self.assertIsNone(rec._session_work)
        self.assertTrue(all((ring / ("seg-%06d.ts" % i)).exists() for i in range(13)))

    def test_concat_is_a_lossless_byte_join(self):
        ring = _TMP / ("join_" + uuid.uuid4().hex)
        ring.mkdir()
        work = _TMP / ("join_work_" + uuid.uuid4().hex)
        work.mkdir()
        parts = []
        for i, data in enumerate((b"abc", b"def", b"ghi")):
            p = ring / ("seg-%06d.ts" % i)
            p.write_bytes(data)
            parts.append(p)
        rec = self.make(ring)
        out = rec._concat(parts, work)
        self.assertEqual(out.read_bytes(), b"abcdefghi")

    def test_active_session_spools_closed_segments_out_of_ring(self):
        ring = _TMP / ("spool_" + uuid.uuid4().hex)
        ring.mkdir()
        work = _TMP / ("spool_work_" + uuid.uuid4().hex)
        work.mkdir()
        for i in range(4):
            (ring / ("seg-%06d.ts" % i)).write_bytes(bytes([i]))
        rec = self.make(ring)
        rec._session_work = work
        rec._session_base_name = "seg-000001.ts"
        rec._spool_session_locked()
        self.assertEqual([p.name for p in rec._session_spool], ["seg-000001.ts", "seg-000002.ts"])
        self.assertEqual(sorted(p.name for p in ring.glob("seg-*.ts")), ["seg-000003.ts"])
        self.assertEqual([p.read_bytes() for p in rec._session_spool], [b"\x01", b"\x02"])

    def test_default_camera_plugin_config_has_pre_roll(self):
        cfg = AppConfig()
        cam = next(e for e in cfg.plugins if e.id == "camera_rtsp")
        self.assertEqual(cam.settings["pre_roll_s"], 4.0)
        self.assertEqual(cam.settings["pre_roll_segment_s"], 0.4)

    def test_snapshot_clip_after_joins_fresh_complete_segments(self):
        ring = _TMP / ("snap_" + uuid.uuid4().hex)
        ring.mkdir()
        for i in range(12):
            (ring / ("seg-%06d.ts" % i)).write_bytes(bytes([i]) * 10)
        rec = self.make(ring)
        rec._started = True
        # active segment is seg-000011.ts, so only 0..10 are complete
        snap = rec.snapshot_clip_after("seg-000003.ts", 4)
        self.assertIsNotNone(snap)
        raw, last = snap
        self.assertEqual(last, "seg-000010.ts")
        self.assertEqual(raw, b"".join(bytes([i]) * 10 for i in range(7, 11)))
        self.assertIsNone(rec.snapshot_clip_after("seg-000009.ts", 4))


class RollingMicrophoneTests(unittest.TestCase):
    def test_pre_roll_is_exactly_the_configured_window_and_stop_keeps_ring(self):
        fallback = SimpleNamespace(sample_rate=16000, channels=2)
        rec = RollingMicrophoneRecorder(fallback, pre_roll_s=0.1)
        rec._proc = DummyProc()
        rec._buf.extend([b"a" * 4096, b"b" * 4096, b"c" * 4096])
        work = _TMP / ("mic_work_" + uuid.uuid4().hex)
        work.mkdir()
        rec.start(work)
        p = rec.stop()
        self.assertIsNotNone(p)
        self.assertEqual(p.stat().st_size, 6400)
        self.assertEqual(p.read_bytes(), b"b" * 2304 + b"c" * 4096)
        self.assertGreaterEqual(sum(map(len, rec._buf)), 4096)
        rec._proc = None
        rec.close()


if __name__ == "__main__":
    unittest.main()
