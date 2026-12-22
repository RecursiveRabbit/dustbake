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


class RepairPlanTest(unittest.TestCase):
    def test_plan_offers_a_rerun_for_any_class(self):
        """Ruling 2026-12-20: every failed generation gets a new attempt on the current pipeline."""
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="error: unexpected argument '--out' found")
            p = repairs.plan(r)
            self.assertIn("re-run on the current pipeline and prompt", p["attempt"])
            self.assertIsNone(p["reason"])

    def test_plan_names_the_attempt_for_a(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="RuntimeError: correspondence failure: view_045.png is empty: object covers 0.00% of the frame")
            p = repairs.plan(r)
            self.assertIn("re-run on the current pipeline and prompt", p["attempt"])
            self.assertIsNone(p["reason"])

    def test_plan_names_the_attempt_for_c(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="interrupted by a service restart; the run directory is kept")
            p = repairs.plan(r)
            self.assertIn("re-run on the current pipeline and prompt", p["attempt"])


    def test_a_succeeded_job_is_named_not_failed_never_G(self):
        """#1175 follow-up: /failure on a non-failed run must not read as an unclassified failure."""
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "0123456789ab"
            (run / "out").mkdir(parents=True)
            (run / "status.json").write_text(json.dumps(
                {"id": "0123456789ab", "status": "succeeded", "error": None}))
            c = fc.classify(run)
            self.assertIs(c.get("failure"), False)
            self.assertIsNone(c["class"])
            self.assertEqual(c["label"], "not failed")
            self.assertEqual(c["status"], "succeeded")
            self.assertFalse(c["repairable"])
            self.assertTrue(c["no_repair_reason"])

    def test_a_failed_job_carries_failure_true(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = make_run(tmp, error="interrupted by a service restart")
            self.assertIs(fc.classify(r).get("failure"), True)


class AutoRepairTest(unittest.TestCase):
    def test_auto_repair_creates_one_linked_run_and_never_repairs_a_repair(self):
        """#1175: the drain's hook attempts the mechanical repair once, records the pointer."""
        import os
        from dustbake_dashboard import JobStore
        saved = os.environ.pop("DUSTBAKE_AUTO_REPAIR", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = JobStore(Path(tmp), mock=True)
                run_id = "bcdef0123456"
                run = Path(tmp) / run_id
                (run / "out").mkdir(parents=True)
                (run / "source").mkdir()
                (run / "source" / "x.glb").write_bytes(b"glb")
                (run / "out" / "run.log").write_text("Error: moss generation failed\n")
                (run / "status.json").write_text(json.dumps({
                    "id": run_id, "status": "failed", "error": None, "exit_code": 1,
                    "filename": "x.glb", "description": "a thing", "views": 4,
                    "atlas": 512, "created_at": "2026-12-14T00:00:00-05:00",
                    "repair_of": None, "repair_class": None, "repair_attempt": None,
                    "repair_trigger": None,
                }))
                store._auto_repair(run_id)
                new = [j for j in store.list() if j.get("repair_of") == run_id]
                self.assertEqual(len(new), 1)
                self.assertEqual(new[0].get("repair_class"), "F")
                self.assertEqual(new[0].get("repair_attempt"), 1)
                self.assertEqual(new[0].get("repair_trigger"), "auto")
                # same failed run again is not a second child while one exists/active
                store._auto_repair(run_id)
                self.assertEqual(len([j for j in store.list() if j.get("repair_of") == run_id]), 1)
                # a failed successor chains to a new attempt up to the cap (ruling 2026-12-20)
                repair_id = new[0]["id"]
                (Path(tmp) / repair_id / "out").mkdir(exist_ok=True)
                (Path(tmp) / repair_id / "source").mkdir(exist_ok=True)
                (Path(tmp) / repair_id / "source" / "x.glb").write_bytes(b"glb")
                (Path(tmp) / repair_id / "out" / "run.log").write_text("Error: moss generation failed\n")
                repaired = store._read(repair_id)
                repaired["status"] = "failed"
                repaired["error"] = None
                store._write(repair_id, repaired)
                store._auto_repair(repair_id)
                self.assertEqual(len([j for j in store.list() if j.get("repair_of") == repair_id]), 1)
                # any class gets one attempt (D too); a repeated non-mechanical class stops chaining
                other = "cdef01234567"
                otherout = Path(tmp) / other / "out"; otherout.mkdir(parents=True)
                (Path(tmp) / other / "source").mkdir()
                (Path(tmp) / other / "source" / "x.glb").write_bytes(b"glb")
                (otherout / "run.log").write_text("sculta: compile failed (exit 1)\n")
                (Path(tmp) / other / "status.json").write_text(json.dumps({
                    "id": other, "status": "failed",
                    "error": "sculta: compile failed (exit 1)",
                    "filename": "x.glb", "description": "a", "views": 4, "atlas": 512,
                    "created_at": "2026-12-14T00:00:00-05:00"}))
                store._auto_repair(other)
                first = [j for j in store.list() if j.get("repair_of") == other]
                self.assertEqual(len(first), 1)
                # the D successor fails the same way -> never chained again, needs pipeline/source work
                did = first[0]["id"]
                (Path(tmp) / did / "out").mkdir(exist_ok=True)
                (Path(tmp) / did / "out" / "run.log").write_text("sculta: compile failed (exit 1)\n")
                drec = store._read(did); drec["status"] = "failed"; drec["error"] = "sculta: compile failed (exit 1)"
                store._write(did, drec)
                result = repairs.attempt(store, did, trigger="auto")
                self.assertFalse(result["attempted"])
                self.assertTrue(result["needs_work"])
                self.assertEqual(len([j for j in store.list() if j.get("repair_of") == did]), 0)
        finally:
            if saved is not None:
                os.environ["DUSTBAKE_AUTO_REPAIR"] = saved

    def test_repair_keeps_the_control_label_and_pinned_seed(self):
        """th-2j7 (f6381c51efda -> 7e31b1c04bdb): a repair is the same request
        run again; a pinned A/B control must not silently lose its seed."""
        import os
        from dustbake_dashboard import JobStore
        saved = os.environ.pop("DUSTBAKE_AUTO_REPAIR", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = JobStore(Path(tmp), mock=True)
                run_id = "abcdef012345"
                run = Path(tmp) / run_id
                (run / "out").mkdir(parents=True)
                (run / "source").mkdir()
                (run / "source" / "x.glb").write_bytes(b"glb")
                (run / "out" / "run.log").write_text("Error: moss generation failed\n")
                (run / "status.json").write_text(json.dumps({
                    "id": run_id, "status": "failed", "error": None, "exit_code": 1,
                    "filename": "x.glb", "description": "a thing", "views": 4,
                    "atlas": 512, "created_at": "2026-12-16T00:00:00-05:00",
                    "control": "office-chair dense A/B pinned seed 424242",
                    "seed_requested": 424242,
                    "moss_prefix": "Unlit textured game asset, flat black background.\n\n",
                    "moss_neg_override": "photo, purple, colour cast",
                    "moss_enrich_override": "parts",
                    "repair_of": None, "repair_class": None, "repair_attempt": None,
                    "repair_trigger": None,
                }))
                store._auto_repair(run_id)
                new = [j for j in store.list() if j.get("repair_of") == run_id]
                self.assertEqual(len(new), 1)
                self.assertEqual(new[0].get("control"), "office-chair dense A/B pinned seed 424242")
                self.assertEqual(new[0].get("seed_requested"), 424242)
                self.assertEqual(new[0].get("moss_prefix"), "Unlit textured game asset, flat black background.\n\n")
                self.assertEqual(new[0].get("moss_neg_override"), "photo, purple, colour cast")
                self.assertEqual(new[0].get("moss_enrich_override"), "parts")
        finally:
            if saved is not None:
                os.environ["DUSTBAKE_AUTO_REPAIR"] = saved


    def test_attempt_cap_bounds_the_chain(self):
        import os
        from dustbake_dashboard import JobStore
        saved = os.environ.get("DUSTBAKE_RERUN_CAP")
        os.environ["DUSTBAKE_RERUN_CAP"] = "2"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = JobStore(Path(tmp), mock=True)
                root = "111111111111"
                run = Path(tmp) / root
                (run / "out").mkdir(parents=True); (run / "source").mkdir()
                (run / "source" / "x.glb").write_bytes(b"glb")
                (run / "out" / "run.log").write_text("Error: moss generation failed\n")
                (run / "status.json").write_text(json.dumps({
                    "id": root, "status": "failed", "error": None, "exit_code": 1,
                    "filename": "x.glb", "description": "x", "views": 4, "atlas": 512,
                    "created_at": "2026-12-14T00:00:00-05:00"}))
                child = "222222222222"
                cdir = Path(tmp) / child
                (cdir / "out").mkdir(parents=True); (cdir / "source").mkdir()
                (cdir / "source" / "x.glb").write_bytes(b"glb")
                (cdir / "out" / "run.log").write_text("Error: moss generation failed\n")
                (cdir / "status.json").write_text(json.dumps({
                    "id": child, "status": "failed", "error": None, "exit_code": 1,
                    "filename": "x.glb", "description": "x", "views": 4, "atlas": 512,
                    "created_at": "2026-12-14T01:00:00-05:00", "repair_of": root,
                    "repair_class": "F", "repair_attempt": 1, "repair_trigger": "auto"}))
                second = repairs.attempt(store, child, trigger="auto")
                self.assertFalse(second["attempted"])
                self.assertTrue(second["cap_reached"])
                self.assertIn("attempt cap reached (2/2)", second["reason"])
        finally:
            if saved is None:
                os.environ.pop("DUSTBAKE_RERUN_CAP", None)
            else:
                os.environ["DUSTBAKE_RERUN_CAP"] = saved


if __name__ == "__main__":
    unittest.main()
