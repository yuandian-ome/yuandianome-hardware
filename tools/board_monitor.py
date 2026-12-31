#!/usr/bin/env python3
"""Local debug dashboard for a YuandianOme board connected over ADB.

It polls the board's state files and service.log, captures the 2s `observe`
video clip while a cloud-vision session is running, extracts five frames,
saves the session microphone audio, and serves a live MJPEG camera preview.

Usage:
    adb forward tcp:8554 tcp:554      # done automatically on startup
    python3 tools/board_monitor.py [port]

Default URL: http://127.0.0.1:8090
Environment:
    ADB_SERIAL        select adb device
    BOARD_RTSP_URL    camera RTSP URL (default rtsp://127.0.0.1:8554/live/1)
    BOARD_MONITOR_DATA  artifact directory (default ~/.yuandianome_monitor)
"""
from __future__ import annotations

import json
import math
import mimetypes
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import wave
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent
HTML_PATH = ROOT / "board_monitor.html"
DATA_DIR = Path(os.environ.get("BOARD_MONITOR_DATA", str(Path.home() / ".yuandianome_monitor")))
ART_DIR = DATA_DIR / "artifacts"
ART_DIR.mkdir(parents=True, exist_ok=True)

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("BOARD_MONITOR_PORT", "8090"))
ADB = shutil.which("adb") or "adb"
SERIAL = os.environ.get("ADB_SERIAL", "")
RTSP_URL = os.environ.get("BOARD_RTSP_URL", "rtsp://127.0.0.1:8554/live/1")

os.environ.setdefault(
    "OPENCV_FFMPEG_CAPTURE_OPTIONS",
    "rtsp_transport;tcp|probesize;4096|analyzeduration;0|fflags;nobuffer|flags;low_delay",
)
try:
    import cv2  # noqa: E402
except Exception as exc:  # pragma: no cover
    print("ERROR: 需要 opencv-python (cv2): %s" % exc, file=sys.stderr)
    raise

POLL_SCRIPT = r"""
for f in status cloud-vision-status heartbeat-status upload-status upload-queue live-push-status device-settings sim-distance sim-action; do
  echo "@@@STATE:$f"
  cat /yuandianome/state/$f.json 2>/dev/null || true
  echo
done
echo "@@@LOG"
tail -n 250 /yuandianome/logs/service.log 2>/dev/null || true
echo "@@@INFO"
echo "board_date=$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null)"
echo "wifi_ip=$(ip -4 addr show wlan0 2>/dev/null | sed -n 's/.*inet \([0-9.]*\).*/\1/p' | head -n1)"
echo "pid=$(cat /yuandianome/state/yuandianome.pid 2>/dev/null)"
echo "dns=$(tr '\n' '|' < /etc/resolv.conf 2>/dev/null)"
echo "@@@END"
"""

LOG_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}),\d{3} (\w+) ([\w\.]+): (.*)$")

PHASE_META = {
    "starting": ("cloud", "创建云端会话", "POST /app-api/ome/vision/start"),
    "connecting": ("cloud", "连接 WebSocket", "WSS /app-api/ome/vision/voice"),
    "ready": ("cloud", "WS 就绪", "hello → ready"),
    "capturing": ("cloud", "采集 2s 视频", "ffmpeg stream-copy from RTSP"),
    "observing": ("cloud", "WS → observe（发送视频）", "服务端抽 5 帧 → 拼图 → Qwen 识别"),
    "retrying": ("warn", "未看清，重新采集观察", "服务端返回 observe_retry，门仍开着，自动重试"),
    "question": ("cloud", "WS ← question（收到提问）", "等待用户语音回答"),
    "recording_answer": ("audio", "录制回答 5s", "从 audio.pcm 采集 → WS → audio"),
    "answering": ("cloud", "上传回答，等待识别", "WS → audio_end，等待 answer_ack/done"),
    "answer_done": ("cloud", "WS ← answer_done", "回答已确认"),
    "recognized": ("cloud", "WS ← candidate（识别结果）", ""),
    "outcome_done": ("cloud", "本轮处理完成，继续监控中", "门还开着：自动继续采集观察，等待下一次动作"),
    "skipped": ("warn", "未识别到有效动作，本次跳过记录", "重试次数用尽，不写库"),
    "ending": ("cloud", "WS → end", "发送 end，等待 ended"),
    "ended": ("cloud", "WS ← ended（已写库）", "observation / inventory 已写入"),
    "failed": ("error", "会话失败", ""),
    "cancelled": ("warn", "会话已取消", ""),
    "aborted": ("warn", "会话中止", ""),
    "consent_disabled": ("warn", "未授权，跳过云端会话", ""),
    "idle": ("cloud", "空闲", ""),
}


def adb_cmd(args, timeout=8):
    cmd = [ADB] + (["-s", SERIAL] if SERIAL else []) + args
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def ensure_adb_forward():
    try:
        adb_cmd(["forward", "tcp:8554", "tcp:554"], timeout=5)
    except Exception:
        pass


def parse_poll_output(text):
    states = {}
    log_lines = []
    info = {}
    mode = None
    cur = None
    state_buf = []

    def flush_state():
        if mode == "state" and cur and state_buf:
            raw = "\n".join(state_buf).strip()
            if raw:
                try:
                    states[cur] = json.loads(raw)
                except Exception:
                    pass

    for line in text.splitlines():
        if line.startswith("@@@STATE:"):
            if mode == "state":
                flush_state()
            cur = line.split(":", 1)[1].strip()
            state_buf = []
            mode = "state"
        elif line == "@@@LOG":
            if mode == "state":
                flush_state()
            mode = "log"
        elif line == "@@@INFO":
            mode = "info"
        elif line == "@@@END":
            break
        elif mode == "state":
            state_buf.append(line)
        elif mode == "log":
            log_lines.append(line)
        elif mode == "info":
            if "=" in line:
                k, v = line.split("=", 1)
                info[k.strip()] = v.strip()
    return states, log_lines, info


def extract_frames(ts_path: Path, out_dir: Path, board_ts_path: str | None = None):
    """Decode the observe clip locally with OpenCV and pick 5 frames."""
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    cap = cv2.VideoCapture(str(ts_path))
    if cap.isOpened():
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if float(frame.std()) < 2.0:
                continue
            frames.append(frame)
    cap.release()
    urls = []
    if frames:
        n = min(5, len(frames))
        if n == 1:
            picks = [0]
        else:
            picks = [round(i * (len(frames) - 1) / (n - 1)) for i in range(n)]
        seen = set()
        j = 0
        for p in picks:
            if p in seen:
                continue
            seen.add(p)
            j += 1
            out = out_dir / ("frame_%d.jpg" % j)
            cv2.imwrite(str(out), frames[p], [int(cv2.IMWRITE_JPEG_QUALITY), 85])
            urls.append(out.name)
    if len(urls) < 5 and board_ts_path:
        # Fallback: let the board's ffmpeg extract frames.
        try:
            adb_cmd(["shell", "rm -f /tmp/mon_frames_*.jpg; ffmpeg -hide_banner -loglevel error "
                              "-i %s -vf fps=4,scale=640:-2 -frames:v 5 -q:v 3 -y /tmp/mon_frames_%%d.jpg"
                     % board_ts_path], timeout=15)
            for i in range(1, 6):
                dst = out_dir / ("frame_%d.jpg" % i)
                r = adb_cmd(["pull", "/tmp/mon_frames_%d.jpg" % i, str(dst)], timeout=10)
                if r.returncode == 0 and dst.exists():
                    if dst.name not in urls:
                        urls.append(dst.name)
        except Exception:
            pass
    return urls


def pcm_to_wav(pcm_path: Path, wav_path: Path, rate=16000, channels=2):
    raw = pcm_path.read_bytes()
    frame = channels * 2
    usable = len(raw) - (len(raw) % frame)
    if usable <= 0:
        return False
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(raw[:usable])
    return True


def settings_key(settings):
    if not settings:
        return None
    stable = {k: v for k, v in settings.items() if k != "updated_epoch"}
    return json.dumps(stable, sort_keys=True, ensure_ascii=False)


class Preview:
    """Lazy MJPEG preview over adb-forwarded RTSP."""

    def __init__(self):
        self.lock = threading.Lock()
        self.latest_jpg = None
        self.frame_ts = 0.0
        self.clients = 0
        self.error = None
        threading.Thread(target=self._run, name="camera-preview", daemon=True).start()

    def client_open(self):
        with self.lock:
            self.clients += 1

    def client_close(self):
        with self.lock:
            self.clients = max(0, self.clients - 1)

    def _run(self):
        cap = None
        last_enc = 0.0
        fails = 0
        last_forward_try = 0.0
        while True:
            with self.lock:
                need = self.clients > 0
            if not need:
                if cap is not None:
                    cap.release()
                    cap = None
                with self.lock:
                    self.latest_jpg = None
                    self.frame_ts = 0.0
                    self.error = None
                time.sleep(0.4)
                continue
            if cap is None:
                now = time.time()
                if now - last_forward_try >= 3.0:
                    last_forward_try = now
                    ensure_adb_forward()
                try:
                    cap = cv2.VideoCapture(RTSP_URL, cv2.CAP_FFMPEG)
                except Exception as exc:
                    with self.lock:
                        self.error = str(exc)
                    time.sleep(1.0)
                    continue
                if not cap.isOpened():
                    cap.release()
                    cap = None
                    with self.lock:
                        self.error = "无法打开 RTSP（检查 adb forward 和板子 rkipc）"
                    time.sleep(1.0)
                    continue
                with self.lock:
                    self.error = None
                last_enc = 0.0
                fails = 0
            try:
                ok, frame = cap.read()
            except Exception as exc:
                ok, frame = False, None
                with self.lock:
                    self.error = str(exc)
            if not ok or frame is None:
                fails += 1
                if fails > 60:
                    cap.release()
                    cap = None
                time.sleep(0.02)
                continue
            fails = 0
            if float(frame.std()) < 2.0:
                continue
            now = time.time()
            if now - last_enc < 0.12:
                continue
            last_enc = now
            if frame.shape[1] > 960:
                h = int(frame.shape[0] * 960 / frame.shape[1])
                frame = cv2.resize(frame, (960, h))
            okj, jpg = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            if okj:
                with self.lock:
                    self.latest_jpg = jpg.tobytes()
                    self.frame_ts = now


PREVIEW = Preview()


class BoardMonitor:
    def __init__(self):
        self.lock = threading.RLock()
        self.connected = False
        self.last_poll_error = None
        self.last_poll_ts = 0.0
        self.raw = {}
        self.info = {}
        self.logs = deque(maxlen=400)
        self.events = deque(maxlen=1000)
        self.sessions = OrderedDict()
        self.prev_tail = []
        self.prev_cv = {}
        self.prev_hb_result = None
        self.prev_settings = None
        self.prev_status_sid = None
        self.state_inited = False
        self.current_log_session = None
        self.event_seq = 0
        self._last_preroll_warn = 0.0
        self._last_generic_warn = {}
        self._last_forward_ts = 0.0
        self._stop = threading.Event()
        threading.Thread(target=self._poll_loop, name="board-poll", daemon=True).start()

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------
    def _poll_loop(self):
        while not self._stop.is_set():
            self._poll_once()
            self._stop.wait(0.7)

    def _poll_once(self):
        try:
            res = adb_cmd(["shell", POLL_SCRIPT], timeout=8)
            if res.returncode != 0:
                raise RuntimeError((res.stderr or res.stdout or "").strip()[:200] or "adb rc=%d" % res.returncode)
            states, log_lines, info = parse_poll_output(res.stdout or "")
        except Exception as exc:
            with self.lock:
                self.connected = False
                self.last_poll_error = str(exc)
            return
        with self.lock:
            self.connected = True
            self.last_poll_error = None
            self.last_poll_ts = time.time()
            self.raw = states
            self.info = info
            self._process_log_lines(log_lines)
            self._process_states(states)
        # adb forward 会随板子重启 / adb server 重连丢失，定期补回来
        now = time.time()
        if now - self._last_forward_ts >= 10.0:
            self._last_forward_ts = now
            ensure_adb_forward()
        self._capture_artifacts(states)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _ensure_session(self, sid, started=None, work_dir=None):
        if not sid:
            return None
        s = self.sessions.get(sid)
        if s is None:
            s = {
                "id": sid,
                "started": started or "",
                "ended": None,
                "state": "open",
                "work_dir": work_dir or None,
                "session_no": None,
                "phases": [],
                "events": [],
                "question": None,
                "candidate": None,
                "ended_payload": None,
                "error": None,
                "frames": [],
                "observe_url": None,
                "observe_size": None,
                "audio_url": None,
                "record_path": None,
                "record_url": None,
                "record_size": None,
                "ignored_by_cloud": False,
                "_observe_missing": 0,
                "_audio_checks": 0,
                "_audio_failed": False,
            }
            self.sessions[sid] = s
            while len(self.sessions) > 30:
                old_key = next(iter(self.sessions))
                del self.sessions[old_key]
        else:
            if work_dir and not s.get("work_dir"):
                s["work_dir"] = work_dir
            if started and not s.get("started"):
                s["started"] = started
        return s

    def _add_event(self, tag, title, detail="", data=None, session=None, time_str=None, dedupe_key=None):
        with self.lock:
            if dedupe_key:
                for e in self.events:
                    if e.get("dedupe") == dedupe_key:
                        return None
            self.event_seq += 1
            ev = {
                "id": self.event_seq,
                "time": time_str or time.strftime("%H:%M:%S"),
                "epoch": time.time(),
                "tag": tag,
                "title": title,
                "detail": detail or "",
                "data": data,
                "session": session,
            }
            if dedupe_key:
                ev["dedupe"] = dedupe_key
            self.events.append(ev)
            if session:
                s = self.sessions.get(session)
                if s is not None:
                    s["events"].append(ev)
                    if len(s["events"]) > 120:
                        del s["events"][:-120]
            return ev

    # ------------------------------------------------------------------
    # Logs -> events
    # ------------------------------------------------------------------
    def _new_log_lines(self, lines):
        if not lines:
            return []
        prev = self.prev_tail
        if not prev:
            new = lines
        else:
            maxk = min(len(prev), len(lines))
            k = 0
            for kk in range(maxk, 0, -1):
                if prev[-kk:] == lines[:kk]:
                    k = kk
                    break
            new = lines[k:]
        self.prev_tail = lines[-250:]
        return new

    def _process_log_lines(self, lines):
        new_lines = self._new_log_lines(lines)
        sid = self.current_log_session
        for raw in new_lines:
            m = LOG_RE.match(raw)
            if not m:
                if raw.strip() and self.logs:
                    self.logs[-1]["msg"] += "\n" + raw
                continue
            _date, t, level, logger, msg = m.groups()
            entry = {
                "time": t,
                "level": level,
                "logger": logger.split(".")[-1],
                "msg": msg,
            }
            self.logs.append(entry)
            sid = self._log_to_event(t, level, logger, msg, sid)
        self.current_log_session = sid

    def _log_to_event(self, t, level, logger, msg, sid):
        def ev(tag, title, detail="", data=None, session=sid, dedupe_key=None, time_str=t):
            self._add_event(tag, title, detail, data, session, time_str, dedupe_key)

        m = re.search(r"SESSION START id=(\S+)", msg)
        if m:
            sid = m.group(1)
            self._ensure_session(sid, started=t)
            s = self.sessions[sid]
            s["state"] = "open"
            ev("door", "开门 · 会话开始", sid, {"session_id": sid})
            return sid

        m = re.search(r"SESSION STOP id=(\S+) reason=(\S+)", msg)
        if m:
            s = self._ensure_session(m.group(1))
            if s:
                s["state"] = "closed"
                if not s.get("ended"):
                    s["ended"] = t
            ev("door", "关门 · 会话停止", "reason=%s" % m.group(2), {"session_id": m.group(1), "reason": m.group(2)}, session=m.group(1))
            return sid

        m = re.search(r"SESSION SAVED id=(\S+) path=(\S+) size=(\d+)", msg)
        if m:
            s = self._ensure_session(m.group(1))
            size = int(m.group(3))
            if s:
                s["record_path"] = m.group(2)
                s["record_size"] = size
            ev("record", "最终录像已保存", "%.2f MB · %s" % (size / 1e6, m.group(2)),
               {"session_id": m.group(1), "path": m.group(2), "size": size}, session=m.group(1))
            return sid

        m = re.search(r"cloud_vision: previous session worker still active; ignoring new session", msg)
        if m:
            target = sid
            status = self.raw.get("status") or {}
            cur = status.get("session") or {}
            if isinstance(cur, dict) and cur.get("id"):
                target = cur["id"]
            s = self._ensure_session(target)
            if s:
                s["ignored_by_cloud"] = True
            ev("error", "新会话被 cloud_vision 忽略",
               "上一轮 worker 尚未结束；本次开门不会走云端识别（需要关门等 worker 结束再重开）",
               {"session_id": target}, session=target)
            return sid

        m = re.search(r"cloud_vision: video clip ready (\d+) bytes", msg)
        if m:
            size = int(m.group(1))
            s = self.sessions.get(sid) if sid else None
            if s:
                s["observe_size"] = size
            ev("cloud", "视频片段采集完成", "%.2f MB · WS observe 发送" % (size / 1e6),
               {"method": "WS →", "message": "observe", "video_bytes": size, "clip_s": 2.0})
            return sid

        m = re.search(r"cloud_vision: aplay failed rc=(\S+): (.*)", msg)
        if m:
            ev("audio", "喇叭播放失败", "rc=%s · %s" % (m.group(1), m.group(2)),
               {"rc": m.group(1), "stderr": m.group(2)})
            return sid

        m = re.search(r"cloud_vision: no microphone answer data captured", msg)
        if m:
            ev("audio", "未采集到回答音频", "关门太快或麦克风文件已停止", {"warn": "no answer audio"})
            return sid

        m = re.search(r"cloud_vision: end after failure failed: (.*)", msg)
        if m:
            ev("error", "失败后发送 end 超时", m.group(1), {"error": m.group(1)})
            return sid

        m = re.search(r"cloud_vision: (?:session (\S+) failed|image consent disabled|voice consent disabled|playback muted)[:：]? ?(.*)", msg)
        if m:
            if "failed:" in msg:
                sid2 = m.group(1) or sid
                err = m.group(2)
                ev("error", "云视觉会话失败", err, {"error": err, "session_id": sid2}, session=sid2)
            return sid

        m = re.search(r"cloud_vision: ready base=(\S+) device_sn=(\S+) rtsp=(\S+) mic=(\S+)", msg)
        if m:
            ev("cloud", "cloud_vision 插件就绪", "base=%s · sn=%s · mic=%s" % (m.group(1), m.group(2), m.group(4)),
               {"base_url": m.group(1), "device_sn": m.group(2), "rtsp": m.group(3), "mic": m.group(4)},
               session=None)
            return sid

        m = re.search(r"live_push_http: streaming session=(\S+)", msg)
        if m:
            ev("api", "实时推流开始", "PUT /video/api/live/stream（chunked H.265）",
               {"method": "PUT", "path": "/video/api/live/stream", "session": m.group(1)}, session=m.group(1))
            return sid

        m = re.search(r"live_push_http: saved session=(\S+) bytes=(\d+) duration=([\d.]+)s http=(\S+) cloud=(\S+)", msg)
        if m:
            ev("api", "实时推流已保存", "HTTP %s · %.2f MB · %.2fs → %s" % (
                m.group(4), int(m.group(2)) / 1e6, float(m.group(3)), m.group(5)),
               {"method": "PUT", "path": "/video/api/live/stream", "http": m.group(4),
                "bytes": int(m.group(2)), "cloud_path": m.group(5)}, session=m.group(1))
            return sid

        m = re.search(r"live_push_http: session=(\S+) failed after ([\d.]+)s: (.*)", msg)
        if m:
            ev("error", "实时推流失败", m.group(3), {"session": m.group(1), "error": m.group(3)}, session=m.group(1))
            return sid

        m = re.search(r"UPLOAD QUEUED session=(\S+) path=(\S+)", msg)
        if m:
            ev("api", "最终录像进入上传队列", m.group(2),
               {"method": "PUT", "path": "/video/api/videos/stream", "session": m.group(1)}, session=m.group(1))
            return sid

        m = re.search(r"UPLOAD OK session=(\S+) status=(\d+) bytes=(\d+) chunks=(\d+) elapsed=([\d.]+)s", msg)
        if m:
            ev("api", "最终录像上传成功", "HTTP %s · %.2f MB · %ss" % (
                m.group(2), int(m.group(3)) / 1e6, m.group(5)),
               {"method": "PUT", "path": "/video/api/videos/stream", "http": m.group(2),
                "bytes": int(m.group(3)), "elapsed_s": float(m.group(5))}, session=m.group(1))
            return sid

        m = re.search(r"UPLOAD ERROR session=(\S+) attempt=(\d+)/(\S+): (.*)", msg)
        if m:
            ev("warn", "录像上传失败（将重试）", m.group(4), {"session": m.group(1), "error": m.group(4)}, session=m.group(1))
            return sid

        m = re.search(r"UPLOAD DROPPED session=(\S+) reason=(.*)", msg)
        if m:
            ev("error", "录像上传被放弃", m.group(2), {"session": m.group(1), "reason": m.group(2)}, session=m.group(1))
            return sid

        if re.search(r"heartbeat_http: heartbeat ok device_sn=(\S+)", msg):
            # Successful heartbeats are shown in the status card / header; do not
            # flood the interface timeline with one event every 30 seconds.
            return sid

        m = re.search(r"heartbeat_http: heartbeat failed \((\d+)\): (.*?); retry in ([\d.]+)s", msg)
        if m:
            ev("error", "心跳失败", m.group(2),
               {"method": "POST", "path": "/app-api/ome/device/events", "failures": int(m.group(1)), "error": m.group(2)})
            return sid

        m = re.search(r"heartbeat_http: event reported type=(\S+)", msg)
        if m:
            ev("api", "上报事件 %s" % m.group(1), "POST /app-api/ome/device/events",
               {"method": "POST", "path": "/app-api/ome/device/events", "type": m.group(1)})
            return sid

        m = re.search(r"heartbeat_http: event (\S+) rejected code=(\S+) msg=(.*)", msg)
        if m:
            ev("error", "事件上报被拒绝", "%s rejected code=%s msg=%s" % (m.group(1), m.group(2), m.group(3)),
               {"event": m.group(1), "code": m.group(2), "msg": m.group(3)})
            return sid

        m = re.search(r"heartbeat_http: event (\S+) failed: (.*)", msg)
        if m:
            ev("error", "事件上报失败", "%s: %s" % (m.group(1), m.group(2)),
               {"event": m.group(1), "error": m.group(2)})
            return sid

        m = re.search(r"mux: finalize OK: (\S+) size=(\d+) duration=([\d.]+)s", msg)
        if m:
            ev("record", "最终 MP4 封装完成", "%.2f MB · %.2fs · %s" % (
                int(m.group(2)) / 1e6, float(m.group(3)), m.group(1)),
               {"path": m.group(1), "size": int(m.group(2)), "duration_s": float(m.group(3))})
            return sid

        m = re.search(r"prerecord: pre-roll video ready: (\d+) segments, (\d+) bytes", msg)
        if m:
            ev("record", "预录视频片段就绪", "%s segments · %.2f MB" % (
                m.group(1), int(m.group(2)) / 1e6),
               {"segments": int(m.group(1)), "bytes": int(m.group(2))})
            return sid

        m = re.search(r"prerecord: pre-roll ring unavailable; using per-session camera fallback", msg)
        if m:
            now = time.time()
            if now - self._last_preroll_warn > 20.0:
                self._last_preroll_warn = now
                ev("warn", "预录环不可用（退化慢路径）", "改用 per-session camera：没有 4s 预录，启动更慢",
                   {"fallback": "per-session camera"})
            return sid

        # Generic warning/error not otherwise classified.
        if level in ("WARNING", "ERROR"):
            now = time.time()
            key = (logger, msg[:120])
            if now - self._last_generic_warn.get(key, 0) > 30.0:
                self._last_generic_warn[key] = now
                ev("warn" if level == "WARNING" else "error", "%s 警告" % logger.split(".")[-1], msg[:500])
        return sid

    # ------------------------------------------------------------------
    # State files -> events
    # ------------------------------------------------------------------
    def _emit_phase_event(self, sid, phase, cv, now_t):
        tag, title, detail = PHASE_META.get(phase, ("cloud", phase, ""))
        data = {"phase": phase, "session_id": sid}
        dedupe = None
        if phase == "question" and cv.get("last_question"):
            detail = cv["last_question"]
            data["question"] = cv["last_question"]
            dedupe = "%s:question:%s" % (sid, cv["last_question"])
        elif phase == "recognized" and cv.get("last_candidate"):
            c = cv["last_candidate"]
            detail = "%s × %s %s · %s" % (c.get("name") or "?", c.get("count"), c.get("unit") or "", c.get("status"))
            data["candidate"] = c
            dedupe = "%s:candidate:%s" % (sid, json.dumps(c, sort_keys=True, ensure_ascii=False))
        elif phase == "ended" and cv.get("last_ended"):
            e = cv["last_ended"]
            written = e.get("written") or []
            detail = "status=%s · written=%d" % (e.get("status"), len(written))
            data["ended"] = e
            dedupe = "%s:ended:%s" % (sid, json.dumps(e, sort_keys=True, ensure_ascii=False))
        elif phase == "failed" and cv.get("last_error"):
            detail = cv["last_error"]
            data["error"] = cv["last_error"]
            dedupe = "%s:failed:%s" % (sid, cv["last_error"])
        elif phase in ("retrying", "skipped") and cv.get("last_retry_reason"):
            reason = cv["last_retry_reason"]
            detail = "原因：%s" % reason
            data["reason"] = reason
        elif phase == "starting" and cv.get("session_no"):
            data["session_no"] = cv["session_no"]
        self._add_event(tag, title, detail, data, session=sid, time_str=now_t, dedupe_key=dedupe)
        if phase == "starting" and cv.get("session_no"):
            self._add_event(
                "cloud", "POST /app-api/ome/vision/start 成功",
                "sessionNo = %s" % cv["session_no"],
                {"method": "POST", "path": "/app-api/ome/vision/start",
                 "response": {"sessionNo": cv["session_no"]}},
                session=sid, time_str=now_t,
                dedupe_key="%s:start:%s" % (sid, cv["session_no"]),
            )

    def _process_states(self, states):
        now_t = time.strftime("%H:%M:%S")
        status = states.get("status") or {}
        cv = states.get("cloud-vision-status") or {}
        hb = states.get("heartbeat-status") or {}
        settings = states.get("device-settings") or {}

        sess = status.get("session")
        active_sid = sess.get("id") if isinstance(sess, dict) else None
        if active_sid:
            s = self._ensure_session(active_sid, work_dir=sess.get("work_dir"))
            s["state"] = "open"
            if not s.get("started"):
                s["started"] = now_t

        cv_sid = cv.get("session_id")
        if cv_sid:
            s = self._ensure_session(cv_sid)
            if cv.get("session_no"):
                s["session_no"] = cv.get("session_no")
            if cv.get("last_question"):
                s["question"] = cv["last_question"]
            if cv.get("last_candidate"):
                s["candidate"] = cv["last_candidate"]
            if cv.get("last_ended"):
                s["ended_payload"] = cv["last_ended"]
            if cv.get("last_error"):
                s["error"] = cv["last_error"]

        if not self.state_inited:
            if cv_sid and cv.get("phase"):
                s = self.sessions[cv_sid]
                s["phases"].append({"time": now_t, "phase": cv["phase"]})
            self.prev_cv = {
                "session_id": cv.get("session_id"),
                "session_no": cv.get("session_no"),
                "phase": cv.get("phase"),
                "last_question": cv.get("last_question"),
                "last_candidate": cv.get("last_candidate"),
                "last_ended": cv.get("last_ended"),
                "last_error": cv.get("last_error"),
            }
            self.prev_hb_result = hb.get("last_result")
            self.prev_settings = settings_key(settings)
            self.prev_status_sid = active_sid
            self.state_inited = True
            return

        prev = self.prev_cv
        cv_changed = any(cv.get(k) != prev.get(k) for k in
                         ("session_id", "session_no", "phase", "last_question", "last_candidate", "last_ended", "last_error"))
        if cv_changed:
            sid = cv.get("session_id")
            phase = cv.get("phase")
            if sid and (cv.get("session_no") != prev.get("session_no") or cv.get("session_id") != prev.get("session_id")):
                if cv.get("session_no"):
                    self._add_event(
                        "cloud", "POST /app-api/ome/vision/start 成功",
                        "sessionNo = %s" % cv["session_no"],
                        {"method": "POST", "path": "/app-api/ome/vision/start",
                         "response": {"sessionNo": cv["session_no"]}},
                        session=sid, time_str=now_t,
                        dedupe_key="%s:start:%s" % (sid, cv["session_no"]),
                    )
            if sid and phase and (phase != prev.get("phase") or cv.get("session_id") != prev.get("session_id")):
                s = self._ensure_session(sid)
                if not s["phases"] or s["phases"][-1]["phase"] != phase:
                    s["phases"].append({"time": now_t, "phase": phase})
                self._emit_phase_event(sid, phase, cv, now_t)
                if phase in ("ended", "failed", "aborted", "cancelled", "consent_disabled"):
                    s["state"] = "closed"
                    if not s.get("ended"):
                        s["ended"] = now_t
            if sid:
                # Safety net for data changes missed by phase transitions.
                if cv.get("last_question") and cv.get("last_question") != prev.get("last_question"):
                    self._add_event(
                        "cloud", "WS ← question（收到提问）", cv["last_question"],
                        {"direction": "receive", "type": "question", "question": cv["last_question"]},
                        session=sid, time_str=now_t,
                        dedupe_key="%s:question:%s" % (sid, cv["last_question"]),
                    )
                if cv.get("last_candidate") and cv.get("last_candidate") != prev.get("last_candidate"):
                    c = cv["last_candidate"]
                    self._add_event(
                        "cloud", "WS ← candidate（识别结果）",
                        "%s × %s %s · %s" % (c.get("name") or "?", c.get("count"), c.get("unit") or "", c.get("status")),
                        {"direction": "receive", "type": "candidate", "candidate": c},
                        session=sid, time_str=now_t,
                        dedupe_key="%s:candidate:%s" % (sid, json.dumps(c, sort_keys=True, ensure_ascii=False)),
                    )
                if cv.get("last_ended") and cv.get("last_ended") != prev.get("last_ended"):
                    e = cv["last_ended"]
                    self._add_event(
                        "cloud", "WS ← ended（已写库）",
                        "status=%s · written=%d" % (e.get("status"), len(e.get("written") or [])),
                        {"direction": "receive", "type": "ended", "ended": e},
                        session=sid, time_str=now_t,
                        dedupe_key="%s:ended:%s" % (sid, json.dumps(e, sort_keys=True, ensure_ascii=False)),
                    )
            self.prev_cv = {
                "session_id": cv.get("session_id"),
                "session_no": cv.get("session_no"),
                "phase": cv.get("phase"),
                "last_question": cv.get("last_question"),
                "last_candidate": cv.get("last_candidate"),
                "last_ended": cv.get("last_ended"),
                "last_error": cv.get("last_error"),
            }

        hb_res = hb.get("last_result")
        if hb_res != self.prev_hb_result:
            if hb_res == "ok":
                self._add_event("api", "心跳恢复成功", "POST /app-api/ome/device/events → 200",
                                {"method": "POST", "path": "/app-api/ome/device/events"}, time_str=now_t)
            else:
                self._add_event("error", "心跳失败", hb.get("last_error") or str(hb_res),
                                {"method": "POST", "path": "/app-api/ome/device/events", "error": hb.get("last_error")},
                                time_str=now_t)
            self.prev_hb_result = hb_res

        cur_settings_key = settings_key(settings)
        if cur_settings_key and cur_settings_key != self.prev_settings:
            if self.prev_settings is not None:
                stable_settings = {k: v for k, v in settings.items() if k != "updated_epoch"}
                self._add_event(
                    "api", "设备设置更新",
                    "voiceConsent=%s · imageConsent=%s · nightMute=%s · broadcast=%s" % (
                        settings.get("voiceConsent"), settings.get("imageConsent"),
                        settings.get("nightMute"), settings.get("broadcast")),
                    {"settings": stable_settings}, time_str=now_t,
                )
            self.prev_settings = cur_settings_key

        self.prev_status_sid = active_sid

    # ------------------------------------------------------------------
    # Artifact capture: observe.ts -> 5 frames, audio.pcm -> wav
    # ------------------------------------------------------------------
    def _capture_artifacts(self, states):
        cv = states.get("cloud-vision-status") or {}
        status = states.get("status") or {}
        active = status.get("session") or {}
        active_sid = active.get("id") if isinstance(active, dict) else None
        active_work = active.get("work_dir") if isinstance(active, dict) else None
        cv_sid = cv.get("session_id")
        phase = cv.get("phase")

        with self.lock:
            if active_sid and active_work:
                self._ensure_session(active_sid, work_dir=active_work)
            cv_work = None
            if cv_sid and cv_sid in self.sessions:
                cv_work = self.sessions[cv_sid].get("work_dir")
            if not cv_work and active_sid == cv_sid:
                cv_work = active_work
            cv_session = self.sessions.get(cv_sid) if cv_sid else None
            cv_need_observe = bool(
                cv_sid and cv_work and cv_session
                and not cv_session.get("observe_url")
                and cv_session.get("_observe_missing", 0) < 12
                and phase in ("observing", "question", "recording_answer", "answering",
                              "answer_done", "recognized", "outcome_done", "ending", "ended", "failed")
            )
            # Only capture audio once the door session has actually closed;
            # never pull a still-growing audio.pcm from an open session.
            audio_jobs = []
            for sid, s in self.sessions.items():
                if (s.get("work_dir") and not s.get("audio_url") and not s.get("_audio_failed")
                        and s.get("_audio_checks", 0) < 10
                        and s.get("state") == "closed"):
                    audio_jobs.append((sid, s["work_dir"]))

        if cv_need_observe:
            try:
                r = adb_cmd(["shell", "test -s %s/vision_video/observe.ts && echo YES" % cv_work], timeout=5)
                if "YES" in (r.stdout or ""):
                    out_dir = ART_DIR / cv_sid
                    out_dir.mkdir(parents=True, exist_ok=True)
                    local_ts = out_dir / "observe.ts"
                    pr = adb_cmd(["pull", "%s/vision_video/observe.ts" % cv_work, str(local_ts)], timeout=20)
                    if pr.returncode == 0 and local_ts.exists() and local_ts.stat().st_size > 0:
                        frames = extract_frames(local_ts, out_dir, "%s/vision_video/observe.ts" % cv_work)
                        size = local_ts.stat().st_size
                        with self.lock:
                            s = self.sessions.get(cv_sid)
                            if s is not None:
                                s["observe_url"] = "/artifacts/%s/observe.ts" % cv_sid
                                s["observe_size"] = size
                                s["frames"] = ["/artifacts/%s/%s" % (cv_sid, f) for f in frames]
                        self._add_event(
                            "cloud", "监控台已抓取 observe 视频并抽帧",
                            "%.2f MB · %d 帧图片" % (size / 1e6, len(frames)),
                            {"video_bytes": size, "frames": ["/artifacts/%s/%s" % (cv_sid, f) for f in frames],
                             "video_url": "/artifacts/%s/observe.ts" % cv_sid},
                            session=cv_sid,
                        )
                else:
                    with self.lock:
                        s = self.sessions.get(cv_sid)
                        if s is not None:
                            s["_observe_missing"] = s.get("_observe_missing", 0) + 1
            except Exception:
                pass

        for sid, work in audio_jobs:
            with self.lock:
                s = self.sessions.get(sid)
                if s is None:
                    continue
                s["_audio_checks"] = s.get("_audio_checks", 0) + 1
            try:
                r = adb_cmd(["shell", "test -s %s/audio.pcm && echo YES" % work], timeout=5)
                if "YES" not in (r.stdout or ""):
                    continue
                sz = adb_cmd(["shell", "wc -c < %s/audio.pcm" % work], timeout=5)
                try:
                    pcm_size = int((sz.stdout or "0").strip().split()[0])
                except Exception:
                    pcm_size = 0
                if pcm_size > 25_000_000:
                    with self.lock:
                        s = self.sessions.get(sid)
                        if s is not None:
                            s["_audio_failed"] = True
                    self._add_event(
                        "warn", "现场录音过大，跳过抓取",
                        "%.1f MB（会话开门时间过长）" % (pcm_size / 1e6),
                        {"bytes": pcm_size}, session=sid,
                    )
                    continue
                out_dir = ART_DIR / sid
                out_dir.mkdir(parents=True, exist_ok=True)
                local_pcm = out_dir / "audio.pcm"
                pr = adb_cmd(["pull", "%s/audio.pcm" % work, str(local_pcm)], timeout=20)
                if pr.returncode == 0 and local_pcm.exists() and local_pcm.stat().st_size > 0:
                    wav_path = out_dir / "audio.wav"
                    ok = pcm_to_wav(local_pcm, wav_path)
                    if ok:
                        size = wav_path.stat().st_size
                        with self.lock:
                            s = self.sessions.get(sid)
                            if s is not None:
                                s["audio_url"] = "/artifacts/%s/audio.wav" % sid
                        self._add_event("audio", "已抓取现场麦克风录音", "%.2f MB WAV" % (size / 1e6),
                                        {"audio_url": "/artifacts/%s/audio.wav" % sid}, session=sid)
            except Exception:
                pass

    def pull_record(self, sid, path):
        if not sid or not path:
            return {"ok": False, "error": "session/path required"}
        if not (path.startswith("/yuandianome/records/") and path.endswith(".mp4")):
            return {"ok": False, "error": "path not allowed"}
        out_dir = ART_DIR / sid
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / "record.mp4"
        try:
            r = adb_cmd(["pull", path, str(out)], timeout=180)
            if r.returncode != 0 or not out.exists():
                return {"ok": False, "error": (r.stderr or r.stdout or "adb pull failed").strip()[:300]}
            size = out.stat().st_size
            with self.lock:
                s = self.sessions.get(sid)
                if s is not None:
                    s["record_url"] = "/artifacts/%s/record.mp4" % sid
                    s["record_size"] = size
                    s["record_path"] = path
            self._add_event("record", "已拉取最终录像到本机", "%.2f MB" % (size / 1e6),
                            {"path": path, "record_url": "/artifacts/%s/record.mp4" % sid, "size": size},
                            session=sid)
            return {"ok": True, "url": "/artifacts/%s/record.mp4" % sid, "size": size}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_sim_distance(self, value=None, clear=False):
        path = "/yuandianome/state/sim-distance.json"
        if clear:
            try:
                r = adb_cmd(["shell", "rm -f %s && echo OK" % path], timeout=5)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            if "OK" not in (r.stdout or ""):
                return {"ok": False, "error": (r.stderr or r.stdout or "adb shell failed").strip()[:200]}
            self._add_event("door", "已清除测距模拟", "恢复使用真实传感器（如基线不对请关门后重启服务）",
                            {"sim": None})
            return {"ok": True, "sim": None}
        try:
            mm = float(value)
        except (TypeError, ValueError):
            return {"ok": False, "error": "distance_mm must be a number"}
        if not math.isfinite(mm) or mm < 0 or mm > 10000:
            return {"ok": False, "error": "distance_mm out of range"}
        payload = json.dumps({"distance_mm": mm})
        script = "printf '%%s\\n' %s > %s.tmp && mv %s.tmp %s && echo OK" % (
            shlex.quote(payload), path, path, path)
        try:
            r = adb_cmd(["shell", script], timeout=5)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if "OK" not in (r.stdout or ""):
            return {"ok": False, "error": (r.stderr or r.stdout or "adb shell failed").strip()[:200]}
        label = "模拟开门" if mm >= 100 else "模拟关门"
        self._add_event("door", "测距模拟 → %.0fmm（%s）" % (mm, label),
                        "已写入 %s，门状态机将在 ~1 秒内响应" % path,
                        {"sim_distance_mm": mm, "label": label})
        return {"ok": True, "sim": {"distance_mm": mm}}

    def set_action_hint(self, value=None):
        path = "/yuandianome/state/sim-action.json"
        hint = str(value or "").strip()
        if hint not in ("", "put_in", "take_out"):
            return {"ok": False, "error": "action_hint must be put_in, take_out or empty"}
        try:
            if not hint:
                r = adb_cmd(["shell", "rm -f %s && echo OK" % path], timeout=5)
                title = "动作方向提示 → 自动（按画面移动判断）"
            else:
                payload = json.dumps({"action_hint": hint})
                script = "printf '%%s\\n' %s > %s.tmp && mv %s.tmp %s && echo OK" % (
                    shlex.quote(payload), path, path, path)
                r = adb_cmd(["shell", script], timeout=5)
                title = "动作方向提示 → %s（%s）" % (
                    "放入 put_in" if hint == "put_in" else "取出 take_out", hint)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if "OK" not in (r.stdout or ""):
            return {"ok": False, "error": (r.stderr or r.stdout or "adb shell failed").strip()[:200]}
        self._add_event("cloud", title, "下一次 observe 将携带 actionHint（仅方向判断失败时由后端兜底采用）",
                        {"action_hint": hint or None})
        return {"ok": True, "action_hint": hint or None}

    # ------------------------------------------------------------------
    # API snapshot
    # ------------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            status = self.raw.get("status") or {}
            sess = status.get("session")
            active_sid = sess.get("id") if isinstance(sess, dict) else None
            cv = self.raw.get("cloud-vision-status") or {}
            current_sid = active_sid or cv.get("session_id")
            sessions = []
            for sid, s in reversed(list(self.sessions.items())):
                item = {k: v for k, v in s.items() if not k.startswith("_")}
                item["events"] = s["events"][-60:]
                sessions.append(item)
            events = []
            for e in reversed(list(self.events)):
                ev = {k: v for k, v in e.items() if k != "dedupe"}
                events.append(ev)
            return {
                "now": time.time(),
                "connected": self.connected,
                "last_poll_error": self.last_poll_error,
                "last_poll_ts": self.last_poll_ts,
                "info": self.info,
                "states": self.raw,
                "logs": list(self.logs)[-250:],
                "events": events[:220],
                "sessions": sessions,
                "current_session_id": current_sid,
                "active_session_id": active_sid,
                "preview_clients": PREVIEW.clients,
                "preview_error": PREVIEW.error,
            }


MONITOR = BoardMonitor()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_artifact(self, path: Path):
        if not path.exists() or not path.is_file():
            self.send_error(404)
            return
        try:
            resolved = path.resolve()
            if os.path.commonpath([str(resolved), str(ART_DIR.resolve())]) != str(ART_DIR.resolve()):
                self.send_error(403)
                return
        except Exception:
            self.send_error(403)
            return
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if path.suffix == ".ts":
            ctype = "video/mp2t"
        size = path.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        status = 200
        if rng and rng.startswith("bytes="):
            try:
                spec = rng[6:].split(",")[0].strip()
                a, b = spec.split("-", 1)
                if a:
                    start = int(a)
                if b:
                    end = min(int(b), size - 1)
                elif a:
                    end = size - 1
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.end_headers()
                    return
                status = 206
            except Exception:
                start, end, status = 0, size - 1, 200
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/" or path == "/index.html":
            try:
                body = HTML_PATH.read_bytes()
            except OSError as exc:
                body = ("missing %s: %s" % (HTML_PATH, exc)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/state":
            self._send_json(MONITOR.snapshot())
            return
        if path == "/health":
            self._send_json({"ok": True, "connected": MONITOR.connected})
            return
        if path == "/snapshot.jpg":
            with PREVIEW.lock:
                jpg = PREVIEW.latest_jpg
            if not jpg:
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(jpg)
            return
        if path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            PREVIEW.client_open()
            last_ts = 0.0
            try:
                while True:
                    with PREVIEW.lock:
                        jpg = PREVIEW.latest_jpg
                        ts = PREVIEW.frame_ts
                    if jpg and ts != last_ts:
                        last_ts = ts
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                        self.wfile.write(("Content-Length: %d\r\n\r\n" % len(jpg)).encode())
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    time.sleep(0.08)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                PREVIEW.client_close()
            return
        if path.startswith("/artifacts/"):
            rel = path[len("/artifacts/"):]
            self._serve_artifact(ART_DIR / rel)
            return
        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/pull_record":
            try:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                self._send_json({"ok": False, "error": "bad json"}, status=400)
                return
            result = MONITOR.pull_record(str(payload.get("session") or ""), str(payload.get("path") or ""))
            self._send_json(result, status=200 if result.get("ok") else 400)
            return
        if parsed.path == "/api/sim_distance":
            try:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                self._send_json({"ok": False, "error": "bad json"}, status=400)
                return
            if payload.get("clear"):
                result = MONITOR.set_sim_distance(clear=True)
            else:
                result = MONITOR.set_sim_distance(payload.get("distance_mm"))
            self._send_json(result, status=200 if result.get("ok") else 400)
            return
        if parsed.path == "/api/action_hint":
            try:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except Exception:
                self._send_json({"ok": False, "error": "bad json"}, status=400)
                return
            result = MONITOR.set_action_hint(payload.get("action_hint"))
            self._send_json(result, status=200 if result.get("ok") else 400)
            return
        self.send_error(404)


def main():
    ensure_adb_forward()
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    server = Server(("127.0.0.1", PORT), Handler)
    print("board monitor: http://127.0.0.1:%d  (adb device=%s, rtsp=%s)" % (PORT, SERIAL or "default", RTSP_URL))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
