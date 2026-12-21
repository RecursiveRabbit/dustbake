"""Tests for the /grade route and the grading gate (ticket #1161).

No network, no model: the refusal paths and the structural rule are what is
tested here.  The live legs (asset_facts, /see, CLIP) are exercised by one
POST /grade on a real run, which the ticket's acceptance names.
"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import grading
from dustbake_dashboard import JobStore, make_handler


class GradeRuleTest(unittest.TestCase):
    def test_a_verdict_key_is_refused(self):
        for key in ("quality", "ok", "usable", "grade", "score"):
            with self.assertRaises(grading.GradeRefused):
                grading.assert_no_verdict({"asset": "x", key: True})

    def test_no_verdict_keys_among_the_blocks(self):
        rec = grading.assert_no_verdict({"asset": "x", "intent": "y", "at": {}, "facts": {},
                                         "sees": {}, "alignment": {}, "says": {}})
        self.assertEqual(sorted(rec), ["alignment", "asset", "at", "facts", "intent", "says", "sees"])

    def test_grade_refuses_a_run_with_no_intent_sentence(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "0123456789ab"
            run.mkdir()
            (run / "status.json").write_text(json.dumps({"id": "0123456789ab", "description": ""}))
            with self.assertRaises(grading.GradeRefused) as ctx:
                grading.grade(run)
            self.assertIn("intent", str(ctx.exception))

    def test_moss_block_hashes_sheet_and_carries_verbatim_prompt_neg_seed_pointers(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "0123456789ab"
            out = run / "out"; out.mkdir(parents=True)
            (out / "moss.png").write_bytes(b"MOSSSHEET")
            status = {"id": "0123456789ab", "seed": 42, "seed_pinned": True,
                      "moss_prompt": "PREFIX + a chair", "moss_neg": "photo, text",
                      "moss_source": "moss_one.py",
                      "moss_generator": {"workflow": "moss_depth.py", "unet": "u"}}
            block = grading.moss_identity(run, status, {}, "view_045.png")
            self.assertEqual(block["image"], "moss.png")
            self.assertIs(block["present"], True)
            self.assertEqual(block["sha256"], hashlib.sha256(b"MOSSSHEET").hexdigest())
            self.assertEqual(block["bytes"], 9)
            self.assertEqual(block["prompt"], "PREFIX + a chair")
            self.assertEqual(block["neg"], "photo, text")
            self.assertEqual(block["seed"], 42)
            self.assertIs(block["seed_pinned"], True)
            self.assertEqual(block["source"], "moss_one.py")
            self.assertEqual(block["generator"]["unet"], "u")
            self.assertIs(block["recorded"], True)
            self.assertEqual(block["rendered_view_measured"], "view_045.png")
            # run.json fallback for prompt/neg/seed when status lacks them
            fallback = grading.moss_identity(run, {},
                                             {"moss_prompt": "R", "moss_neg": "N", "seed": 7}, "view_045.png")
            self.assertEqual((fallback["prompt"], fallback["neg"], fallback["seed"]), ("R", "N", 7))
            # pre-addendum job: sheet hashed, prompt not recorded
            old = grading.moss_identity(run, {}, {}, "view_045.png")
            self.assertIs(old["recorded"], False)
            self.assertIsNone(old["prompt"])
            self.assertIsNotNone(old["sha256"])
            # no sheet at all
            (out / "moss.png").unlink()
            gone = grading.moss_identity(run, {}, {}, None)
            self.assertIs(gone["present"], False)
            self.assertIsNone(gone["sha256"])
            grading.assert_no_verdict({"asset": {}, "moss": block})

    def test_module_constants_are_named(self):
        # the controls the alignment subtracts are printed in the record
        self.assertTrue(grading.FORMAT_LINE)
        self.assertTrue(grading.WRONG_LINE)

    def test_maker_sentence_is_quoted_from_the_run_record_or_empty(self):
        """#1151: the maker's sentence is quoted with its source, or empty and saying so — never generated."""
        self.assertEqual(grading.maker_says({}, {}).get("maker_sentence"), None)
        self.assertIn("never generated", grading.maker_says({}, {})["note"])
        says = grading.maker_says({}, {"maker_sentence": "not usable as textured",
                                       "maker_sentence_by": "lark",
                                       "maker_sentence_at": "2026-12-14"})
        self.assertEqual(says["maker_sentence"], "not usable as textured")
        self.assertEqual(says["source"], "run.json")
        self.assertEqual(says["by"], "lark")
        self.assertEqual(says["at"], "2026-12-14")
        says2 = grading.maker_says({"maker_sentence": "from status"}, {"maker_sentence": "from run"})
        self.assertEqual(says2["source"], "status.json")
        self.assertEqual(says2["maker_sentence"], "from status")


class GradeRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.tmp.name), mock=True)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          make_handler(self.store, {"localhost", "127.0.0.1"}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def post(self, path, value):
        data = json.dumps(value).encode()
        request = urllib.request.Request(self.base + path, data=data, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Requested-With", "XMLHttpRequest")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_grade_needs_a_job_id(self):
        status, body = self.post("/grade", {})
        self.assertEqual(status, 400)
        self.assertIn("job", body["error"])

    def test_grade_unknown_job_is_404(self):
        status, body = self.post("/grade", {"job": "0123456789ab"})
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
