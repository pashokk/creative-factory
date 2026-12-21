import tempfile
import unittest

from creative_factory.draft import SHARED, DraftError, DraftStore


class DraftTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = DraftStore(self._tmp.name)
        self.d = self.store.create("Word Cipher", ["9x16", "4x5"], 3, {"title": "Word Cipher"})

    def see_and_approve(self, v):
        for r in self.d.d["ratios"]:
            self.d.mark_previewed(v, r)
        self.d.approve(v)

    def test_defaults_three_angles_inherit_the_shared_packshot(self):
        self.assertEqual(self.d.versions(), [1, 2, 3])
        self.assertTrue(all(self.d.spec_for(v)["title"] == "Word Cipher" for v in (1, 2, 3)))

    def test_approval_needs_the_preview_in_every_ratio(self):
        with self.assertRaises(DraftError):
            self.d.approve(1)
        self.d.mark_previewed(1, "9x16")
        with self.assertRaises(DraftError):
            self.d.approve(1)
        self.d.mark_previewed(1, "4x5")
        self.d.approve(1)
        self.assertEqual(self.d.approved_versions(), [1])

    def test_editing_an_angle_clears_only_its_approval(self):
        for v in (1, 2, 3):
            self.see_and_approve(v)
        self.d.edit(2, {"cta": "INSTALL"})
        self.assertEqual(self.d.approved_versions(), [1, 3])
        self.assertEqual(self.d.spec_for(2)["cta"], "INSTALL")
        self.assertEqual(self.d.spec_for(1)["cta"], "PLAY NOW")

    def test_shared_edit_reaches_every_angle_that_inherits_it(self):
        for v in (1, 2, 3):
            self.see_and_approve(v)
        self.d.edit(2, {"tagline": "Mine"})
        self.see_and_approve(2)
        self.d.edit(SHARED, {"cta_color": "#ff0000"})
        self.assertEqual({self.d.spec_for(v)["cta_color"] for v in (1, 2, 3)}, {"#ff0000"})
        self.assertEqual(self.d.spec_for(2)["tagline"], "Mine")
        self.assertEqual(self.d.approved_versions(), [])

    def test_null_returns_a_field_to_the_shared_value(self):
        self.d.edit(1, {"title": "Other"})
        self.assertEqual(self.d.spec_for(1)["title"], "Other")
        self.d.edit(1, {"title": None})
        self.assertEqual(self.d.spec_for(1)["title"], "Word Cipher")
        self.assertEqual(self.d.overrides_for(1), {})

    def test_undo_restores_and_never_leaves_a_stale_approval(self):
        self.see_and_approve(1)
        self.d.edit(1, {"cta": "GO"})
        self.see_and_approve(1)
        self.assertEqual(self.d.approved_versions(), [1])
        self.d.undo(1)
        self.assertEqual(self.d.spec_for(1)["cta"], "PLAY NOW")
        self.assertEqual(self.d.approved_versions(), [], "the approval was for the edited packshot")
        with self.assertRaises(DraftError):
            self.d.undo(3)

    def test_final_specs_only_when_every_angle_is_approved(self):
        self.see_and_approve(1)
        self.see_and_approve(2)
        with self.assertRaises(DraftError) as e:
            self.d.final_specs()
        self.assertIn("v3", str(e.exception))
        self.see_and_approve(3)
        self.assertEqual(sorted(self.d.final_specs()), ["1", "2", "3"])

    def test_fewer_angles_drop_the_rest(self):
        self.d.edit(3, {"cta": "X"})
        self.see_and_approve(1)
        self.d.configure(angle_count=1)
        self.assertEqual(self.d.versions(), [1])
        self.assertEqual(list(self.d.final_specs()), ["1"])
        self.d.configure(angle_count=3)
        self.assertEqual(self.d.spec_for(3)["cta"], "PLAY NOW")

    def test_rejects_bad_input(self):
        for call in (lambda: self.d.edit(1, {"nope": 1}), lambda: self.d.edit(1, {"cta_color": "red"}),
                     lambda: self.d.edit(4, {}), lambda: self.d.configure(angle_count=4),
                     lambda: self.d.configure(ratios=["1x1"]), lambda: self.d.approve(SHARED)):
            with self.assertRaises(DraftError if call is not None else Exception):
                try:
                    call()
                except ValueError as e:  # packshot.validate
                    raise DraftError(str(e))

    def test_survives_a_reload(self):
        self.d.edit(1, {"cta": "GO"})
        again = self.store.get(self.d.id)
        self.assertEqual(again.spec_for(1)["cta"], "GO")
        with self.assertRaises(DraftError):
            self.store.get("../etc")


if __name__ == "__main__":
    unittest.main()
