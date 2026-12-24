"""Tests for the failure classifier (ticket #1175)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import failure_classifier as fc


def make_run(tmp, error=None, failures=None, log=""):
    run = Path(tmp) / "0123456789ab"
    (run / "out").mkdir(parents=True, exist_ok=True)
    status = {"id": "0123456789ab", "status": "failed", "error": error,
              "postflight": {"failures": failures or []}, "filename": "x.glb",
              "description": "a thing", "views": 4, "atlas": 512}
    (run / "status.json").write_text(json.dumps(status))
    if log:
        (run / "out" / "run.log").write_text(log)
    return run


class ClassifierTest(unittest.TestCase):
    def test_a_from_the_error_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="RuntimeError: correspondence failure: view_045.png is empty: object covers 0.00% of the frame (floor 0.50%)")
            c = fc.classify(r)
            self.assertEqual(c["class"], "A")
            self.assertEqual(c["source"], "error")
            self.assertFalse(c["error_field_null"])
            self.assertTrue(c["repairable"])

    def test_a_from_view_correspondence_iou_floor(self):
        """#1233: postflight view-correspondence floors belong to class A, not G."""
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error=("RuntimeError: correspondence failure: view_135.png does not correspond: "
                                     "best-panel IoU 0.170 (floor 0.20)"))
            c = fc.classify(r)
            self.assertEqual(c["class"], "A")
            self.assertEqual(c["label"], "object out of frame (scale)")
            self.assertEqual(c["source"], "error")
            self.assertIn("does not correspond", c["sentence"])
            self.assertTrue(c["repairable"])

    def test_a_from_same_camera_panel_correspondence_floor(self):
        """th-5eh: the correspondence floor now names an uncorresponded MOSS panel."""
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error=("RuntimeError: correspondence failure: panel 03 does not correspond: "
                                     "same-camera IoU 0.120 (floor 0.20)"))
            c = fc.classify(r)
            self.assertEqual(c["class"], "A")
            self.assertEqual(c["source"], "error")
            self.assertIn("same-camera IoU", c["sentence"])
            self.assertTrue(c["repairable"])

    def test_d_only_in_the_log_and_error_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error=None, log="error: unexpected argument '--out' found\n\nUsage: dustbake run --desc <DESC> <SCULTA> <OUT>\n")
            c = fc.classify(r)
            self.assertEqual(c["class"], "D")
            self.assertEqual(c["source"], "run.log")
            self.assertTrue(c["error_field_null"])

    def test_f_from_the_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error=None, log="ConnectionResetError: [Errno 104] Connection reset by peer\nError: moss generation failed\n")
            self.assertEqual(fc.classify(r)["class"], "F")

    def test_c_and_b(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="interrupted by a service restart; the run directory is kept")
            self.assertEqual(fc.classify(r)["class"], "C")
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="postflight correspondence failure: depth sheet (2048, 512) but MOSS sheet (2048, 2048); a")
            c = fc.classify(r)
            self.assertEqual(c["class"], "B")
            self.assertTrue(c["repairable"])

    def test_unknown_is_g_and_says_so_without_guessing(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="something nobody has classified yet")
            c = fc.classify(r)
            self.assertEqual(c["class"], "G")
            self.assertFalse(c["repairable"])
            self.assertTrue(c["no_repair_reason"])

    def test_g_quotes_the_error_field_before_the_log_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="RuntimeError: correspondence failure: atlas carries almost no UV: island",
                         log='postflight: {"atlas": {"atlas_px": [1024, 1024]}}\n')
            c = fc.classify(r)
            self.assertEqual(c["class"], "G")
            self.assertEqual(c["source"], "error")
            self.assertIn("atlas carries almost no UV", c["sentence"])
            self.assertNotIn("atlas_px", c["sentence"])

    def test_no_verdict_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="interrupted by a service restart")
            c = fc.classify(r)
            for bad in ("ok", "quality", "score", "usable", "grade"):
                self.assertNotIn(bad, c)


if __name__ == "__main__":
    unittest.main()
