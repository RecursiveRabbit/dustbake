"""Tests for the failure classifier and the repair plan (ticket #1175)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import failure_classifier as fc
import repairs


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
            self.assertFalse(c["repairable"])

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

    def test_no_verdict_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="interrupted by a service restart")
            c = fc.classify(r)
            for bad in ("ok", "quality", "score", "usable", "grade"):
                self.assertNotIn(bad, c)


class RepairPlanTest(unittest.TestCase):
    def test_plan_refuses_a_class_with_no_mechanical_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="RuntimeError: correspondence failure: view_045.png is empty: object covers 0.00% of the frame")
            p = repairs.plan(r)
            self.assertIsNone(p["attempt"])
            self.assertTrue(p["reason"])

    def test_plan_names_the_attempt_for_c(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="interrupted by a service restart; the run directory is kept")
            p = repairs.plan(r)
            self.assertIn("resubmit", p["attempt"])


if __name__ == "__main__":
    unittest.main()
