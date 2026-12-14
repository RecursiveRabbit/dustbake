"""Tests for the persisted /grade record (#1188)."""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import grading
from dustbake_dashboard import JobStore, make_handler


def _record(sha, at="2026-12-14T11:00:00-05:00"):
    return {"asset": {"job": "0123456789ab"}, "intent": "a thing", "at": {"value": at, "clock": "host"},
            "facts": {}, "sees": {}, "alignment": {}, "says": {},
            "artifact": {"glb": "model_textured.glb", "sha256": sha, "bytes": 10}}


class PersistTest(unittest.TestCase):
    def test_persist_writes_out_grade_json_and_reads_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "0123456789ab"
            (run / "out").mkdir(parents=True)
            rec = _record("a" * 64)
            out = grading.persist(run, rec)
            self.assertTrue((run / "out" / "grade.json").is_file())
            back = json.loads((run / "out" / "grade.json").read_text())
            self.assertEqual(back, out)
            self.assertEqual(back["artifact"]["sha256"], "a" * 64)

    def test_changed_artifact_archives_the_previous_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "0123456789ab"
            (run / "out").mkdir(parents=True)
            first = grading.persist(run, _record("a" * 64))
            second = grading.persist(run, _record("b" * 64, at="2026-12-14T11:05:00-05:00"))
            self.assertIn("supersedes", second)
            self.assertEqual(second["supersedes"]["sha256"], "a" * 64)
            archived = run / "out" / second["supersedes"]["archived"]
            self.assertTrue(archived.is_file())
            self.assertEqual(json.loads(archived.read_text())["artifact"]["sha256"], "a" * 64)
            # the live record is the new one
            live = json.loads((run / "out" / "grade.json").read_text())
            self.assertEqual(live["artifact"]["sha256"], "b" * 64)

    def test_same_artifact_regrade_has_no_supersedes(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "0123456789ab"
            (run / "out").mkdir(parents=True)
            grading.persist(run, _record("a" * 64))
            again = grading.persist(run, _record("a" * 64, at="2026-12-14T11:09:00-05:00"))
            self.assertNotIn("supersedes", again)
            self.assertEqual(json.loads((run / "out" / "grade.json").read_text())["at"]["value"],
                             "2026-12-14T11:09:00-05:00")


class GradeRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.tmp.name), mock=True)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          make_handler(self.store, {"localhost", "127.0.0.1"}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.job = "0123456789ab"
        run = Path(self.tmp.name) / self.job
        (run / "out").mkdir(parents=True)
        (run / "status.json").write_text(json.dumps(
            {"id": self.job, "status": "succeeded", "created_at": "2026-12-14T11:00:00-05:00",
             "filename": "x.glb", "description": "a thing", "files": []}))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_ungraded_job_says_ungraded(self):
        status, body = self.get(f"/api/jobs/{self.job}/grade")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not graded")
        status, job = self.get(f"/api/jobs/{self.job}")
        self.assertEqual(status, 200)
        self.assertFalse(job["grade"]["graded"])

    def test_the_job_list_carries_the_grade_marker(self):
        # #1195: a reader counting graded jobs from the list could not see it before
        status, body = self.get("/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual([j["grade"]["graded"] for j in body["jobs"]], [False])
        grading.persist(Path(self.tmp.name) / self.job, _record("d" * 64))
        status, body = self.get("/api/jobs")
        self.assertEqual([j["grade"]["graded"] for j in body["jobs"]], [True])
        self.assertEqual(body["jobs"][0]["grade"]["artifact_sha256"], "d" * 64)

    def test_graded_record_read_back_without_calling_the_model(self):
        grading.persist(Path(self.tmp.name) / self.job, _record("c" * 64))
        real_see, real_align = grading.see, grading.alignment
        grading.see = lambda *a, **k: (_ for _ in ()).throw(AssertionError("/see called on read"))
        grading.alignment = lambda *a, **k: (_ for _ in ()).throw(AssertionError("CLIP called on read"))
        try:
            status, body = self.get(f"/api/jobs/{self.job}/grade")
            self.assertEqual(status, 200)
            self.assertEqual(body["artifact"]["sha256"], "c" * 64)
            status, job = self.get(f"/api/jobs/{self.job}")
            self.assertTrue(job["grade"]["graded"])
            self.assertEqual(job["grade"]["artifact_sha256"], "c" * 64)
        finally:
            grading.see, grading.alignment = real_see, real_align


if __name__ == "__main__":
    unittest.main()
