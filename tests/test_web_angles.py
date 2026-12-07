import base64
import json
import os
import tempfile
import unittest
from unittest import mock

_DATA = tempfile.mkdtemp()
os.environ.update({"DEV_USER": "dev@appodeal.com", "DATA_DIR": _DATA,
                   "GOOGLE_SERVICE_ACCOUNT_B64": base64.b64encode(json.dumps({"client_email": "x"}).encode()).decode()})
for _k in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "BASE_URL"):
    os.environ.pop(_k, None)

from fastapi import HTTPException  # noqa: E402

from creative_factory import web  # noqa: E402

LINES = [{"start": 0.3, "text": "One."}, {"start": 30, "text": "Two."}]


def spec(**kw):
    angles = [{"name": f"A{i}", "hook": f"Hook {i}", "lines": [{"start": 0.3, "text": f"Say {i}"}]} for i in (1, 2, 3)]
    base = dict(game_folder_id="g", game="Word Cipher", concept="Hidden", footage_id="f", logo_id="l", voice_id="v",
                hook="Hook 1", lines=LINES, ratios=["9x16", "4x5"], angles=angles, angle_count=3)
    base.update(kw)
    return base


class Jobs(unittest.TestCase):
    def setUp(self):
        self.submit = mock.patch.object(web.worker, "submit", side_effect=lambda user, s: {"id": "j1", "spec": s}).start()
        self.addCleanup(mock.patch.stopall)

    def draft(self, n=3, ratios=("9x16", "4x5")):
        return web.create_draft({"game": "Word Cipher", "ratios": list(ratios), "angle_count": n,
                                 "shared": {"title": "Word Cipher"}}, "u")

    def approve_all(self, did, n=3):
        for v in range(1, n + 1):
            for r in ("9x16", "4x5"):
                web.packshot_preview(did, v, r, "u")
            web.approve_packshot(did, v, "u")

    def test_legacy_single_creative_is_accepted_as_before(self):
        s = spec()
        for k in ("angles", "angle_count", "ratios"):
            s.pop(k)
        out = web.create_job(s, "u")
        self.assertEqual(out["spec"]["angles"], [])
        self.assertEqual(out["spec"]["packshots"], {})

    def test_angles_need_an_approved_draft(self):
        with self.assertRaises(HTTPException) as e:
            web.create_job(spec(), "u")
        self.assertIn("draft_id", e.exception.detail)
        d = self.draft()
        with self.assertRaises(HTTPException) as e:
            web.create_job(spec(draft_id=d["id"]), "u")
        self.assertIn("not approved", e.exception.detail)
        self.submit.assert_not_called()

    def test_approved_draft_gives_the_packshots_and_overrides(self):
        d = self.draft()
        web.edit_packshot(d["id"], 2, {"changes": {"tagline": "Mine"}}, "u")
        self.approve_all(d["id"])
        # a client cannot sneak in its own packshots: they are replaced by the approved ones
        out = web.create_job(spec(draft_id=d["id"], packshots={"1": {"title": "HACK"}}), "u")["spec"]
        self.assertEqual(sorted(out["packshots"]), ["1", "2", "3"])
        self.assertEqual(out["packshots"]["2"]["tagline"], "Mine")
        self.assertEqual(out["packshots"]["1"]["title"], "Word Cipher")
        self.assertEqual(out["angles"][1]["packshot"], {"tagline": "Mine"})
        self.assertIsNone(out["angles"][0]["packshot"])

    def test_editing_after_approval_blocks_the_render(self):
        d = self.draft()
        self.approve_all(d["id"])
        web.edit_packshot(d["id"], 0, {"changes": {"cta": "INSTALL"}}, "u")
        with self.assertRaises(HTTPException) as e:
            web.create_job(spec(draft_id=d["id"]), "u")
        self.assertIn("v1, v2, v3", e.exception.detail)

    def test_draft_must_match_angle_count_and_sizes(self):
        d = self.draft(2)
        self.approve_all(d["id"], 2)
        with self.assertRaises(HTTPException) as e:
            web.create_job(spec(draft_id=d["id"]), "u")
        self.assertIn("2 angles", e.exception.detail)
        d = self.draft(3)
        self.approve_all(d["id"])
        with self.assertRaises(HTTPException) as e:
            web.create_job(spec(draft_id=d["id"], ratios=["9x16"]), "u")
        self.assertIn("sizes changed", e.exception.detail)

    def test_packshots_without_angles_are_refused(self):
        s = spec(packshots={"1": {}})
        s.pop("angles"), s.pop("angle_count")
        with self.assertRaises(HTTPException):
            web.create_job(s, "u")

    def test_approve_needs_the_previews(self):
        d = self.draft()
        with self.assertRaises(HTTPException):
            web.approve_packshot(d["id"], 1, "u")
        resp = web.packshot_preview(d["id"], 1, "9x16", "u")
        self.assertTrue(os.path.exists(resp.path))
        with self.assertRaises(HTTPException):
            web.packshot_preview(d["id"], 1, "16x9", "u")  # not a size of this ad

    def test_unknown_draft_and_bad_edit(self):
        with self.assertRaises(HTTPException) as e:
            web.get_draft("nope", "u")
        self.assertEqual(e.exception.status_code, 404)
        d = self.draft()
        with self.assertRaises(HTTPException):
            web.edit_packshot(d["id"], 1, {"changes": {"cta_color": "red"}}, "u")

    def test_jobs_list_shows_the_angle_count(self):
        web.store.create("u", spec())
        self.assertIn(3, [j["angles"] for j in web.list_jobs("u")])


class Suggestions(unittest.TestCase):
    def test_brief_steers_each_angle_away_from_the_others(self):
        self.assertEqual(web.angle_brief("stress hints", 1, 1, []), "stress hints")
        b = web.angle_brief("stress hints", 2, 3, [{"n": 1, "hook": "Can you crack it?", "lines": ["Think you're good?"]}])
        self.assertIn("angle 2 of 3", b)
        self.assertIn("Can you crack it?", b)
        self.assertIn("stress hints", b)
        self.assertIn("Do not reword", b)

    def test_suggest_all_runs_once_per_angle_and_passes_the_earlier_ones(self):
        briefs = []

        def fake(video, work, game, brief, duration, lang="EN", **kw):
            briefs.append(brief)
            n = len(briefs)
            return {"trim_start": 0, "trim_len": 30, "crop_top_pct": 4, "crop_bottom_pct": 0, "hook": f"Hook {n}",
                    "lines": [{"start": 0.3, "text": f"Line {n}"}], "music_prompt": "", "rationale": ""}

        with mock.patch.object(web.drive, "download", lambda fid, dest: dest), \
                mock.patch.object(web.qa, "probe", lambda p: mock.Mock(duration_s=60)), \
                mock.patch.object(web.analysis, "suggest", fake):
            web._run_analysis("t1", "Word Cipher", "f", "", "EN", total=3, every=True)
        task = web._analyses["t1"]
        self.assertEqual(task["status"], "done")
        self.assertEqual([r["hook"] for r in task["results"]], ["Hook 1", "Hook 2", "Hook 3"])
        self.assertIn("Hook 1", briefs[1])
        self.assertIn("Hook 2", briefs[2])
        self.assertNotIn("Hook 3", briefs[2])


if __name__ == "__main__":
    unittest.main()
