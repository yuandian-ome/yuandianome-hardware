"""Finalize a session: stream-copy video + trim/encode audio into a faststart MP4.

This module is independent of the hardware wrappers.  It only receives the
work directory containing video.ts and/or audio.pcm.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

from .interfaces import FinalizeResult

log = logging.getLogger(__name__)


class FinalizeError(RuntimeError):
    pass


class MediaFinalizer:
    def __init__(self, audio_rate: int = 16000, audio_channels: int = 2,
                 audio_warmup_s: float = 1.0, audio_bitrate: str = "64k",
                 ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                 mux_timeout_s: float = 60.0, audio_filter: str = ""):
        self.audio_rate = int(audio_rate)
        self.audio_channels = int(audio_channels)
        self.audio_warmup_s = float(audio_warmup_s)
        self.audio_bitrate = audio_bitrate
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.mux_timeout_s = mux_timeout_s
        # Optional trusted comma-separated FFmpeg audio filter chain (e.g.
        # highpass,afftdn). It runs on the post-warmup mono audio before AAC.
        self.audio_filter = str(audio_filter).strip()

    def _run(self, cmd: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=timeout)

    def _audio_chain(self, audio_input: int, warmup: float) -> str:
        parts = ["pan=mono|c0=c0"]
        if warmup > 0:
            parts.append("atrim=start=%.3f" % warmup)
        parts.append("asetpts=PTS-STARTPTS")
        if self.audio_filter:
            parts.append(self.audio_filter)
        if warmup > 0:
            parts.append("adelay=%d:all=1" % int(round(warmup * 1000)))
        return "[%d:a]%s[a]" % (audio_input, ",".join(parts))

    def probe(self, path: Path) -> dict:
        cp = self._run([self.ffprobe, "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", str(path)], timeout=15)
        if cp.returncode != 0:
            raise FinalizeError("ffprobe failed: " + cp.stderr.strip()[-500:])
        try:
            return json.loads(cp.stdout)
        except Exception as exc:
            raise FinalizeError("ffprobe returned invalid JSON: %s" % exc)

    def finalize(self, work_dir: Path) -> FinalizeResult:
        work_dir = Path(work_dir)
        video = work_dir / "video.ts"
        audio = work_dir / "audio.pcm"
        out = work_dir / "final.mp4"
        have_video = video.exists() and video.stat().st_size > 1024
        have_audio = audio.exists() and audio.stat().st_size >= self.audio_rate * self.audio_channels * 2 // 5
        if not have_video and not have_audio:
            return FinalizeResult(None, None, None, "no usable video or audio was recorded")
        if out.exists():
            out.unlink()

        audio_duration = 0.0
        warmup = 0.0
        if have_audio:
            audio_duration = audio.stat().st_size / (self.audio_rate * self.audio_channels * 2)
            warmup = self.audio_warmup_s if audio_duration > self.audio_warmup_s + 0.15 else 0.0

        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
        if have_video:
            cmd += ["-i", str(video)]
        if have_audio:
            cmd += ["-f", "s16le", "-ar", str(self.audio_rate),
                    "-ac", str(self.audio_channels), "-i", str(audio)]
        audio_input = 1 if have_video else 0
        if have_audio:
            cmd += ["-filter_complex", self._audio_chain(audio_input, warmup)]
        if have_video:
            cmd += ["-map", "0:v:0", "-c:v", "copy", "-tag:v", "hvc1"]
            if have_audio:
                cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", self.audio_bitrate,
                        "-ar", str(self.audio_rate), "-ac", "1", "-shortest"]
            else:
                cmd += ["-an"]
        else:
            cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", self.audio_bitrate,
                    "-ar", str(self.audio_rate), "-ac", "1", "-vn"]
        cmd += ["-movflags", "+faststart", str(out)]
        log.info("finalize: ffmpeg inputs video=%s audio=%s warmup=%.3fs audio_duration=%.2fs",
                 have_video, have_audio, warmup, audio_duration)
        try:
            cp = self._run(cmd, timeout=self.mux_timeout_s)
        except subprocess.TimeoutExpired:
            return FinalizeResult(None, video if have_video else None,
                                  audio if have_audio else None, "ffmpeg finalize timed out")
        if cp.returncode != 0 or not out.exists() or out.stat().st_size < 100:
            if out.exists():
                try:
                    out.unlink()
                except OSError:
                    pass
            err = (cp.stderr or "").strip()[-1000:]
            log.error("finalize failed rc=%s: %s", cp.returncode, err)
            return FinalizeResult(None, video if have_video else None,
                                  audio if have_audio else None, "ffmpeg finalize failed: " + err)
        try:
            data = self.probe(out)
            stream_types = {s.get("codec_type") for s in data.get("streams", [])}
            if have_video and "video" not in stream_types:
                raise FinalizeError("final file has no video stream")
            if have_audio and "audio" not in stream_types:
                raise FinalizeError("final file has no audio stream")
            dur = float(data.get("format", {}).get("duration", 0) or 0)
            if dur <= 0:
                raise FinalizeError("final file duration is zero")
        except Exception as exc:
            log.error("finalize validation failed: %s", exc)
            return FinalizeResult(None, video if have_video else None,
                                  audio if have_audio else None, "validation failed: %s" % exc)
        log.info("finalize OK: %s size=%d duration=%.2fs streams=%s",
                 out, out.stat().st_size, dur, sorted(str(x) for x in stream_types))
        return FinalizeResult(out, video if have_video else None, audio if have_audio else None,
                              duration_s=dur)
