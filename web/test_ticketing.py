import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dustbake_dashboard import JobStore
import ticketing

HOUSE = ZoneInfo("America/Detroit")


class StubBeadsClient:
    """Stands in for the bd CLI: records what the sweep asked for, answers lookups."""

    def __init__(self):
        self.created = []
        self.comments = []
        self.by_ref = {}
        self._n = 0

    def find_by_external_ref(self, ref):
        return self.by_ref.get(ref)

    def create(self, title, description, external_ref, assignee, labels):
        self._n += 1
        row = {"id": "th-%03d" % self._n, "title": title, "description": description,
               "external_ref": external_ref, "assignee": assignee, "labels": labels}
        self.created.append(row)
        self.by_ref[external_ref] = row
        return row

    def comment(self, bead_id, text):
        self.comments.append({"bead": bead_id, "text": text})
        return "ok"


class TicketingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = JobStore(self.root, mock=True)
        self.client = StubBeadsClient()
        self.since = datetime(2026, 12, 15, 0, 0, tzinfo=HOUSE)
        self.now = datetime(2026, 12, 15, 8, 0, tzinfo=HOUSE)

    def tearDown(self):
        self.tmp.cleanup()

    def write_job(self, job_id, **fields):
        job_dir = self.root / job_id
        (job_dir / "out").mkdir(parents=True, exist_ok=True)
        job = {"id": job_id, "filename": "thing.glb", "description": "a small wooden chair",
               "views": 4, "atlas": 512, "status": "failed",
               "created_at": "2026-12-15T07:00:00-05:00",
               "started_at": "2026-12-15T07:00:01-05:00",
               "finished_at": "2026-12-15T07:01:00-05:00",
               "exit_code": 1, "error": None, "files": []}
        job.update(fields)
        (job_dir / "status.json").write_text(json.dumps(job), encoding="utf-8")
        return job_dir

    def sweep(self):
        return ticketing.sweep(self.store, client=self.client, now=self.now, since=self.since)

    def test_failed_job_files_one_bead_with_all_fields(self):
        job_dir = self.write_job("aaaaaaaaaaaa", postflight={
            "ok": False,
            "failures": ["view_045.png is empty: object covers 0.00% of the frame (floor 0.50%)"],
            "views": [{"view": "view_045.png", "bg_fraction": 0.0, "iou": 0.0}],
            "atlas": {"atlas_px": [512, 512], "island_area_fraction": 0.0056,
                      "island_black_fraction": 0.98}})
        (job_dir / "out" / "run.log").write_text(
            "moss: submitted\nview_045.png is empty: object covers 0.00% of the frame (floor 0.50%)\n",
            encoding="utf-8")

        result = self.sweep()
        self.assertEqual(len(self.client.created), 1, result)
        bead = self.client.created[0]
        self.assertEqual(bead["assignee"], "lark")
        self.assertEqual(bead["labels"], ["kevu"])
        self.assertEqual(bead["external_ref"], "dustbake:aaaaaaaaaaaa")
        self.assertIn("aaaaaaaaaaaa", bead["title"])
        self.assertIn("class A", bead["title"])
        body = bead["description"]
        for needle in ("aaaaaaaaaaaa", "a small wooden chair", "island_area_fraction=0.0056",
                       "view_045.png is empty", "status.json error field",
                       "http://100.64.0.1:18900/api/jobs/aaaaaaaaaaaa",
                       "http://100.64.0.1:18900/api/jobs/aaaaaaaaaaaa/log",
                       "@kevu", "class A", "run log"):
            self.assertIn(needle, body)
        record = json.loads((job_dir / "ticket.json").read_text())
        self.assertEqual(record["bead"]["id"], bead["id"])
        self.assertEqual(record["external_ref"], "dustbake:aaaaaaaaaaaa")

        # a second sweep does nothing: one bead, no comments
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(self.client.comments, [])

    def test_repair_attempt_appends_to_the_same_bead(self):
        self.write_job("bbbbbbbbbbbb")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        bead_id = self.client.created[0]["id"]

        # a repair run is created for the root -> one comment, no new bead
        repair_dir = self.write_job("cccccccccccc", status="queued", repair_of="bbbbbbbbbbbb",
                                    repair_class="B", repair_attempt=1, repair_trigger="auto",
                                    created_at="2026-12-15T07:02:00-05:00",
                                    finished_at=None)
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(len(self.client.comments), 1)
        self.assertEqual(self.client.comments[0]["bead"], bead_id)
        self.assertIn("cccccccccccc", self.client.comments[0]["text"])

        # the repair run fails -> one more comment, still the same bead
        (repair_dir / "out" / "run.log").write_text(
            "postflight correspondence failure: depth sheet (2048, 1024) but MOSS sheet (2048, 512)\n",
            encoding="utf-8")
        status = json.loads((repair_dir / "status.json").read_text())
        status.update(status="failed",
                      error="RuntimeError: correspondence failure: depth sheet (2048, 1024) but MOSS sheet (2048, 512)")
        (repair_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(len(self.client.comments), 2)
        self.assertIn("FAILED", self.client.comments[1]["text"])
        for text in (c["text"] for c in self.client.comments):
            self.assertNotIn("@", text, "an appended comment must name nobody (wake once)")

    def test_flag_after_success_files_a_bead_and_appends_on_again(self):
        job_dir = self.write_job("dddddddddddd", status="succeeded", exit_code=0,
                                 error=None)
        (job_dir / "flag.json").write_text(json.dumps({
            "job": "dddddddddddd",
            "flags": [{"at": "2026-12-15T07:10:00.100000-05:00", "by": "dova",
                       "whats_wrong": "texture is inverted"}]}), encoding="utf-8")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        bead = self.client.created[0]
        self.assertIn("texture is inverted", bead["description"])
        self.assertIn("user report", bead["description"])

        flags = json.loads((job_dir / "flag.json").read_text())
        flags["flags"].append({"at": "2026-12-15T07:20:00.200000-05:00", "by": "dova",
                               "whats_wrong": "and the second view is blank"})
        (job_dir / "flag.json").write_text(json.dumps(flags), encoding="utf-8")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(len(self.client.comments), 1)
        self.assertIn("and the second view is blank", self.client.comments[0]["text"])

    def test_since_gate_skips_failures_older_than_the_feature(self):
        self.write_job("eeeeeeeeeeee", finished_at="2026-12-14T09:00:00-05:00",
                       created_at="2026-12-14T08:59:00-05:00",
                       started_at="2026-12-14T08:59:10-05:00")
        result = self.sweep()
        self.assertEqual(self.client.created, [])
        self.assertEqual(result["actions"], [])

    def test_existing_bead_by_external_ref_is_adopted_not_duplicated(self):
        self.write_job("ffffffffffff")
        self.client.by_ref["dustbake:ffffffffffff"] = {"id": "th-999", "title": "already there"}
        self.sweep()
        self.assertEqual(self.client.created, [])
        record = json.loads((self.root / "ffffffffffff" / "ticket.json").read_text())
        self.assertEqual(record["bead"]["id"], "th-999")

    def test_succeeded_job_unflagged_is_never_ticketed(self):
        self.write_job("999999999999", status="succeeded", exit_code=0)
        self.sweep()
        self.assertEqual(self.client.created, [])
        self.assertFalse((self.root / "999999999999" / "ticket.json").exists())

    def test_health_counts_filed_tickets(self):
        self.write_job("1234567890ab")
        self.sweep()
        h = ticketing.health(self.store)
        self.assertEqual(h["filed"], 1)
        self.assertEqual(h["carrier"], "beads")


if __name__ == "__main__":
    unittest.main()
