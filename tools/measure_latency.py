#!/usr/bin/env python3
"""Repeatable on-board latency probe for YuandianOme.

Stop S99yuandianome before running this (it owns the camera/microphone
and i2c device). The probe writes only to a temporary directory and does not
publish recordings.

    PYTHONPATH=/yuandianome/app python3 /tmp/measure_latency.py \
        --config /yuandianome/config.json --camera-trials 6
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import statistics
import tempfile
import threading
import time

from yuandianome.camera import RtspCameraRecorder
from yuandianome.config import AppConfig
from yuandianome.distance import VL53L1XDistanceSource


def _stats(values: list[float]) -> dict:
    return {
        "n": len(values),
        "min": round(min(values), 3),
        "median": round(statistics.median(values), 3),
        "mean": round(statistics.mean(values), 3),
        "max": round(max(values), 3),
    }


def camera_trials(cfg: AppConfig, count: int, hold_s: float) -> list[dict]:
    settings = next(e.settings for e in cfg.plugins if e.id == "camera_rtsp")
    kwargs = {
        "rtsp_url": str(settings.get("rtsp_url", "rtsp://127.0.0.1/live/0")),
        "ffmpeg": str(settings.get("ffmpeg", "ffmpeg")),
        "transport": str(settings.get("transport", "tcp")),
        "ready_timeout_s": float(settings.get("ready_timeout_s", 8.0)),
        "ready_min_bytes": int(settings.get("ready_min_bytes", 32768)),
        "stop_timeout_s": float(settings.get("stop_timeout_s", 10.0)),
    }
    results = []
    for trial in range(count):
        work = Path(tempfile.mkdtemp(prefix="yuandianome-camera-"))
        out = work / "video.ts"
        recorder = RtspCameraRecorder(**kwargs)
        watch_stop = threading.Event()
        first_byte = {"s": None}
        ready_seen = {"s": None}

        def watch(t0: float = 0.0) -> None:
            while not watch_stop.is_set():
                try:
                    size = out.stat().st_size
                except OSError:
                    size = -1
                elapsed = time.perf_counter() - t0
                if size > 0 and first_byte["s"] is None:
                    first_byte["s"] = elapsed
                if size >= kwargs["ready_min_bytes"] and ready_seen["s"] is None:
                    ready_seen["s"] = elapsed
                watch_stop.wait(0.002)

        t0 = time.perf_counter()
        watcher = threading.Thread(target=watch, args=(t0,), daemon=True)
        watcher.start()
        try:
            recorder.start(work)
            ready_s = time.perf_counter() - t0
            watch_stop.set()
            watcher.join(timeout=0.5)
            time.sleep(hold_s)
            recorder.stop()
        finally:
            watch_stop.set()
            watcher.join(timeout=0.5)
            recorder.abort()
            size = out.stat().st_size if out.exists() else 0
            shutil.rmtree(work, ignore_errors=True)
        row = {
            "trial": trial + 1,
            "first_byte_s": round(first_byte["s"], 3) if first_byte["s"] is not None else None,
            "ready_s": round(ready_s, 3),
            "watcher_ready_s": round(ready_seen["s"], 3) if ready_seen["s"] is not None else None,
            "file_bytes_at_stop": size,
        }
        results.append(row)
        print("CAMERA " + json.dumps(row), flush=True)
        time.sleep(1.0)
    return results


def sensor_timing(cfg: AppConfig, count: int) -> dict:
    settings = next(e.settings for e in cfg.plugins if e.id == "distance_vl53l1x")
    source = VL53L1XDistanceSource(
        str(settings.get("bus_path", "/dev/i2c-2")),
        int(settings.get("address", 41)),
    )
    read_timeout = float(settings.get("timeout_s", 0.25))
    period = cfg.runtime.sample_period_s
    samples = []
    try:
        next_tick = time.perf_counter()
        for _ in range(count):
            before = time.perf_counter()
            reading = source.read(timeout_s=read_timeout)
            after = time.perf_counter()
            valid = bool(reading.valid and reading.distance_mm is not None)
            samples.append((after, after - before, valid, reading.distance_mm))
            next_tick += period
            delay = next_tick - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.perf_counter()
    finally:
        source.close()
    intervals_ms = [(samples[i][0] - samples[i - 1][0]) * 1000 for i in range(1, len(samples))]
    read_ms = [s[1] * 1000 for s in samples]
    return {
        "samples": len(samples),
        "valid": sum(1 for s in samples if s[2]),
        "configured_period_ms": period * 1000,
        "sample_interval_ms": _stats(intervals_ms),
        "read_call_ms": _stats(read_ms),
        "distances_mm": [s[3] for s in samples],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/yuandianome/config.json")
    parser.add_argument("--camera-trials", type=int, default=6)
    parser.add_argument("--sensor-samples", type=int, default=30)
    parser.add_argument("--hold", type=float, default=0.3)
    args = parser.parse_args()
    cfg = AppConfig.load(args.config)
    camera = camera_trials(cfg, args.camera_trials, args.hold)
    sensor = sensor_timing(cfg, args.sensor_samples)
    print("CAMERA_SUMMARY " + json.dumps({
        k: _stats([row[k] for row in camera if row[k] is not None])
        for k in ("first_byte_s", "ready_s")
    }), flush=True)
    print("SENSOR " + json.dumps(sensor), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
