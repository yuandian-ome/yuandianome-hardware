import json
import io
import base64
import shutil
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path

from yuandianome.device_settings import save_device_settings
from yuandianome.events import DOOR_CLOSED, SESSION_STARTED, Event
from yuandianome.plugins.cloud_vision import CloudVisionPlugin
from yuandianome.ws_client import WebSocketTimeout


class FakeAplayStdin:
    def __init__(self, owner):
        self.owner = owner

    def write(self, data):
        self.owner.sink.extend(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.owner.closed = True


class FakeAplay:
    def __init__(self, on_wait=None):
        self.sink = bytearray()
        self.stdin = FakeAplayStdin(self)
        self.stderr = io.BytesIO()
        self.returncode = 0
        self.closed = False
        self._on_wait = on_wait

    def wait(self, timeout=None):
        if self._on_wait is not None:
            cb, self._on_wait = self._on_wait, None
            cb()
        return 0

    def kill(self):
        pass


class FakeHttp:
    def __init__(self):
        self.calls = []

    def __call__(self, url, payload):
        self.calls.append((url, payload))
        return {"code": 0, "msg": "", "data": {"sessionNo": "vis_test_1",
                                                "status": "CAPTURING", "replayed": False}}


class FakeHeartbeat:
    def __init__(self, settings):
        self.settings = settings
        self.apply_calls = []

    def get_device_settings(self):
        return dict(self.settings)

    def apply_device_settings(self, raw):
        self.apply_calls.append(raw)
        self.settings.update(raw)
        return dict(self.settings)


class FakeManager:
    def __init__(self, heartbeat):
        self.by_id = {"heartbeat_http": heartbeat}

    def get(self, capability):
        return None


class FakeWs:
    """Small peer that reacts to what the plugin sends."""

    def __init__(self, work_dir: Path):
        self.work_dir = work_dir
        self.sent = []
        self.inbox = deque()
        self.connected = False
        self.closed = False
        self.auto_answer_done = False
        self.auto_candidate = False
        self.candidate_seq = 0
        self.observe_retry_reasons = []
        self.ended_written = [{"name": "牛奶"}]

    def connect(self):
        self.connected = True

    def close(self):
        self.closed = True

    def send_json(self, obj):
        self.sent.append(("json", obj))
        t = obj.get("type")
        if t == "hello":
            self.inbox.append({"type": "ready", "protocolVersion": 1})
        elif t == "observe":
            if self.observe_retry_reasons:
                reason = self.observe_retry_reasons.pop(0)
                self.inbox.append({"type": "observe_retry", "reason": reason,
                                   "message": "soft retry"})
                return
            if self.auto_candidate:
                self.candidate_seq += 1
                self.inbox.append({"type": "candidate", "candidateId": self.candidate_seq,
                                   "status": "committed", "action": "put_in",
                                   "name": "牛奶", "count": 1, "unit": "瓶"})
                return
            self.inbox.append({"type": "question", "candidateId": 1,
                               "question": "你刚放进冰箱的是什么？"})
            self.inbox.append({"type": "speak_start", "kind": "question", "candidateId": 1})
            self.inbox.append(b"\x00\x01" * 200)
            self.inbox.append({"type": "speak_done", "kind": "question", "candidateId": 1})
            if self.auto_answer_done:
                self.inbox.append({"type": "answer_done", "candidateId": 1,
                                   "status": "voice_consent_off"})
        elif t == "audio_end":
            self.inbox.append({"type": "answer_ack", "candidateId": 1, "status": "confirmed",
                               "name": "牛奶", "count": 1, "unit": "瓶"})
            self.inbox.append({"type": "speak_start", "kind": "ack", "candidateId": 1})
            self.inbox.append(b"\x00\x01" * 100)
            self.inbox.append({"type": "speak_done", "kind": "ack", "candidateId": 1})
            self.inbox.append({"type": "answer_done", "candidateId": 1})
        elif t == "end":
            self.inbox.append({"type": "ended", "status": "DONE", "reason": obj.get("reason"),
                               "written": self.ended_written})

    def send_binary(self, data):
        self.sent.append(("binary", len(data)))

    def recv(self, timeout=None):
        if not self.inbox:
            raise WebSocketTimeout("empty fake queue")
        item = self.inbox.popleft()
        if isinstance(item, (bytes, bytearray)):
            return ("binary", bytes(item))
        return ("text", json.dumps(item, ensure_ascii=False))


class CloudVisionPluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cloudvision-test-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        (self.work / "audio.pcm").write_bytes(b"")
        self.ws = FakeWs(self.work)
        self.http = FakeHttp()
        self.settings_file = self.tmp / "device-settings.json"
        self.remote_settings = {
            "broadcast": "normal", "nightMute": False,
            "imageConsent": True, "voiceConsent": True,
        }
        save_device_settings(self.settings_file, self.remote_settings)
        self.plugin = CloudVisionPlugin({
            "base_url": "https://example.test/app-api",
            "device_sn": "SN1",
            "secret": "s",
            "rtsp_url": "rtsp://127.0.0.1/live/0",
            "observe_mode": "frames",
            "answer_record_s": 0.5,
            "status_path": str(self.tmp / "status.json"),
            "device_settings_path": str(self.settings_file),
        }, ws_factory=lambda url, headers: self.ws, http_post=self.http)
        self.heartbeat = FakeHeartbeat(self.remote_settings)
        self.plugin.manager = FakeManager(self.heartbeat)
        self.played = []
        self.streams = []

    def install_fake_aplay(self, on_question_done=None):
        def start():
            proc = FakeAplay(on_question_done if len(self.streams) == 0 else None)
            self.streams.append(proc)
            return proc
        self.plugin._start_audio_stream = start

    def tearDown(self):
        try:
            self.plugin.shutdown()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def wait_phase(self, wanted, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.plugin._phase == wanted:
                return
            time.sleep(0.01)
        raise AssertionError("phase %s not reached; got %s err=%s" % (
            wanted, self.plugin._phase, self.plugin._last_error))

    def test_observe_question_audio_answer_then_end(self):
        self.plugin.startup()
        self.plugin._capture_frames = lambda work_dir: ["Zm9v"] * 5

        def append_audio():
            time.sleep(0.05)
            with open(self.work / "audio.pcm", "ab") as fh:
                # 16k stereo S16_LE: left channel 100, right channel 999
                fh.write(b"\x64\x00\xe7\x03" * 4000)

        self.install_fake_aplay(
            lambda: threading.Thread(target=append_audio, daemon=True).start())
        self.plugin.on_event(Event(SESSION_STARTED, 1.0, {"session_id": "s1", "work_dir": str(self.work)}))
        self.wait_phase("outcome_done")

        self.assertEqual(len(self.streams), 2)
        self.assertEqual([len(p.sink) for p in self.streams], [400, 200])
        self.assertTrue(all(p.closed for p in self.streams))
        # no end before DOOR_CLOSED
        self.assertFalse(any(op[0] == "json" and op[1].get("type") == "end" for op in self.ws.sent))
        self.plugin.on_event(Event(DOOR_CLOSED, 2.0, {"session_id": "s1", "reason": "distance_returned"}))
        self.wait_phase("ended")
        self.assertIsNotNone(self.plugin._thread)
        self.plugin._thread.join(timeout=2)

        self.assertTrue(self.ws.connected)
        self.assertEqual(self.ws.sent[0][1]["type"], "hello")
        types = [op[1].get("type") for op in self.ws.sent if op[0] == "json"]
        self.assertIn("observe", types)
        self.assertIn("audio_end", types)
        self.assertIn("end", types)
        self.assertLess(types.index("observe"), types.index("audio_end"))
        self.assertLess(types.index("audio_end"), types.index("end"))
        self.assertTrue(any(op[0] == "binary" for op in self.ws.sent))
        self.assertEqual(self.http.calls[0][0], "https://example.test/app-api/ome/vision/start")
        self.assertEqual(self.http.calls[0][1]["deviceSn"], "SN1")
        self.assertEqual(self.http.calls[0][1]["requestId"], "hw-s1")
        self.assertEqual(self.ws.sent[-1][1]["type"], "end")
        self.assertEqual(self.ws.sent[-1][1]["reason"], "door_closed")
        self.assertEqual(self.plugin._last_ended["status"], "DONE")

    def test_stereo_left_channel_is_sent(self):
        self.assertEqual(self.plugin._stereo_to_mono(b"\x01\x00\x02\x00\x03\x00\x04\x00"),
                         b"\x01\x00\x03\x00")

    def test_settings_read_from_heartbeat_without_writing_cache(self):
        self.heartbeat.settings["broadcast"] = "off"
        self.assertEqual(self.plugin.get_settings()["broadcast"], "off")
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["broadcast"], "normal")
        self.assertEqual(self.heartbeat.apply_calls, [])

    def test_settings_fall_back_to_cache_file_without_heartbeat(self):
        self.remote_settings["imageConsent"] = False
        save_device_settings(self.settings_file, self.remote_settings)
        self.plugin.manager = None
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-file-fallback", "work_dir": str(self.work)}))
        self.plugin._thread.join(timeout=2)
        self.assertEqual(self.plugin._phase, "consent_disabled")
        self.assertEqual(self.http.calls, [])
        self.assertFalse(self.ws.connected)

    def test_image_consent_disabled_skips_cloud_session(self):
        self.remote_settings["imageConsent"] = False
        self.plugin.startup()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-no-consent", "work_dir": str(self.work)}))
        self.plugin._thread.join(timeout=2)
        self.assertEqual(self.plugin._phase, "consent_disabled")
        self.assertEqual(self.http.calls, [])
        self.assertFalse(self.ws.connected)

    def test_voice_consent_disabled_skips_audio_upload(self):
        self.remote_settings["voiceConsent"] = False
        self.ws.auto_answer_done = True
        self.plugin.startup()
        self.plugin._capture_frames = lambda work_dir: ["Zm9v"] * 5
        self.install_fake_aplay()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-voice-off", "work_dir": str(self.work)}))
        self.wait_phase("outcome_done")
        self.assertFalse(any(op[0] == "binary" for op in self.ws.sent))
        types = [op[1].get("type") for op in self.ws.sent if op[0] == "json"]
        self.assertNotIn("audio_end", types)
        self.plugin.on_event(Event(DOOR_CLOSED, 2.0,
                                   {"session_id": "s-voice-off", "reason": "distance_returned"}))
        self.wait_phase("ended")

    def test_video_mode_sends_observe_video(self):
        self.plugin.observe_mode = "video"
        self.plugin.startup()
        captured = []
        self.plugin._capture_video = lambda work_dir: captured.append(work_dir) or "VklERU8="
        self.install_fake_aplay()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-video", "work_dir": str(self.work)}))
        self.wait_phase("outcome_done")
        obs = next(op[1] for op in self.ws.sent
                   if op[0] == "json" and op[1].get("type") == "observe")
        self.assertEqual(obs.get("video"), "VklERU8=")
        self.assertNotIn("frames", obs)
        self.assertEqual(captured, [self.work])
        self.plugin.on_event(Event(DOOR_CLOSED, 2.0,
                                   {"session_id": "s-video", "reason": "distance_returned"}))
        self.wait_phase("ended")
        self.assertEqual(self.plugin._last_ended["status"], "DONE")

    def test_video_clip_prefers_pre_roll_ring_buffer(self):
        class FakeRecorder:
            segment_s = 0.4

            def __init__(self):
                self.calls = []

            def last_complete_segment_name(self):
                return "seg-000010.ts"

            def snapshot_clip_after(self, after, segments):
                self.calls.append((after, segments))
                return b"RINGCLIP", "seg-000018.ts"

        rec = FakeRecorder()
        self.plugin._camera_recorder = rec
        self.plugin.video_clip_s = 3.0
        raw = self.plugin._capture_video(self.work)
        self.assertEqual(base64.b64decode(raw), b"RINGCLIP")
        self.assertEqual(rec.calls[0], ("seg-000010.ts", 8))
        self.assertEqual(self.plugin._ring_cursor, "seg-000018.ts")

    def test_observe_retry_recaptures_while_door_open(self):
        self.plugin.observe_mode = "video"
        self.plugin.observe_retry_interval_s = 0.01
        self.plugin.startup()
        self.plugin._capture_video = lambda work_dir: "VklERU8="
        self.ws.observe_retry_reasons = ["direction_unknown"]
        self.install_fake_aplay()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-retry", "work_dir": str(self.work)}))
        self.wait_phase("outcome_done")
        observes = [op[1] for op in self.ws.sent
                    if op[0] == "json" and op[1].get("type") == "observe"]
        self.assertEqual(len(observes), 2)
        self.assertEqual(observes[0].get("video"), "VklERU8=")
        self.assertEqual(observes[1].get("video"), "VklERU8=")
        self.assertEqual(self.plugin._observe_attempts, 2)
        self.assertEqual(self.plugin._last_retry_reason, "direction_unknown")
        self.assertIsNone(self.plugin._last_error)
        self.plugin.on_event(Event(DOOR_CLOSED, 2.0,
                                   {"session_id": "s-retry", "reason": "distance_returned"}))
        self.wait_phase("ended")
        self.assertEqual(self.plugin._last_ended["status"], "DONE")

    def test_observe_retry_exhausted_keeps_monitoring_without_error(self):
        self.plugin.observe_mode = "video"
        self.plugin.observe_max_attempts = 2
        self.plugin.observe_retry_interval_s = 0.01
        self.plugin.observe_idle_cooldown_s = 0.05
        self.plugin.startup()
        self.plugin._capture_video = lambda work_dir: "VklERU8="
        self.ws.ended_written = []
        self.ws.observe_retry_reasons = ["no_food"] * 100
        self.install_fake_aplay()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-skip", "work_dir": str(self.work)}))
        observes = []
        end = time.monotonic() + 5.0
        while time.monotonic() < end:
            observes = [op[1] for op in self.ws.sent
                        if op[0] == "json" and op[1].get("type") == "observe"]
            if len(observes) >= 4:
                break
            time.sleep(0.02)
        # 2 attempts in the first window, then another monitoring window after cooldown.
        self.assertGreaterEqual(len(observes), 4)
        self.assertEqual(self.plugin._last_retry_reason, "no_food")
        self.assertIsNone(self.plugin._last_error)
        self.assertEqual(self.plugin._phase, "outcome_done")
        types = [op[1].get("type") for op in self.ws.sent if op[0] == "json"]
        self.assertNotIn("audio_end", types)
        self.assertFalse(any(op[0] == "binary" for op in self.ws.sent))
        self.plugin.on_event(Event(DOOR_CLOSED, 2.0,
                                   {"session_id": "s-skip", "reason": "distance_returned"}))
        self.wait_phase("ended")
        self.assertEqual(self.plugin._last_ended["status"], "DONE")
        self.assertEqual(self.plugin._last_ended["written"], [])

    def test_continuous_monitoring_after_committed_candidate(self):
        self.plugin.observe_mode = "video"
        self.plugin.observe_cooldown_s = 0.05
        self.plugin.startup()
        self.plugin._capture_video = lambda work_dir: "VklERU8="
        self.ws.auto_candidate = True
        self.install_fake_aplay()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-cont", "work_dir": str(self.work)}))
        observes = []
        end = time.monotonic() + 5.0
        while time.monotonic() < end:
            observes = [op[1] for op in self.ws.sent
                        if op[0] == "json" and op[1].get("type") == "observe"]
            if len(observes) >= 2:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(len(observes), 2)
        self.assertEqual(self.plugin._phase, "outcome_done")
        self.assertIsNone(self.plugin._last_error)
        self.assertFalse(any(op[1].get("type") == "end"
                             for op in self.ws.sent if op[0] == "json"))
        self.plugin.on_event(Event(DOOR_CLOSED, 2.0,
                                   {"session_id": "s-cont", "reason": "distance_returned"}))
        self.wait_phase("ended")
        self.assertEqual(self.plugin._last_ended["status"], "DONE")

    def test_continuous_monitoring_after_answer(self):
        self.plugin.observe_mode = "frames"
        self.plugin.observe_cooldown_s = 0.05
        self.plugin.answer_record_s = 0.2
        self.plugin.startup()
        self.plugin._capture_frames = lambda work_dir: ["Zm9v"] * 5
        self.install_fake_aplay()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-cont-answer", "work_dir": str(self.work)}))
        observes = []
        end = time.monotonic() + 8.0
        while time.monotonic() < end:
            observes = [op[1] for op in self.ws.sent
                        if op[0] == "json" and op[1].get("type") == "observe"]
            if len(observes) >= 2:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(len(observes), 2)
        self.assertIsNone(self.plugin._last_error)
        self.plugin.on_event(Event(DOOR_CLOSED, 2.0,
                                   {"session_id": "s-cont-answer", "reason": "distance_returned"}))
        self.wait_phase("ended")

    def test_answer_vad_stops_after_silence(self):
        self.plugin.answer_vad_enabled = True
        self.plugin.answer_record_s = 2.0
        self.plugin.vad_silence_s = 0.2
        self.plugin.vad_onset_rms = 1000.0
        self.plugin.vad_silence_rms = 500.0
        self.plugin.vad_min_speech_s = 0.1
        self.install_fake_aplay()
        packets = []

        def writer():
            # 120ms quiet, 240ms speech (left=4000), 600ms quiet
            seq = (b"\x00\x00\x00\x00" * 640 * 3
                   + b"\xa0\x0f\x00\x00" * 640 * 6
                   + b"\x00\x00\x00\x00" * 640 * 15)
            step = 2560
            with open(self.work / "audio.pcm", "ab") as fh:
                for i in range(0, len(seq), step):
                    fh.write(seq[i:i + step])
                    fh.flush()
                    time.sleep(0.04)

        class RecordingWs:
            def __init__(self):
                self.json = []
            def send_binary(self, data):
                packets.append(len(data))
            def send_json(self, obj):
                self.json.append(obj)

        ws = RecordingWs()
        th = threading.Thread(target=writer, daemon=True)
        th.start()
        t0 = time.monotonic()
        self.plugin._send_voice_answer(ws, self.work)
        elapsed = time.monotonic() - t0
        th.join(timeout=1)
        self.assertLess(elapsed, 1.6)
        self.assertEqual(ws.json[-1]["type"], "audio_end")
        self.assertTrue(packets)

    def test_answer_replay_clip_is_sent_as_mono_pcm(self):
        clip = bytes(range(256)) * 12  # 3072 bytes = 1536 mono samples @ 16 kHz
        replay = self.tmp / "answer-replay.pcm"
        replay.write_bytes(clip)
        self.plugin.settings["answer_replay_path"] = str(replay)
        self.plugin.startup()
        self.plugin._capture_frames = lambda work_dir: ["Zm9v"] * 5
        self.install_fake_aplay()
        self.plugin.on_event(Event(SESSION_STARTED, 1.0,
                                   {"session_id": "s-replay", "work_dir": str(self.work)}))
        self.wait_phase("outcome_done")
        sizes = [op[1] for op in self.ws.sent if op[0] == "binary"]
        self.assertEqual(sizes, [1920, 1152])
        self.assertEqual(sum(sizes), len(clip))
        types = [op[1].get("type") for op in self.ws.sent if op[0] == "json"]
        self.assertIn("audio_end", types)

    def test_answer_replay_queue_consumes_clips_in_order(self):
        queue = self.tmp / "answer-replay.d"
        queue.mkdir()
        first = b"\x01\x00" * 500
        second = b"\x02\x00" * 300
        (queue / "01.pcm").write_bytes(first)
        (queue / "02.pcm").write_bytes(second)
        self.plugin.settings["answer_replay_dir"] = str(queue)
        self.plugin.settings["answer_replay_path"] = str(self.tmp / "missing.pcm")
        sent = []

        class RecordingWs:
            def send_binary(self, data):
                sent.append(data)

            def send_json(self, obj):
                sent.append(obj)

        ws = RecordingWs()
        self.plugin._send_voice_answer(ws, self.work)
        self.plugin._send_voice_answer(ws, self.work)
        self.assertEqual([x for x in sent if isinstance(x, bytes)], [first, second])
        self.assertEqual(list(queue.glob("*.pcm")), [])
        self.assertEqual([x["type"] for x in sent if isinstance(x, dict)],
                         ["audio_end", "audio_end"])


if __name__ == "__main__":
    unittest.main()
