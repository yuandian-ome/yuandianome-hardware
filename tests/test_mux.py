import unittest

from yuandianome.config import FinalizeSettings
from yuandianome.mux import MediaFinalizer


class MuxAudioChainTests(unittest.TestCase):
    def test_chain_without_filter_is_unchanged(self):
        finalizer = MediaFinalizer()
        self.assertEqual(
            finalizer._audio_chain(1, 1.0),
            "[1:a]pan=mono|c0=c0,atrim=start=1.000,asetpts=PTS-STARTPTS,"
            "adelay=1000:all=1[a]",
        )
        self.assertEqual(
            finalizer._audio_chain(0, 0.0),
            "[0:a]pan=mono|c0=c0,asetpts=PTS-STARTPTS[a]",
        )

    def test_filter_runs_after_trim_before_delay_and_without_warmup(self):
        af = "highpass=f=160,afftdn=nr=8:nf=-38:tn=1,volume=1.4"
        finalizer = MediaFinalizer(audio_filter=af)
        self.assertEqual(
            finalizer._audio_chain(1, 1.0),
            "[1:a]pan=mono|c0=c0,atrim=start=1.000,asetpts=PTS-STARTPTS,"
            + af + ",adelay=1000:all=1[a]",
        )
        self.assertEqual(
            finalizer._audio_chain(0, 0.0),
            "[0:a]pan=mono|c0=c0,asetpts=PTS-STARTPTS," + af + "[a]",
        )

    def test_config_accepts_audio_filter_and_keeps_default_empty(self):
        self.assertEqual(FinalizeSettings.from_dict({}).audio_filter, "")
        settings = FinalizeSettings.from_dict({"audio_filter": "highpass=f=160"})
        self.assertEqual(settings.audio_filter, "highpass=f=160")


if __name__ == "__main__":
    unittest.main()
