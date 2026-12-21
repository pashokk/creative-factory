import os
import shutil
import subprocess
import tempfile
import unittest

from creative_factory import angles, effects, packshot, qa
from creative_factory.pipeline import JobSpec, validate

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
LINES = [{"start": 0.3, "text": "First."}, {"start": 20, "text": "Second."}]


def spec(**kw):
    base = dict(game_folder_id="g", game="Word Cipher", concept="Hidden", footage_id="f", logo_id="l",
                voice_id="v", lines=LINES, hook="Can you?")
    base.update(kw)
    return JobSpec(**base)


def angle(name, hook, **kw):
    return {"name": name, "hook": hook, "lines": [{"start": 0.3, "text": hook + " said."}], **kw}


def packs(n):
    return {str(i): packshot.new_spec(title="WC") for i in range(1, n + 1)}


class LegacyMapsToAngleOne(unittest.TestCase):
    def test_old_spec_is_one_angle_with_its_fields(self):
        s = spec(trim_start=3, trim_len=41, crop_top_pct=5, music_prompt="soft")
        (a,) = angles.resolve(s)
        self.assertEqual((a.version, a.name, a.hook, a.lines), (1, "Angle 1", "Can you?", LINES))
        self.assertEqual((a.voice_id, a.footage_id, a.trim_start, a.trim_len, a.crop_top_pct, a.music_prompt),
                         ("v", "f", 3, 41, 5, "soft"))
        self.assertTrue(angles.is_legacy(s))
        self.assertEqual(validate(s), [])

    def test_stored_job_dict_without_new_fields_still_loads(self):
        old = {k: v for k, v in spec().__dict__.items() if k not in ("angle_count", "angles", "packshots")}
        self.assertEqual(validate(JobSpec(**old)), [])

    def test_legacy_messages_are_not_prefixed(self):
        problems = validate(spec(trim_len=10, lines=[]))
        self.assertTrue(any(p.startswith("total length is 15s") for p in problems))
        self.assertIn("add at least one voiceover line and no empty lines", problems)
        self.assertIn("voice_id is required", validate(spec(voice_id="")))


class AngleList(unittest.TestCase):
    def test_numbers_inherits_and_names(self):
        s = spec(angles=[angle("Teaser", "A"), angle("", "B", voice_id="v2", trim_len=35)], angle_count=2, packshots=packs(2))
        a, b = angles.resolve(s)
        self.assertEqual([a.version, b.version], [1, 2])
        self.assertEqual(b.name, "Angle 2")
        self.assertEqual((a.voice_id, b.voice_id, a.trim_len, b.trim_len), ("v", "v2", 40.0, 35.0))
        self.assertEqual(validate(s), [])

    def test_limits_count_and_duplicates(self):
        four = [angle(str(i), f"h{i}") for i in range(4)]
        self.assertTrue(validate(spec(angles=four, angle_count=4, packshots=packs(4))))
        self.assertTrue(any("different names" in p for p in validate(spec(
            angles=[angle("a", "h1"), angle("A", "h2")], angle_count=2, packshots=packs(2)))))
        same = [angle("a", "h", lines=LINES), angle("b", "h", lines=LINES)]
        self.assertTrue(any("must differ" in p for p in validate(spec(angles=same, angle_count=2, packshots=packs(2)))))
        self.assertTrue(any("angle_count" in p for p in validate(spec(angles=[angle("a", "h")], angle_count=3, packshots=packs(1)))))

    def test_each_angle_is_checked_and_named_in_the_message(self):
        s = spec(angles=[angle("a", "h1"), angle("b", "h2", trim_len=5)], angle_count=2, packshots=packs(2))
        self.assertTrue(any(p.startswith("v2 (b): total length") for p in validate(s)))

    def test_needs_a_packshot_per_angle(self):
        s = spec(angles=[angle("a", "h1"), angle("b", "h2")], angle_count=2, packshots=packs(1))
        self.assertIn("no approved packshot for angle 2", validate(s))

    def test_effects_must_fit_the_gameplay(self):
        late = {"type": "sign", "start": 39, "end": 42}
        s = spec(angles=[angle("a", "h1", effects=[late])], angle_count=1, packshots=packs(1))
        self.assertTrue(any("effects" in p and "after the gameplay" in p for p in validate(s)))


class Effects(unittest.TestCase):
    def test_graph_has_one_overlay_per_edit_and_ends_at_dst(self):
        g = effects.graph([{"type": "border_glow", "start": 1, "end": 2}, {"type": "sign", "start": 1, "end": 2}],
                          "g", "vout", 540, 960)
        self.assertEqual(g.count("overlay="), 2)
        self.assertTrue(g.endswith("[vout]"))
        self.assertEqual(effects.graph([], "g", "vout", 540, 960), "[g]null[vout]")

    def test_rejects_bad_input(self):
        for bad in ({"type": "nope", "start": 0, "end": 1}, {"type": "border_glow", "start": 2, "end": 1},
                    {"type": "border_glow", "start": 0, "end": 1, "color": "red"},
                    {"type": "sign", "start": 0, "end": 1, "shape": "star"},
                    {"type": "text_tile", "start": 0, "end": 1, "text": "x" * 61}):
            with self.assertRaises(ValueError, msg=bad):
                effects.validate([bad])

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg missing")
    def test_graph_renders_in_ffmpeg(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = os.path.join(d, "s.mp4"), os.path.join(d, "o.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=270x480:r=30:d=3",
                            "-pix_fmt", "yuv420p", src], check=True)
            edits = [{"type": "border_glow", "start": 0.5, "end": 2}, {"type": "sign", "start": 0.7, "end": 2, "text": "FAIL"},
                     {"type": "text_tile", "start": 1, "end": 2.5, "text": "Hi"}]
            fc = "[0:v]null[g];" + effects.graph(edits, "g", "vout", 270, 480)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-filter_complex", fc, "-map", "[vout]", dst], check=True)
            self.assertAlmostEqual(qa.probe(dst).duration_s, 3, delta=0.2)


class Packshot(unittest.TestCase):
    def test_edit_is_non_destructive_and_validated(self):
        s = packshot.new_spec(title="Game")
        self.assertEqual(packshot.edit_spec(s, {"cta": "INSTALL"})["cta"], "INSTALL")
        self.assertEqual(s["cta"], "PLAY NOW")
        for bad in ({"nonsense": 1}, {"background": "blue"}, {"title": "x" * 41}, {"cta_color": "#12"}, {"icon": 5}):
            with self.assertRaises(ValueError, msg=bad):
                packshot.edit_spec(s, bad)

    def test_preview_per_ratio_has_the_right_size_and_changes_with_the_spec(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            for ratio, (w, h) in packshot.RATIOS.items():
                out = os.path.join(d, ratio + ".png")
                packshot.render_preview(packshot.new_spec(title="Word Cipher", tagline="Crack it"), out, w // 2, h // 2, ratio)
                self.assertEqual(Image.open(out).size, (w // 2, h // 2))
            a, b = os.path.join(d, "a.png"), os.path.join(d, "b.png")
            packshot.render_preview(packshot.new_spec(title="X"), a, 270, 480, "9x16")
            packshot.render_preview(packshot.new_spec(title="X", cta_color="#ff0000"), b, 270, 480, "9x16")
            self.assertNotEqual(open(a, "rb").read(), open(b, "rb").read())

    def test_icon_and_background_image_are_drawn(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            icon, bg, out = (os.path.join(d, n) for n in ("i.png", "b.png", "o.png"))
            Image.new("RGB", (200, 200), (255, 0, 0)).save(icon)
            Image.new("RGB", (100, 100), (0, 0, 255)).save(bg)
            packshot.render_preview(packshot.new_spec(), out, 270, 480, "9x16", icon, bg)
            img = Image.open(out).convert("RGB")
            self.assertEqual(img.getpixel((5, 5)), (0, 0, 255))  # background image
            self.assertEqual(img.getpixel((135, 150)), (255, 0, 0))  # icon, centred in the upper part


if __name__ == "__main__":
    unittest.main()
