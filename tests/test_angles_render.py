import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from PIL import Image

from creative_factory import elevenlabs, packshot, pipeline, qa
from creative_factory.pipeline import JobSpec, run_job
from creative_factory.registry import Registry

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def tone(path, seconds):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=330:duration={seconds}",
                    "-c:a", "libmp3lame", path], check=True)


class FakeDrive:
    """Just enough of Drive: files are local paths keyed by id, uploads are copied into `uploaded`."""

    def __init__(self, files, out):
        self.files, self.out, self.uploaded = files, out, []

    def download(self, file_id, dest):
        shutil.copy(self.files[file_id], dest)
        return dest

    def ensure_path(self, parent, *names):
        return "/".join((parent, *names))

    def find_folder_ci(self, parent, names):
        return None

    def ensure_folder(self, parent, name):
        return f"{parent}/{name}"

    def upload(self, path, parent_id, name=None):
        dst = os.path.join(self.out, name or os.path.basename(path))
        shutil.copy(path, dst)
        self.uploaded.append(os.path.basename(dst))
        return {"id": "x", "webViewLink": "https://example.test/" + os.path.basename(dst)}


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg missing")
class RenderAngles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.footage = os.path.join(cls.d, "footage.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x335577:s=540x960:r=30:d=40,drawbox=x=100:y=200:w=340:h=200:color=yellow:t=fill,drawtext=text=%{pts}:fontsize=80:x=150:y=500:fontcolor=white",
                        "-pix_fmt", "yuv420p", cls.footage], check=True)
        cls.icon = os.path.join(cls.d, "icon.png")
        Image.new("RGB", (256, 256), (220, 60, 60)).save(cls.icon)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.d, ignore_errors=True)

    def spec(self, n, ratios=("9x16", "16x9"), trim_len=26):
        angles = [{"name": f"Angle {i}", "hook": f"Hook {i}", "voice_id": "v", "music_prompt": "soft",
                   "lines": [{"start": 0.3, "text": f"Line one {i}."}, {"start": 20, "text": f"Play now {i}."}],
                   "effects": [{"type": "border_glow", "start": 3, "end": 5}, {"type": "sign", "start": 3.2, "end": 5}]
                   if i == 1 else [{"type": "text_tile", "start": 2, "end": 6, "text": "Can you solve it?"}]}
                  for i in range(1, n + 1)]
        ps = {str(i): packshot.new_spec(title="Word Cipher", tagline=f"Tagline {i}", icon="icon") for i in range(1, n + 1)}
        return JobSpec(game_folder_id="game", game="Word Cipher", concept="Hidden", footage_id="footage", logo_id="icon",
                       lines=[], voice_id="v", trim_len=trim_len, ratios=list(ratios), angle_count=n, angles=angles,
                       packshots=ps, subtitles="pop")

    def run_it(self, spec):
        # speed only: a fast preset and no full-frame blur (the blur itself is covered by the unchanged legacy path)
        self.enterContext(mock.patch.object(pipeline, "PRESET", "ultrafast"))
        self.enterContext(mock.patch.object(pipeline, "_fit", lambda w, h: (
            f"[0:v]split[a][b];[a]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}[bg];"
            f"[b]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")))
        out = tempfile.mkdtemp(dir=self.d)
        drive = FakeDrive({"footage": self.footage, "icon": self.icon}, out)
        registry = Registry(os.path.join(self.d, f"reg{len(os.listdir(self.d))}.json"))

        def speech_ts(text, voice, path):
            tone(path, 2.0)
            return [(w, i * 0.4, i * 0.4 + 0.3) for i, w in enumerate(text.split())]

        with mock.patch.object(elevenlabs, "speech_with_timestamps", speech_ts), \
                mock.patch.object(elevenlabs, "music", lambda prompt, length, path: tone(path, 5)):
            result = run_job(spec, drive, registry, os.path.join(self.d, "work" + os.path.basename(out)), lambda t: None)
        return result, out

    def test_two_angles_two_ratios_one_folder_named_v1_v2(self):
        # short clips to keep the test quick: the 30 s minimum is relaxed here and checked in the next test
        self.enterContext(mock.patch.object(pipeline, "MIN_TOTAL_S", 8))
        spec = self.spec(2, trim_len=6)
        for a in spec.angles:
            a["lines"][1]["start"] = 4.5
            a["effects"] = [{**e, "start": 1, "end": 3} for e in a["effects"]]
        result, out = self.run_it(spec)
        names = sorted(os.listdir(out))
        self.assertEqual(len(names), 4)
        self.assertEqual(len({n.split("_v")[0] for n in names}), 1, "same prefix and id for every angle")
        self.assertEqual(sorted({n.split("_")[1] for n in names}), ["v1", "v2"])
        for f in result["files"]:
            info = qa.probe(os.path.join(out, f["name"]))
            self.assertAlmostEqual(info.duration_s, 11, delta=0.3)  # 6 s gameplay + 5 s packshot
            self.assertTrue(info.has_audio)
            self.assertEqual((info.width, info.height), pipeline.RATIOS[f["ratio"]])
        self.assertEqual({f["version"] for f in result["files"]}, {1, 2})
        self.assertEqual(result["prefix"] + f"{result['creative_id']:03d}", names[0].split("_")[0])
        self.assertEqual([a["name"] for a in result["angles"]], ["Angle 1", "Angle 2"])

    def test_single_angle_without_effects_uses_the_packshot_too(self):
        spec = self.spec(1, ("9x16",))
        spec.angles[0]["effects"] = []
        result, out = self.run_it(spec)
        self.assertEqual(len(os.listdir(out)), 1)
        self.assertIn("_v1_9x16_", os.listdir(out)[0])
        (f,) = result["files"]
        self.assertTrue(f["qa_ok"], f["qa_problems"])  # a real-length ad passes the QA gate

    def test_old_single_creative_spec_still_renders_through_the_original_path(self):
        self.enterContext(mock.patch.object(pipeline, "MIN_TOTAL_S", 8))
        spec = JobSpec(game_folder_id="game", game="Word Cipher", concept="Hidden", footage_id="footage", logo_id="icon",
                       voice_id="v", trim_len=6, ratios=["9x16"], hook="Hook", music_prompt="soft",
                       lines=[{"start": 0.3, "text": "Line one."}, {"start": 7, "text": "Play now."}])
        with mock.patch.object(pipeline, "endcard_frames", wraps=pipeline.endcard_frames) as old_endcard:
            result, out = self.run_it(spec)
        old_endcard.assert_called_once()  # the original end card, not the packshot
        (name,) = os.listdir(out)
        self.assertIn("_v1_9x16_", name)
        self.assertNotIn("angles", result)
        self.assertAlmostEqual(qa.probe(os.path.join(out, name)).duration_s, 11, delta=0.3)


if __name__ == "__main__":
    unittest.main()
