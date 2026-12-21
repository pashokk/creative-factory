import unittest
from unittest.mock import patch

from creative_factory import packshot, pipeline as p


class SoftLaunch(unittest.TestCase):
    def setUp(self):
        self.angle = dict(trim_len=26, voice_id="voice", hook="Which one?",
                          lines=[dict(start=0.3, text="Watch this")])
        self.job = p.JobSpec("folder", "Word Cipher", "Test", "source", "icon",
                             angles=[self.angle], soft_launch=True, limit_mb=25,
                             packshots={"1": packshot.new_spec(title="Word Cipher")})

    def test_duration(self):
        for length in (21, 26, 50):
            self.angle["trim_len"] = length
            self.assertEqual(p.validate(self.job), [])
        for length in (20, 51):
            self.angle["trim_len"] = length
            self.assertTrue(p.validate(self.job))

    def test_intro_and_budget(self):
        self.angle["hook"] = ""
        self.assertTrue(p.validate(self.job))
        self.angle["intro_id"] = "clip"
        self.assertEqual(p.validate(self.job), [])
        for cap in (19, 31):
            self.job.limit_mb = cap
            self.assertTrue(p.validate(self.job))

    @patch.object(p, "_run")
    @patch.object(p, "_duration", return_value=1)
    @patch.object(p.elevenlabs, "speech_with_timestamps", return_value=[("Watch", 0, 0.4)])
    def test_audio_and_captions(self, speech, duration, run):
        sub = p._angle_spec(self.job, p.angles_mod.resolve(self.job)[0])
        _, words = p.build_audio(sub, ".", 35, "out.m4a", lambda _: None)
        self.assertAlmostEqual(words[0][1], 4.3)
        self.assertIn("adelay=4300", str(run.call_args))
        duration.return_value = 26
        with self.assertRaisesRegex(ValueError, "packshot"):
            p.build_audio(sub, ".", 35, "out.m4a", lambda _: None)
