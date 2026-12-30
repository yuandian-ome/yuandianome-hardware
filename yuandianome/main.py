"""yuandianome entry point: plugin kernel, service loop, diagnostics.

This module deliberately imports no concrete sensor/camera/microphone/speaker
implementation.  Hardware is selected by the ``plugins`` list in config.json
and discovered from :mod:`yuandianome.plugins`.
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time

from .calibration import CalibrationError, calibrate_closed_baseline
from .interfaces import DistanceReading
from .config import AppConfig
from .door import DoorStateMachine
from .events import Event, SERVICE_STARTED, SERVICE_STOPPED
from .logging_utils import configure_logging
from .mux import MediaFinalizer
from .plugins.registry import PluginError, PluginManager, PluginRegistry
from .prerecord import cleanup_orphan_media_processes
from .session import YuandianomeController
from .storage import FileStore

log = logging.getLogger("yuandianome")


def build_plugin_manager(cfg: AppConfig, *, recover_uploads=False) -> PluginManager:
    registry = PluginRegistry().discover()
    manager = PluginManager(registry)
    manager.load(cfg.plugins)
    upload = manager.by_id.get('upload_http')
    if recover_uploads and upload is not None:
        upload.records_dir = Path(cfg.storage.records_dir)
    manager.startup()
    return manager


def build_controller(cfg: AppConfig, manager: PluginManager,
                     baseline_mm: float) -> YuandianomeController:
    """Assemble core services around capabilities provided by plugins.

    The core only asks for the three capability slots; it never knows which
    plugin implementation (VL53L1X, ALSA, RTSP, ...) fills them.
    """
    distance = manager.require("distance")
    camera = manager.require("camera")
    microphone = manager.require("microphone")
    finalizer = MediaFinalizer(int(microphone.sample_rate), int(microphone.channels),
                               cfg.finalize.audio_warmup_s, cfg.finalize.audio_bitrate,
                               mux_timeout_s=cfg.finalize.mux_timeout_s,
                               audio_filter=cfg.finalize.audio_filter)
    store = FileStore(cfg.storage.records_dir, cfg.storage.work_dir,
                      cfg.storage.quota_bytes)
    store.cleanup_staging()
    upload_plugin = manager.by_id.get("upload_http")
    if upload_plugin is not None and hasattr(upload_plugin, "protected_upload_paths"):
        store.set_protected_paths_provider(upload_plugin.protected_upload_paths)
        store.track_uploads = bool(upload_plugin.url)
    detector = DoorStateMachine(
        baseline_mm=baseline_mm,
        open_delta_mm=cfg.door.open_delta_mm,
        close_delta_mm=cfg.door.close_delta_mm,
        open_hold_s=cfg.door.open_hold_s,
        close_hold_s=cfg.door.close_hold_s,
        window_samples=cfg.door.window_samples,
        invalid_timeout_s=cfg.door.invalid_timeout_s,
    )
    return YuandianomeController(distance, camera, microphone, finalizer, store, detector,
                            max_record_s=cfg.runtime.max_record_s,
                            status_path=cfg.runtime.status_path,
                            event_sink=manager.emit,
                            status_interval_s=cfg.runtime.status_interval_s)


def _startup_baseline(cfg, distance, read_timeout_s, stop):
    delay = 1
    while not stop.is_set():
        try:
            return calibrate_closed_baseline(
                distance, samples=cfg.door.calibration_samples,
                period_s=cfg.runtime.sample_period_s,
                timeout_s=cfg.door.calibration_timeout_s,
                read_timeout_s=read_timeout_s)
        except (CalibrationError, OSError) as exc:
            log.warning("baseline unavailable: %s; retry in %ds", exc, delay)
            if stop.wait(delay):
                return None
            delay = min(30, delay * 2)


def cmd_run(cfg: AppConfig) -> int:
    configure_logging(cfg.runtime.log_path, cfg.runtime.log_level)
    if os.name == "posix" and os.getpgrp() != os.getpid():
        try:
            os.setsid()
        except OSError:
            log.exception("could not create a dedicated service process group")
    if os.name == "posix":
        try:
            cleanup_orphan_media_processes()
        except Exception:
            log.exception("orphan media cleanup failed")
    stop = threading.Event()

    def on_signal(signum, _frame):
        log.info("signal %s received; stopping after saving current session if any", signum)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    manager: PluginManager | None = None
    ctl: YuandianomeController | None = None
    try:
        manager = build_plugin_manager(cfg, recover_uploads=True)
        distance = manager.require("distance")
        read_timeout_s = float(getattr(distance, "timeout_s", 0.25))
        if cfg.door.auto_baseline:
            cal = _startup_baseline(cfg, distance, read_timeout_s, stop)
            if cal is None or stop.is_set():
                return 0
            baseline_mm = cal.baseline_mm
            log.info("BASELINE LEARNED assumed_closed=true median=%.1fmm samples=%d "
                     "spread=%.1fmm invalid=%d elapsed=%.2fs open_threshold=%.1fmm",
                     baseline_mm, cal.samples, cal.spread_mm, cal.invalid_samples,
                     cal.elapsed_s, baseline_mm + cfg.door.open_delta_mm)
        else:
            baseline_mm = cfg.door.baseline_mm
            log.info("using fixed configured baseline=%.1fmm (auto_baseline=false)", baseline_mm)
        finalize_baseline = getattr(distance, "finalize_baseline", None)
        if callable(finalize_baseline):
            finalize_baseline(baseline_mm, calibrated=cfg.door.auto_baseline)
        ctl = build_controller(cfg, manager, baseline_mm)
        manager.emit(Event(SERVICE_STARTED, time.monotonic(),
                           {"plugins": manager.active_ids()}))
        log.info("yuandianome started: baseline=%.1fmm open_delta=%.1fmm "
                 "sample=%.1fHz max_record=%.0fs plugins=%s",
                 ctl.detector.baseline_mm, cfg.door.open_delta_mm,
                 1.0 / cfg.runtime.sample_period_s, cfg.runtime.max_record_s,
                 ",".join(manager.active_ids()))
        next_tick = time.monotonic()
        last_log = 0.0
        while not stop.is_set():
            try:
                try:
                    reading = ctl.distance.read(timeout_s=read_timeout_s)
                except OSError as exc:
                    reading = DistanceReading(False, None, -1, time.monotonic(), error=str(exc))
                now = time.monotonic()
                ctl.handle(reading, now)
                if now - last_log >= 5.0:
                    log.info("telemetry state=%s valid=%s distance=%s mm raw=%s median=%s mm session=%s",
                             ctl.detector.state.value, reading.valid, reading.distance_mm,
                             reading.raw_status, ctl.detector.last_median_mm,
                             ctl.session.session_id if ctl.session else None)
                    last_log = now
            except Exception:
                # Keep the long-running service alive; the next tick retries.
                log.exception("unexpected error in service loop")
                time.sleep(1.0)
            next_tick += cfg.runtime.sample_period_s
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()
        return 0
    except PluginError as exc:
        log.error("plugin configuration error: %s", exc)
        return 1
    finally:
        log.info("yuandianome stopping")
        try:
            if ctl is not None and manager is not None:
                ctl.shutdown(time.monotonic())
                manager.emit(Event(SERVICE_STOPPED, time.monotonic(), {}))
        finally:
            if manager is not None:
                manager.shutdown()
        log.info("yuandianome stopped")


def cmd_distance(cfg: AppConfig, seconds: float) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(message)s", stream=sys.stdout)
    manager = build_plugin_manager(cfg)
    try:
        src = manager.require("distance")
        timeout_s = float(getattr(src, "timeout_s", 0.25))
        t_end = time.monotonic() + seconds
        while time.monotonic() < t_end:
            r = src.read(timeout_s=timeout_s)
            print("%.3f valid=%s distance_mm=%s raw_status=%s%s" % (
                time.monotonic(), r.valid, r.distance_mm, r.raw_status,
                "" if r.error is None else " error=" + r.error), flush=True)
            for sample in getattr(r, "sensors", ()) or ():
                print("  %-8s bus=%s addr=0x%02x valid=%s distance_mm=%s raw_status=%s%s" % (
                    sample.name, sample.bus_path, sample.address, sample.valid,
                    sample.distance_mm, sample.raw_status,
                    "" if sample.error is None else " error=" + sample.error), flush=True)
            time.sleep(cfg.runtime.sample_period_s)
    except PluginError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    finally:
        manager.shutdown()
    return 0


def cmd_plugins(cfg: AppConfig) -> int:
    """Print available and enabled plugins without opening any hardware."""
    registry = PluginRegistry().discover()
    enabled = {entry.id for entry in cfg.plugins if entry.enabled}
    for plugin_id in registry.ids():
        cls = registry.class_for(plugin_id)
        mark = "*" if plugin_id in enabled else " "
        print("%s %-22s capability=%-11s %s" % (
            mark, plugin_id, getattr(cls, "capability", None) or "-",
            (cls.__doc__ or "").strip().splitlines()[0] if cls.__doc__ else ""))
    for entry in cfg.plugins:
        if entry.id not in registry.ids():
            print("! %-22s no plugin class found in yuandianome.plugins" % entry.id)
    for module_name, error in registry.discovery_errors.items():
        print("! import error %s: %s" % (module_name, error), file=sys.stderr)
    print("* = enabled in config")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="yuandianome")
    parser.add_argument("--config", default="/yuandianome/config.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run")
    d = sub.add_parser("distance")
    d.add_argument("--seconds", type=float, default=10.0)
    sub.add_parser("plugins")
    sub.add_parser("write-default-config")
    args = parser.parse_args(argv)
    if args.command == "write-default-config":
        cfg_path = Path(args.config)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        if cfg_path.exists():
            print("refusing to overwrite existing %s" % cfg_path, file=sys.stderr)
            return 1
        cfg_path.write_text(AppConfig().to_json(), encoding="utf-8")
        print("wrote", cfg_path)
        return 0
    cfg = AppConfig.load(args.config)
    if args.command == "run":
        if os.name != "posix":
            return cmd_run(cfg)
        import fcntl
        with open("/run/yuandianome-recorder.lock", "a") as recorder_lock:
            try:
                fcntl.flock(recorder_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("recorder already running", file=sys.stderr)
                return 1
            return cmd_run(cfg)
    if args.command == "distance":
        return cmd_distance(cfg, args.seconds)
    if args.command == "plugins":
        return cmd_plugins(cfg)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
