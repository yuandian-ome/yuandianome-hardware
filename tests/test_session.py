import json
import shutil
import time
import threading
import unittest
import uuid
import threading
from contextlib import contextmanager
from pathlib import Path

from yuandianome.door import DoorState, DoorStateMachine
from yuandianome.interfaces import DistanceReading, FinalizeResult
from yuandianome.session import YuandianomeController
from yuandianome.storage import FileStore

# The Windows sandbox can write under the workspace but not C:\...\Temp.
_TEST_TMP = Path(__file__).resolve().parent.parent / ".test_tmp"
_TEST_TMP.mkdir(exist_ok=True)


@contextmanager
def temp_case():
    d = _TEST_TMP / ("case_" + uuid.uuid4().hex)
    d.mkdir()
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


class FakeCamera:
    def __init__(self, events, fail_start=False):
        self.events = events
        self.fail_start = fail_start
        self.work = None
        self.started = False

    def start(self, work):
        self.events.append("camera.start")
        if self.fail_start:
            raise RuntimeError("camera boom")
        self.work = work
        self.started = True
        (work / "video.ts").write_bytes(b"v" * 2000)

    def stop(self):
        self.events.append("camera.stop")
        if not self.started:
            return None
        self.started = False
        return self.work / "video.ts"

    def abort(self):
        self.started = False


class FakeMic:
    def __init__(self, events):
        self.events = events
        self.work = None
        self.started = False

    def start(self, work):
        self.events.append("mic.start")
        self.work = work
        self.started = True
        (work / "audio.pcm").write_bytes(b"a" * 1024)

    def stop(self):
        self.events.append("mic.stop")
        if not self.started:
            return None
        self.started = False
        return self.work / "audio.pcm"

    def abort(self):
        self.started = False


class FakeFinalizer:
    def __init__(self, events):
        self.events = events

    def finalize(self, work):
        self.events.append("finalize")
        p = work / "final.mp4"
        p.write_bytes(b"fake mp4")
        return FinalizeResult(p, None, None)


class FakeDistance:
    def close(self):
        pass


class SessionTests(unittest.TestCase):
    def make_controller(self, tmp, events, camera=None, event_sink=None, microphone=None, finalizer=None):
        tmp = Path(tmp)
        self.sm = DoorStateMachine(baseline_mm=14, open_delta_mm=60, close_delta_mm=30,
                                   open_hold_s=0.5, close_hold_s=0.8, window_samples=3)
        self.store = FileStore(tmp / "records", tmp / "work", quota_bytes=1000000)
        self.status = tmp / "state" / "status.json"
        return YuandianomeController(FakeDistance(), camera or FakeCamera(events),
                                microphone or FakeMic(events),
                                finalizer or FakeFinalizer(events), self.store, self.sm, max_record_s=30,
                                status_path=str(self.status), event_sink=event_sink)

    def drive(self, ctl, values, t0):
        t = t0
        for mm in values:
            ctl.handle(DistanceReading(True, mm, 9, t), t)
            t += 0.1
        return t

    def test_open_records_then_close_saves_with_decoupled_order(self):
        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events)
            t = self.drive(ctl, [14] * 8, 0.0)
            self.assertEqual(events, [])
            self.assertEqual(ctl.detector.state, DoorState.CLOSED)
            t = self.drive(ctl, [100] * 20, t)
            self.assertEqual(ctl.detector.state, DoorState.OPEN)
            self.assertIsNotNone(ctl.session)
            self.assertEqual(events, ["camera.start", "mic.start"])
            self.assertTrue((Path(tmp) / "state" / "status.json").exists())
            t = self.drive(ctl, [14] * 35, t)
            self.assertIsNone(ctl.session)
            self.assertEqual(ctl.detector.state, DoorState.CLOSED)
            # mic must stop before camera; finalize happens only after both stops.
            self.assertEqual(events, ["camera.start", "mic.start", "mic.stop", "camera.stop", "finalize"])
            ctl.wait_for_finalizers()
            files = list((Path(tmp) / "records").rglob("*.mp4"))
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].name.startswith("yuandianome_"))
            self.assertTrue(files[0].read_bytes().startswith(b"fake"))
            meta = json.loads(next((Path(tmp) / "records").rglob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(meta["end_reason"], "distance_returned")
            self.assertTrue(meta["video_recorded"] and meta["audio_recorded"])

    def test_finalizer_exception_clears_session_and_keeps_raw_work(self):
        class RaisingFinalizer:
            def finalize(self, _work):
                raise RuntimeError("ffmpeg failed")

        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events, finalizer=RaisingFinalizer())
            t = self.drive(ctl, [14] * 8, 0.0)
            t = self.drive(ctl, [100] * 20, t)
            work = ctl.session.work_dir
            self.drive(ctl, [14] * 35, t)
            ctl.wait_for_finalizers()
            self.assertIsNone(ctl.session)
            self.assertIn("ffmpeg failed", ctl.last_error)
            self.assertTrue(work.exists())

    def test_camera_failure_does_not_stop_microphone_side(self):
        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events, camera=FakeCamera(events, fail_start=True))
            t = self.drive(ctl, [14] * 8, 0.0)
            t = self.drive(ctl, [100] * 20, t)
            self.assertEqual(events, ["camera.start", "mic.start"])
            self.assertTrue(ctl.session.camera_started is False)
            self.assertTrue(ctl.session.microphone_started)
            self.drive(ctl, [14] * 35, t)
            ctl.wait_for_finalizers()
            self.assertIsNone(ctl.session)
            self.assertEqual(events[-3:], ["mic.stop", "camera.stop", "finalize"])

    def test_shutdown_with_active_session_saves_what_exists(self):
        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events)
            self.drive(ctl, [14] * 8, 0.0)
            t = self.drive(ctl, [100] * 20, 0.8)
            ctl.shutdown(t)
            ctl.wait_for_finalizers()
            self.assertIsNone(ctl.session)
            self.assertEqual(events[-3:], ["mic.stop", "camera.stop", "finalize"])
            self.assertEqual(len(list((Path(tmp) / "records").rglob("*.mp4"))), 1)

    def test_max_record_forces_save_and_latches(self):
        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events)
            self.drive(ctl, [14] * 8, 0.0)
            t = self.drive(ctl, [100] * 20, 0.8)
            self.assertIsNotNone(ctl.session)
            t = self.drive(ctl, [100] * 350, t)
            ctl.wait_for_finalizers()
            self.assertIsNone(ctl.session)
            ctl.wait_for_finalizers()
            self.assertEqual(ctl.detector.state, DoorState.LATCHED)
            self.assertEqual(events.count("finalize"), 1)
            self.assertEqual(len(list((Path(tmp) / "records").rglob("*.mp4"))), 1)

    def test_domain_event_sequence_has_saved_file_for_extension_plugins(self):
        with temp_case() as tmp:
            events = []
            domain = []
            ctl = self.make_controller(tmp, events, event_sink=domain.append)
            t = self.drive(ctl, [14] * 8, 0.0)
            t = self.drive(ctl, [100] * 20, t)
            t = self.drive(ctl, [14] * 35, t)
            ctl.wait_for_finalizers()
            self.assertEqual([e.name for e in domain], [
                "door.opened", "session.started", "door.closed", "session.saved"])
            sid = domain[0].data["session_id"]
            self.assertTrue(all(e.data.get("session_id", sid) == sid for e in domain[:3]))
            saved = domain[-1].data
            self.assertEqual(saved["session_id"], sid)
            self.assertTrue(Path(saved["path"]).is_file())
            self.assertEqual(saved["media_duration_s"], None)
            self.assertEqual(domain[0].data["baseline_mm"], 14)

    def test_prearm_starts_before_confirmation_and_is_reused(self):
        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events)
            t = self.drive(ctl, [14] * 8, 0.0)
            t = self.drive(ctl, [100] * 3, t)
            self.assertIsNone(ctl.session)
            ctl.wait_for_finalizers()
            self.assertIsNotNone(ctl._prearm)
            self.assertTrue(ctl.status_dict()["prearm"])
            ctl._prearm.wait()
            self.assertEqual(events.count("camera.start"), 1)
            self.assertEqual(events.count("mic.start"), 1)
            while ctl.session is None and t < 3.0:
                ctl.handle(DistanceReading(True, 100, 9, t), t)
                t += 0.1
            self.assertIsNotNone(ctl.session)
            self.assertIsNone(ctl._prearm)
            self.assertEqual(events.count("camera.start"), 1)
            self.assertEqual(events.count("mic.start"), 1)
            self.assertTrue(ctl.status_dict()["recording"])
            self.assertFalse(ctl.status_dict()["prearm"])
            while ctl.session is not None and t < 6.0:
                ctl.handle(DistanceReading(True, 14, 9, t), t)
                t += 0.1
            self.assertIsNone(ctl.session)
            ctl.wait_for_finalizers()
            self.assertEqual(len(list((Path(tmp) / "records").rglob("*.mp4"))), 1)
            self.assertEqual(events.count("camera.start"), 1)

    def test_prearm_is_cancelled_when_first_high_sample_falls_back(self):
        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events)
            t = self.drive(ctl, [14] * 8, 0.0)
            ctl.handle(DistanceReading(True, 100, 9, t), t)
            t += 0.1
            self.assertIsNotNone(ctl._prearm)
            ctl.handle(DistanceReading(True, 14, 9, t), t)
            self.assertIsNone(ctl._prearm)
            self.assertIsNone(ctl.session)
            self.assertEqual(list(ctl.storage.work_dir.iterdir()), [])
            self.assertEqual(events.count("camera.start"), 1)
            self.assertEqual(events.count("mic.start"), 1)
            self.assertEqual(events.count("camera.stop"), 0)
            self.assertEqual(events.count("mic.stop"), 0)
            self.assertFalse(ctl.camera.started)
            self.assertFalse(ctl.microphone.started)
            self.assertEqual(ctl.last_event, "prearm_cancelled")

    def test_prearm_is_cancelled_when_open_candidate_clears(self):
        with temp_case() as tmp:
            events = []
            ctl = self.make_controller(tmp, events)
            t = self.drive(ctl, [14] * 8, 0.0)
            t = self.drive(ctl, [100] * 3, t)
            self.assertIsNotNone(ctl._prearm)
            ctl._prearm.wait()
            self.assertIsNone(ctl.session)
            t = self.drive(ctl, [14] * 3, t)
            self.assertIsNone(ctl._prearm)
            self.assertIsNone(ctl.session)
            self.assertEqual(list(ctl.storage.work_dir.iterdir()), [])
            self.assertEqual(events.count("camera.stop"), 0)
            self.assertEqual(events.count("mic.stop"), 0)
            self.assertFalse(ctl.camera.started)
            self.assertFalse(ctl.microphone.started)
            self.assertIsNone(ctl.last_saved_path)

    def test_capture_start_is_parallel(self):
        with temp_case() as tmp:
            barrier = threading.Barrier(2, timeout=1.0)
            events = []

            class BarrierCamera(FakeCamera):
                def start(self, work):
                    self.events.append("camera.start")
                    barrier.wait()
                    self.work = work
                    self.started = True
                    (work / "video.ts").write_bytes(b"v" * 2000)

            class BarrierMic(FakeMic):
                def start(self, work):
                    self.events.append("mic.start")
                    barrier.wait()
                    self.work = work
                    self.started = True
                    (work / "audio.pcm").write_bytes(b"a" * 1024)

            ctl = self.make_controller(tmp, events,
                                       camera=BarrierCamera(events),
                                       microphone=BarrierMic(events))
            t = self.drive(ctl, [14] * 8, 0.0)
            self.drive(ctl, [100] * 20, t)
            self.assertIsNotNone(ctl.session)
            self.assertTrue(ctl.session.camera_started)
            self.assertTrue(ctl.session.microphone_started)


if __name__ == "__main__":
    unittest.main()
