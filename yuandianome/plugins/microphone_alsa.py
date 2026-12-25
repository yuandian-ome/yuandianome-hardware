"""Built-in microphone capability plugin: ALSA stereo capture to audio.pcm."""

from __future__ import annotations

from ..microphone import AlsaMicrophoneRecorder
from ..prerecord import RollingMicrophoneRecorder
from .base import Plugin


class AlsaMicrophonePlugin(Plugin):
    plugin_id = "microphone_alsa"
    capability = "microphone"

    def __init__(self, settings=None):
        super().__init__(settings)
        s = self.settings
        self.sample_rate = int(s.get("sample_rate", 16000))
        self.channels = int(s.get("channels", 2))
        base_recorder = AlsaMicrophoneRecorder(
            device=str(s.get("device", "hw:0,0")),
            card=int(s.get("card", 0)),
            sample_rate=self.sample_rate,
            channels=self.channels,
            arecord=str(s.get("arecord", "arecord")),
            amixer=str(s.get("amixer", "amixer")),
            hpf_numid=int(s.get("hpf_numid", 8)),
            ready_timeout_s=float(s.get("ready_timeout_s", 3.0)),
            stop_timeout_s=float(s.get("stop_timeout_s", 4.0)),
            adc_gain=int(s.get("adc_gain", 2)),
            digital_volume=int(s.get("digital_volume", 211)),
        )
        pre_roll_s = float(s.get("pre_roll_s", 0.0))
        self.recorder = (
            RollingMicrophoneRecorder(base_recorder, pre_roll_s=pre_roll_s)
            if pre_roll_s > 0 else base_recorder
        )

    def startup(self) -> None:
        startup = getattr(self.recorder, "startup", None)
        if startup is not None:
            startup()

    @property
    def running(self) -> bool:
        return self.recorder.running

    def start(self, work_dir) -> None:
        self.recorder.start(work_dir)

    def stop(self):
        return self.recorder.stop()

    def abort(self) -> None:
        self.recorder.abort()

    def shutdown(self) -> None:
        close = getattr(self.recorder, "close", None)
        if close is not None:
            close()
        else:
            self.recorder.abort()


PLUGIN = AlsaMicrophonePlugin
