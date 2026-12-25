"""Built-in camera capability plugin: stream-copy local RTSP to video.ts."""

from __future__ import annotations

from ..camera import RtspCameraRecorder
from ..prerecord import RollingCameraRecorder
from .base import Plugin


class RtspCameraPlugin(Plugin):
    plugin_id = "camera_rtsp"
    capability = "camera"

    def __init__(self, settings=None):
        super().__init__(settings)
        s = self.settings
        rtsp_url = str(s.get("rtsp_url", "rtsp://127.0.0.1/live/0"))
        ffmpeg = str(s.get("ffmpeg", "ffmpeg"))
        transport = str(s.get("transport", "tcp"))
        self.base_recorder = RtspCameraRecorder(
            rtsp_url=rtsp_url,
            ffmpeg=ffmpeg,
            transport=transport,
            ready_timeout_s=float(s.get("ready_timeout_s", 8.0)),
            ready_min_bytes=int(s.get("ready_min_bytes", 32768)),
            stop_timeout_s=float(s.get("stop_timeout_s", 10.0)),
        )
        pre_roll_s = float(s.get("pre_roll_s", 0.0))
        self.recorder = (
            RollingCameraRecorder(
                self.base_recorder,
                ffmpeg=ffmpeg,
                rtsp_url=rtsp_url,
                transport=transport,
                pre_roll_s=pre_roll_s,
                segment_s=float(s.get("pre_roll_segment_s", 0.4)),
                ring_dir=str(s.get("pre_roll_dir", "/dev/shm/yuandianome-video-ring")),
            )
            if pre_roll_s > 0 else self.base_recorder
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


PLUGIN = RtspCameraPlugin
