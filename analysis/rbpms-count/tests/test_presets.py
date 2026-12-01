"""Subject-model preset resolution, CLI parsing, and notebook sync checks."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import rbpms  # noqa: E402


class TestSubjectPresets(unittest.TestCase):
    def test_expected_presets_exist(self):
        self.assertIn("rat_retina", rbpms.SUBJECT_PRESETS)
        self.assertIn("pig_retina", rbpms.SUBJECT_PRESETS)
        self.assertEqual(rbpms.subject_label("rat_retina"), "Rat retina")
        self.assertEqual(rbpms.subject_label("pig_retina"), "Pig retina")

    def test_aliases_and_case_normalization(self):
        self.assertEqual(rbpms.normalize_subject(None), "rat_retina")
        self.assertEqual(rbpms.normalize_subject("rat"), "rat_retina")
        self.assertEqual(rbpms.normalize_subject("Rat Retina"), "rat_retina")
        self.assertEqual(rbpms.normalize_subject("pig"), "pig_retina")
        self.assertEqual(rbpms.normalize_subject("Pig-Retina"), "pig_retina")

    def test_unknown_subject_raises(self):
        with self.assertRaises(ValueError):
            rbpms.normalize_subject("mouse_retina")

    def test_resolve_settings_merges_overrides_without_mutating_preset(self):
        before = dict(rbpms.SUBJECT_PRESETS["pig_retina"]["settings"])
        resolved = rbpms.resolve_settings("pig_retina", min_contrast=1.05, channel=None)
        self.assertEqual(resolved["min_contrast"], 1.05)
        self.assertEqual(resolved["channel"], before["channel"])
        self.assertEqual(rbpms.SUBJECT_PRESETS["pig_retina"]["settings"], before)

    def test_cli_uses_subject_preset_and_allows_explicit_override(self):
        custom_pig = dict(rbpms.SUBJECT_PRESETS["pig_retina"],
                          settings={**rbpms.SUBJECT_PRESETS["pig_retina"]["settings"],
                                    "radius": 90, "min_contrast": 1.25})
        with mock.patch.dict(rbpms.SUBJECT_PRESETS, {"pig_retina": custom_pig}), \
             mock.patch.object(rbpms, "count", return_value=0) as m_count, \
             mock.patch.object(rbpms, "update_log"), \
             self.assertRaises(SystemExit) as ctx:
            rbpms.main(["count", "--subject", "pig_retina", "--min-contrast", "1.1"])
        self.assertEqual(ctx.exception.code, 0)
        kwargs = m_count.call_args.kwargs
        self.assertEqual(kwargs["subject"], "pig_retina")
        self.assertEqual(kwargs["radius"], 90)
        self.assertEqual(kwargs["min_contrast"], 1.1)

    def test_notebook_is_valid_json_and_exposes_both_subject_models(self):
        nb_path = ROOT / "rbpms_count.ipynb"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        code = "\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
        self.assertIn("SUBJECT_MODEL", code)
        self.assertIn("COUNT_SETTINGS_BY_SUBJECT", code)
        self.assertIn('"rat_retina"', code)
        self.assertIn('"pig_retina"', code)
        self.assertIn("rbpms.resolve_settings", code)


if __name__ == "__main__":
    unittest.main()
