"""Microphone-only module: ALSA capture on RV1106 ACODEC to raw PCM.

It knows nothing about camera or distance measurement.
The board's ALSA capture only accepts 2 or 4 channels; we record 16 kHz
stereo S16_LE and keep the left channel at mux time (the default ADC mode
SingadcL only drives the left ADC).  HPF is enabled on each start; the first
~0.8-1.0 s after starting are a startup transient handled during finalize.
"""

from __future__ import annotations

import logging
import shutil
import signal
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)


class MicrophoneError(RuntimeError):
    pass


class AlsaMicrophoneRecorder:
    def __init__(self, device: str = "hw:0,0", card: int = 0, sample_rate: int = 16000,
                 channels: int = 2, arecord: str = "arecord", amixer: str = "amixer",
                 hpf_numid: int = 8, ready_timeout_s: float = 3.0,
                 stop_timeout_s: float = 4.0, adc_gain: int = 2, digital_volume: int = 211):
        self.device = device
        self.card = card
        self.sample_rate = sample_rate
        self.channels = channels
        self.arecord = arecord
        self.amixer = amixer
        self.hpf_numid = hpf_numid
        # Board-specific gain names: the ACODEC "MIC gain" enum is unusual:
        # value 2 = 20 dB while value 3 = 12 dB. Digital volume step is 0.5 dB.
        self.adc_gain = int(adc_gain)
        self.digital_volume = int(digital_volume)
        self.ready_timeout_s = ready_timeout_s
        self.stop_timeout_s = stop_timeout_s
        self._proc: subprocess.Popen | None = None
        self._log_handle = None
        self._output: Path | None = None
        self._log_path: Path | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _configure(self) -> None:
        # Enable ADC high-pass filter to suppress the large DC drift seen with
        # the factory default. Also select SingadcLR (both single-ended ADCs):
        # after a fresh boot this reliably produced real signal in the first
        # capture, whereas SingadcL left the tail almost digitally silent.
        # The factory microphone gain is very low in a quiet room. Set the
        # microphone boost (numid 2/3 -> value 2 = 20 dB) and digital gain
        # (numid 6/7 -> 211 = +8 dB), a measured +16 dB over the defaults.
        # The left channel is used by the finalizer; right is set for symmetry.
        for numid, value in ((19, 4), (self.hpf_numid, 1),
                             (2, self.adc_gain), (3, self.adc_gain),
                             (6, self.digital_volume), (7, self.digital_volume)):
            try:
                cp = subprocess.run([self.amixer, "-c", str(self.card), "cset",
                                     "numid=%d" % numid, str(value)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, timeout=3.0)
                if cp.returncode != 0:
                    log.warning("amixer numid=%d=%d failed rc=%s: %s", numid, value, cp.returncode,
                                cp.stdout.strip())
            except Exception as exc:
                log.warning("amixer numid=%d=%d exception: %s", numid, value, exc)

    def start(self, work_dir: Path) -> None:
        if self.running:
            raise MicrophoneError("microphone recorder already running")
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        self._output = work_dir / "audio.pcm"
        self._log_path = work_dir / "audio.log"
        if self._output.exists():
            self._output.unlink()
        self._configure()
        self._log_handle = open(self._log_path, "wb")
        cmd = [self.arecord, "-D", self.device, "-f", "S16_LE", "-r", str(self.sample_rate),
               "-c", str(self.channels), "-t", "raw", str(self._output)]
        log.info("microphone start: %s", " ".join(cmd))
        self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                      stdout=self._log_handle, stderr=subprocess.STDOUT,
                                      start_new_session=True)
        deadline = time.monotonic() + self.ready_timeout_s
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                tail = self._log_tail()
                self._finish_log()
                self._proc = None
                raise MicrophoneError("arecord exited before capture started rc=%s: %s" %
                                      ("?", tail))
            try:
                if self._output.exists() and self._output.stat().st_size >= 4096:
                    log.info("microphone ready: %.0f bytes", self._output.stat().st_size)
                    return
            except OSError:
                pass
            time.sleep(0.03)
        tail = self._log_tail()
        self.abort()
        raise MicrophoneError("timeout waiting for microphone data: " + tail)

    def _log_tail(self, limit: int = 600) -> str:
        if not self._log_path or not self._log_path.exists():
            return ""
        try:
            return self._log_path.read_text(errors="replace")[-limit:]
        except OSError:
            return ""

    def _finish_log(self) -> None:
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    def stop(self) -> Path | None:
        proc = self._proc
        if proc is None:
            self._finish_log()
            return None
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=self.stop_timeout_s)
            except subprocess.TimeoutExpired:
                log.warning("arecord did not stop on SIGINT; terminating")
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.5)
        rc = proc.returncode
        self._finish_log()
        self._proc = None
        path = self._output
        if path and path.exists() and path.stat().st_size > 0:
            log.info("microphone stopped rc=%s size=%.0f bytes path=%s", rc, path.stat().st_size, path)
            return path
        log.warning("microphone stopped with no data rc=%s: %s", rc, self._log_tail())
        return None

    def abort(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.5)
                except Exception:
                    log.exception('microphone abort failed')
        self._finish_log()
        self._proc = None
