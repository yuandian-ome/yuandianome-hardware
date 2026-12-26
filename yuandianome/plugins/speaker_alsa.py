"""Event-driven ALSA speaker plugin (example extension; disabled by default).

Map event names to WAV paths in settings["sounds"].  Playback is asynchronous
so the 10 Hz distance loop is never blocked by a prompt sound.  The board has
a speaker header but no built-in speaker; enable this after connecting one.
"""

from __future__ import annotations

import logging
from pathlib import Path
import shutil
import subprocess

from ..events import Event
from .base import Plugin

log = logging.getLogger("yuandianome.plugins.speaker")


class AlsaSpeakerPlugin(Plugin):
    plugin_id = "speaker_alsa"
    capability = None

    def __init__(self, settings=None):
        super().__init__(settings)
        s = self.settings
        self.aplay = str(s.get("aplay", "aplay"))
        self.device = str(s.get("device", "hw:0,0"))
        sounds = s.get("sounds", {})
        if not isinstance(sounds, dict):
            raise ValueError("speaker_alsa settings.sounds must be an object mapping event→wav")
        self.sounds = {str(name): str(path) for name, path in sounds.items()}
        when = s.get("when", {})
        if not isinstance(when, dict):
            raise ValueError("speaker_alsa settings.when must map event names to data filters")
        self.when = {
            str(name): {str(key): value for key, value in filters.items()}
            for name, filters in when.items()
            if isinstance(filters, dict)
        }
        self._proc = None
        self._warned_missing: set[str] = set()

    def startup(self) -> None:
        if shutil.which(self.aplay) is None and not Path(self.aplay).is_file():
            log.warning("speaker_alsa: aplay not found: %s", self.aplay)
        for event_name, sound in self.sounds.items():
            if not Path(sound).is_file() and sound not in self._warned_missing:
                log.warning("speaker_alsa sound for %s missing: %s", event_name, sound)
                self._warned_missing.add(sound)

    def on_event(self, event: Event) -> None:
        sound = self.sounds.get(event.name)
        if not sound:
            return
        required = self.when.get(event.name, {})
        if any(event.data.get(key) != value for key, value in required.items()):
            log.debug("speaker_alsa skipped %s: event data does not match %s",
                      event.name, required)
            return
        if not Path(sound).is_file():
            if sound not in self._warned_missing:
                log.warning("speaker_alsa sound missing: %s", sound)
                self._warned_missing.add(sound)
            return
        if self._proc is not None and self._proc.poll() is None:
            log.debug("speaker_alsa busy; skipping %s", event.name)
            return
        if self._proc is not None and self._proc.returncode not in (None, 0):
            log.warning("speaker_alsa: previous aplay exited with %s", self._proc.returncode)
        self._proc = subprocess.Popen(
            [self.aplay, "-q", "-D", self.device, sound],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def shutdown(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()


PLUGIN = AlsaSpeakerPlugin
