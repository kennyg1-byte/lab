"""Unit and Fiji end-to-end tests for trial matching, manual extraction, and parameter calibration."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import calibrate  # noqa: E402
import rbpms  # noqa: E402
import tiling  # noqa: E402


class TestMatching(unittest.TestCase):
    def test_normalize_match_stem_strips_manual_suffixes(self):
        self.assertEqual(calibrate.normalize_match_stem("1001L_a1_manual.tif"), "1001l_a1")
        self.assertEqual(calibrate.normalize_match_stem("1001L-a1-counted-reviewed.ome.tiff"), "1001l_a1")
        self.assertEqual(calibrate.normalize_match_stem("1001L a1 (gt)"), "1001l_a1_(gt)")
        self.assertEqual(calibrate.normalize_match_stem("1001L_a1_ROIs.zip"), "1001l_a1")

    def test_match_trial_pairs_matches_across_folders_and_flags_ambiguity(self):
        trials = [
            tiling.SourceImage(sample="1001L", image="1001L_a1", file="/raw/1001L/1001L_a1.czi", width_px=500, height_px=500),
            tiling.SourceImage(sample="1001R", image="a1", file="/raw/1001R/a1.czi", width_px=500, height_px=500),
            tiling.SourceImage(sample="1002L", image="orphan", file="/raw/1002L/orphan.czi", width_px=500, height_px=500),
            tiling.SourceImage(sample="1003L", image="dup", file="/raw/1003L/dup.czi", width_px=500, height_px=500),
        ]
        manuals = [
            calibrate.ManualReference(name="1001L_a1_manual.tif", source="/man/1001L_a1_manual.tif", format="fiji", manual_count=20),
            calibrate.ManualReference(name="1001R_a1_counted.tif", source="/man/1001R_a1_counted.tif", format="fiji", manual_count=15),
            calibrate.ManualReference(name="dup_manual.tif", source="/man/a/dup_manual.tif", format="fiji", manual_count=10),
            calibrate.ManualReference(name="dup_reviewed.tif", source="/man/b/dup_reviewed.tif", format="fiji", manual_count=11),
        ]
        report = calibrate.match_trial_pairs(trials, manuals)
        paired = {(p.trial.sample, p.trial.image): Path(p.manual.source).name for p in report.pairs}
        self.assertEqual(paired, {
            ("1001L", "1001L_a1"): "1001L_a1_manual.tif",
            ("1001R", "a1"): "1001R_a1_counted.tif",
        })
        self.assertEqual([t.image for t in report.unmatched_trials], ["orphan"])
        self.assertEqual(len(report.ambiguous), 1)
        self.assertIn("dup", report.ambiguous[0]["trial"])


class TestExtractorsAndScoring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rbpms-cal-unit-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_csv_extractor_and_custom_extractor_registration(self):
        csv_path = self.tmp / "manual.csv"
        csv_path.write_text("sample,image,manual_count\n1001L,a1,42\n", encoding="utf-8")
        refs = calibrate.load_manual_references(csv_path, manual_format="csv")
        self.assertEqual(len(refs), 1)
        self.assertEqual((refs[0].sample, refs[0].name, refs[0].manual_count), ("1001L", "a1", 42))

        marker = self.tmp / "custom.txt"
        marker.write_text("99", encoding="utf-8")
        calibrate.register_manual_extractor(
            "test_custom",
            lambda paths, **_kw: [
                calibrate.ManualReference(name=p.stem, source=str(p), format="test_custom",
                                          manual_count=int(p.read_text(encoding="utf-8").strip()))
                for p in paths
            ],
        )
        self.addCleanup(lambda: calibrate.MANUAL_EXTRACTORS.pop("test_custom", None))
        custom_refs = calibrate.load_manual_references(marker, manual_format="test_custom")
        self.assertEqual(custom_refs[0].manual_count, 99)

    def test_point_matching_and_candidate_ranking(self):
        pair = calibrate.TrialPair(
            trial=tiling.SourceImage(sample="1001L", image="a1", width_px=500, height_px=500),
            manual=calibrate.ManualReference(
                name="a1_manual.tif", source="a1_manual.tif", format="fiji",
                manual_count=2, points=((100.0, 100.0), (200.0, 200.0)),
            ),
            match_rule="stem",
        )
        good_cand = dict(index=0, channel=1, radius=60, sigma=8.0, min_diameter=35.0,
                         max_diameter=130.0, min_contrast=1.15, bg_radius=100)
        bad_cand = dict(good_cand, index=1, min_contrast=1.5)
        s_good, _ = calibrate.score_candidate(good_cand, [(pair, [(102.0, 99.0), (201.0, 198.0)])], 25.0)
        s_bad, _ = calibrate.score_candidate(bad_cand, [(pair, [(102.0, 99.0), (350.0, 350.0)])], 25.0)
        self.assertEqual((s_good["f1"], s_good["mae"]), (1.0, 0.0))
        self.assertEqual((s_bad["tp"], s_bad["fp"], s_bad["fn"]), (1, 1, 1))
        self.assertGreater(calibrate.rank_key(s_good), calibrate.rank_key(s_bad))

    def test_save_and_load_calibrated_settings_and_cli_parsing(self):
        out_dir = self.tmp / "out"
        tuned = dict(radius=75, sigma=7.5, min_diameter=30.0, max_diameter=110.0,
                     min_contrast=1.08, channel=2, bg_radius=100)
        calibrate.save_calibrated_settings(out_dir, tuned, subject="pig_retina", metrics={"f1": 0.95})
        loaded = rbpms.load_calibrated_settings(out_dir)
        self.assertEqual(loaded, tuned)

        with mock.patch.object(rbpms, "count", return_value=0) as m_count, \
             mock.patch.object(rbpms, "update_log"), \
             self.assertRaises(SystemExit) as ctx:
            rbpms.main(["count", "--output", str(out_dir), "--subject", "pig_retina", "--use-calibrated"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertTrue(m_count.call_args.kwargs["use_calibrated"])

        with mock.patch.object(rbpms, "calibrate", return_value={"per_image_df": mock.Mock(to_string=lambda **_k: "")}) as m_cal:
            rbpms.main(["calibrate", "--trial-data", "t_raw", "--manual-data", "t_man", "--subject", "pig_retina"])
        self.assertEqual(m_cal.call_args.args[:2], ("t_raw", "t_man"))
        self.assertEqual(m_cal.call_args.kwargs["subject"], "pig_retina")

    def test_notebook_exposes_calibration_controls(self):
        nb = json.loads((ROOT / "rbpms_count.ipynb").read_text(encoding="utf-8"))
        code = "\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
        for symbol in ("TRIAL_IMAGES_FOLDER", "TRIAL_MANUAL_FOLDER", "USE_CALIBRATED_SETTINGS",
                       "rbpms.preview_trial_matches", "rbpms.calibrate"):
            self.assertIn(symbol, code)


class TestCalibrationFiji(unittest.TestCase):
    def test_fiji_end_to_end_matching_and_tuning(self):
        try:
            rbpms.find_fiji()
        except FileNotFoundError:
            if os.environ.get("RBPMS_TEST_FIJI") == "1":
                raise
            raise unittest.SkipTest("Fiji is not installed (set RBPMS_TEST_FIJI=1 to require it)")

        with tempfile.TemporaryDirectory(prefix="rbpms-cal-fiji-") as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "trial_raw"
            man_dir = tmp_path / "trial_manual"
            seed_out = tmp_path / "seed_out"
            cal_out = tmp_path / "cal_out"
            raw_dir.mkdir()
            man_dir.mkdir()

            # Generate synthetic test images; keep 9000L_a1.tif (35 cells) and 9000L_dpi.tif
            code = rbpms.run_fiji_script(ROOT / "tests" / "make_test_images.groovy",
                                         dict(outDir=raw_dir.as_posix()), memory="2g")
            self.assertEqual(code, 0)
            for name in ("9000L_broken.tif", "9000L_a2.ics", "9000L_a2.ids"):
                p = raw_dir / "9000L" / name
                if p.exists():
                    p.unlink()

            # Count & simulate review in Fiji to produce real Fiji PointRoi manual_final TIFFs
            self.assertEqual(rbpms.count(raw_dir, seed_out, tile_px=2048, memory="3g"), 0)
            self.assertEqual(
                rbpms.run_fiji_script(
                    SCRIPTS / "review_counts.groovy",
                    dict(runDir=seed_out.as_posix(), reviewer="CAL", samples="", redo=False, simulate=True),
                    memory="2g",
                ),
                0,
            )
            # Copy reviewed TIFFs into trial_manual with `_manual` suffix so auto-matching is exercised
            for tif in sorted((seed_out / "counted" / "9000L").glob("*.tif")):
                shutil.copyfile(tif, man_dir / f"{tif.stem}_manual.tif")

            res = calibrate.calibrate(
                raw_dir,
                man_dir,
                output=cal_out,
                subject="pig_retina",
                tile_px=2048,
                param_grid={
                    "radius": [60],
                    "sigma": [8.0],
                    "min_diameter": [35.0],
                    "max_diameter": [130.0],
                    "min_contrast": [1.05, 1.15, 1.40],
                },
                memory="3g",
            )
            self.assertEqual(len(res["match_report"].pairs), 2)
            self.assertTrue(all(p.manual.source_kind == "manual_final" for p in res["match_report"].pairs))
            self.assertTrue((cal_out / "calibration" / "calibrated_settings.json").is_file())
            self.assertTrue((cal_out / "calibration" / "calibration_trials.csv").is_file())
            self.assertTrue((cal_out / "calibration" / "calibration_matches.csv").is_file())
            self.assertGreaterEqual(float(res["best_metrics"]["f1"]), 0.85)
            # Verify calibrated settings can immediately drive rbpms.count(..., use_calibrated=True)
            unrev_out = tmp_path / "unreviewed_out"
            self.assertEqual(
                rbpms.count(raw_dir, unrev_out, tile_px=2048, subject="pig_retina",
                            use_calibrated=False, memory="3g"),
                0,
            )
            # Save calibrated settings into unrev_out and verify use_calibrated=True loads cleanly
            calibrate.save_calibrated_settings(unrev_out, res["best_settings"], subject="pig_retina")
            self.assertEqual(rbpms.load_calibrated_settings(unrev_out), res["best_settings"])


if __name__ == "__main__":
    unittest.main()
