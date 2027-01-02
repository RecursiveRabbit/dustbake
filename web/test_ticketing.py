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
        self.closed = []
        self.reopened = []
        self.close_fails = 0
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

    def close(self, bead_id, reason):
        if self.close_fails:
            self.close_fails -= 1
            raise ticketing.BeadsError("bd close failed (rc=1): assignee is lark, actor is dustbake")
        self.closed.append({"bead": bead_id, "reason": reason})
        return "ok"

    def reopen(self, bead_id, reason):
        self.reopened.append({"bead": bead_id, "reason": reason})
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
        self.assertEqual(bead["assignee"], "")  # 16:50 #1218: unassigned until Vela accepted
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


    def _passed_postflight(self):
        return {"ok": True, "failures": [],
                "views": [{"view": "view_045.png", "bg_fraction": 0.19, "iou": 0.30}],
                "atlas": {"atlas_px": [512, 512], "island_area_fraction": 0.59,
                          "island_black_fraction": 0.43}}

    def test_checks_pass_then_accept_closes_then_flag_reopens_the_same_bead(self):
        self.write_job("aaaaaaaaaaaa")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        bead_id = self.client.created[0]["id"]
        self.assertEqual(self.client.closed, [])

        # a repair attempt succeeds and the postflight correspondence check passes
        self.write_job("bbbbbbbbbbbb", status="succeeded", exit_code=0, error=None,
                       repair_of="aaaaaaaaaaaa", repair_class="F", repair_attempt=1,
                       repair_trigger="auto", postflight=self._passed_postflight(),
                       created_at="2026-12-15T07:05:00-05:00",
                       finished_at="2026-12-15T07:06:00-05:00")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        texts = [c["text"] for c in self.client.comments]
        self.assertTrue(any("checks pass" in t for t in texts), texts)
        self.assertEqual(self.client.closed, [])  # checks pass, still awaiting the requester
        record = json.loads((self.root / "aaaaaaaaaaaa" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "checks_passed")
        self.assertEqual(record["bead_status"], "open")

        # the requester accepts -> achieved -> the bead closes
        self.store.add_acceptance("bbbbbbbbbbbb", "dova", "read the artifact and accepted")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(len(self.client.closed), 1)
        self.assertEqual(self.client.closed[0]["bead"], bead_id)
        record = json.loads((self.root / "aaaaaaaaaaaa" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "achieved")
        self.assertEqual(record["bead_status"], "closed")

        # a requester flag after acceptance -> reopened on the SAME row, no second bead
        self.store.add_flag("bbbbbbbbbbbb", "the texture is inverted", "dova")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(len(self.client.reopened), 1)
        self.assertEqual(self.client.reopened[0]["bead"], bead_id)
        record = json.loads((self.root / "aaaaaaaaaaaa" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "reopened")
        self.assertEqual(record["bead_status"], "open")

        # another sweep is a no-op (idempotent)
        n_comments, n_closed, n_reopened = len(self.client.comments), len(self.client.closed), len(self.client.reopened)
        self.sweep()
        self.assertEqual(len(self.client.comments), n_comments)
        self.assertEqual(len(self.client.closed), n_closed)
        self.assertEqual(len(self.client.reopened), n_reopened)

    def test_a_flag_on_an_older_attempt_does_not_hold_a_newer_passing_attempt_back(self):
        """th-zl3: flag.json is per job; a newer passing attempt supersedes an old flag."""
        self.write_job("aaaaaaaaaaaa")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.store.add_flag("aaaaaaaaaaaa", "review: reject · reason: No output", "evans")
        self.sweep()
        record = json.loads((self.root / "aaaaaaaaaaaa" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "failed")

        self.write_job("bbbbbbbbbbbb", status="succeeded", exit_code=0, error=None,
                       repair_of="aaaaaaaaaaaa", repair_class="C", repair_attempt=1,
                       repair_trigger="manual", postflight=self._passed_postflight(),
                       created_at="2026-12-15T07:20:00-05:00",
                       finished_at="2026-12-15T07:21:00-05:00")
        self.sweep()
        record = json.loads((self.root / "aaaaaaaaaaaa" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "checks_passed")
        self.assertTrue(any("checks pass" in c["text"] for c in self.client.comments))
        self.assertEqual(self.client.closed, [])

        # a flag on the new attempt itself rejects the updated result
        self.store.add_flag("bbbbbbbbbbbb", "review: reject · reason: Boring", "evans")
        self.sweep()
        record = json.loads((self.root / "aaaaaaaaaaaa" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "failed")

        # and a later acceptance of that attempt closes it
        self.store.add_acceptance("bbbbbbbbbbbb", "evans", "read the updated result and accepted")
        self.sweep()
        record = json.loads((self.root / "aaaaaaaaaaaa" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "achieved")
        self.assertEqual(len(self.client.closed), 1)

    def test_legacy_accept_flag_never_files_a_bead_or_reopens(self):
        """th-9oq: a pre-#1233 accept-flag record is a rating, not a user report."""
        # a succeeded job with only a legacy accept flag files no bead
        self.write_job("aaaaaaaaaaaa", status="succeeded", exit_code=0, error=None,
                       postflight=self._passed_postflight(),
                       created_at="2026-12-15T07:00:00-05:00",
                       finished_at="2026-12-15T07:01:00-05:00")
        self.store.add_flag("aaaaaaaaaaaa",
                            "review: accept \u00b7 reason: Acceptable result \u00b7 corrections: Accept.",
                            "evans")
        self.sweep()
        self.assertEqual(self.client.created, [])
        self.assertEqual(ticketing.lifecycle(self.store, [self.store._read("aaaaaaaaaaaa")])["phase"],
                         "checks_passed")

        # an existing bead: a legacy accept flag on the new attempt leaves it checks_passed,
        # then the acceptance closes it, and another legacy accept flag does not reopen it
        self.write_job("bbbbbbbbbbbb", status="failed", created_at="2026-12-15T06:00:00-05:00",
                       finished_at="2026-12-15T06:01:00-05:00")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.write_job("cccccccccccc", status="succeeded", exit_code=0, error=None,
                       postflight=self._passed_postflight(), repair_of="bbbbbbbbbbbb",
                       repair_class="C", repair_attempt=1, repair_trigger="manual",
                       created_at="2026-12-15T07:10:00-05:00",
                       finished_at="2026-12-15T07:11:00-05:00")
        self.store.add_flag("cccccccccccc", "review: accept \u00b7 reason: Acceptable result",
                            "evans")
        self.sweep()
        record = json.loads((self.root / "bbbbbbbbbbbb" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "checks_passed")
        self.store.add_acceptance("cccccccccccc", "evans", "looked at the four views")
        self.sweep()
        self.assertEqual(len(self.client.closed), 1)
        record = json.loads((self.root / "bbbbbbbbbbbb" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "achieved")
        # a later legacy accept flag on the newest attempt is still not a user report
        self.store.add_flag("cccccccccccc", "review: accept \u00b7 reason: Great", "evans")
        self.sweep()
        self.assertEqual(record["phase"], "achieved")
        record = json.loads((self.root / "bbbbbbbbbbbb" / "ticket.json").read_text())
        self.assertEqual(record["phase"], "achieved")
        self.assertEqual(self.client.reopened, [])
        # a real flag after acceptance still reopens on the same row
        self.store.add_flag("cccccccccccc", "the ochre panels are missing", "evans")
        self.sweep()
        self.assertEqual(len(self.client.reopened), 1)

    def test_review_reject_files_by_reason_and_grouping(self):
        """2026-12-20: review rejects route to one bead per canonical reason, not per job;
        same reason (case/whitespace folded) -> same bead + another job comment; new reason -> new bead."""
        for jid, t in (("aaaa11112222", "07:00"), ("bbbb11112222", "07:10"), ("cccc11112222", "07:20")):
            self.write_job(jid, status="succeeded", exit_code=0, error=None,
                           postflight=self._passed_postflight(),
                           created_at="2026-12-15T%s:00-05:00" % t,
                           finished_at="2026-12-15T%s:30-05:00" % t)
        self.store.add_review("aaaa11112222", "reject", "Boring", "the seat is melted", "evans")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        bead = self.client.created[0]
        self.assertEqual(bead["title"], "review reason: Boring")
        self.assertEqual(bead["external_ref"], "dustbake:review-reason:boring")
        self.assertEqual(bead["labels"], ["kevu"])
        # 2026-12-24 #1301 (Evans): a review reject routes to Vela — @vela on the
        # new reason ticket and on each comment (beads-wake wakes on mentioned)
        self.assertIn("@vela", bead["description"])
        texts = [c["text"] for c in self.client.comments if c["bead"] == bead["id"]]
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].startswith("@vela"), texts[0][:60])
        self.assertIn("aaaa11112222", texts[0])
        self.assertIn("keep the cushion shape" if False else "the seat is melted", texts[0])
        self.assertIn("/review#job-aaaa11112222", texts[0])
        self.assertFalse((self.root / "aaaa11112222" / "ticket.json").exists())  # no per-job bead
        # same reason, different case/whitespace -> same bead + second job comment
        self.store.add_review("bbbb11112222", "reject", "  boring  ", "flat grey", "evans")
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        texts = [c["text"] for c in self.client.comments if c["bead"] == bead["id"]]
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[1].startswith("@vela"), texts[1][:60])
        self.assertIn("bbbb11112222", texts[1])
        self.assertIn("flat grey", texts[1])
        # a new reason -> a new bead
        self.store.add_review("cccc11112222", "reject", "Dial Block", "blocks repeat", "evans")
        self.sweep()
        self.assertEqual(len(self.client.created), 2)
        self.assertEqual(self.client.created[1]["title"], "review reason: Dial Block")
        self.assertEqual(self.client.created[1]["external_ref"], "dustbake:review-reason:dial block")
        self.assertIn("@vela", self.client.created[1]["description"])
        # sweep again is a no-op (no duplicate comments/beads)
        n = len(self.client.comments)
        self.sweep()
        self.assertEqual(len(self.client.created), 2)
        self.assertEqual(len(self.client.comments), n)
        # accept with corrections on a fresh job is rating-only: no flag, no bead
        self.write_job("dddd11112222", status="succeeded", exit_code=0, error=None,
                       postflight=self._passed_postflight(),
                       created_at="2026-12-15T07:30:00-05:00",
                       finished_at="2026-12-15T07:31:00-05:00")
        result = self.store.add_review("dddd11112222", "accept", "close", "Looks great.", "squid")
        self.assertIsNone(result["flag"])
        self.assertIsNone(self.store.read_flag("dddd11112222"))
        self.sweep()
        self.assertEqual(len(self.client.created), 2)

    def test_review_reject_then_succeeded_rerun_still_files_the_reason_bead(self):
        """Evans 2026-12-20: a review reject still files its reason bead even when the auto
        re-run already succeeded and the request reads `updated` (the Dial Block report)."""
        self.write_job("7777aaaa7777", status="succeeded", exit_code=0, error=None,
                       postflight=self._passed_postflight(),
                       created_at="2026-12-15T07:00:00-05:00",
                       finished_at="2026-12-15T07:01:00-05:00")
        self.store.add_review("7777aaaa7777", "reject", "Dial block", "the block repeats", "evans")
        # the automatic re-run: a successor that succeeded, so the request now reads `updated`
        self.write_job("8888bbbb8888", status="succeeded", exit_code=0, error=None,
                       postflight=self._passed_postflight(),
                       repair_of="7777aaaa7777", repair_class="G", repair_attempt=1,
                       repair_trigger="review-reject",
                       created_at="2026-12-15T07:02:00-05:00",
                       finished_at="2026-12-15T07:03:00-05:00")
        view = next(j for j in self.store.list() if j["id"] == "7777aaaa7777")
        self.assertEqual(view["request"]["state"], "updated")
        result = self.sweep()
        self.assertEqual(len(self.client.created), 1, result)
        self.assertEqual(self.client.created[0]["external_ref"], "dustbake:review-reason:dial block")
        self.assertEqual(self.client.created[0]["title"], "review reason: Dial block")
        self.assertTrue(any("the block repeats" in c["text"] for c in self.client.comments))
        self.assertFalse((self.root / "7777aaaa7777" / "ticket.json").exists())
        # no duplicate bead/comment on the next sweep
        n = len(self.client.comments)
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(len(self.client.comments), n)

    def test_review_reject_before_boundary_stays_on_per_job_bead(self):
        """Minimal dedupe rule: rejects before `review_reason_since` keep the old per-job path."""
        self.write_job("9999aaaa9999", status="succeeded", exit_code=0, error=None,
                       postflight=self._passed_postflight(),
                       created_at="2026-12-15T07:00:00-05:00",
                       finished_at="2026-12-15T07:01:00-05:00")
        self.store.add_review("9999aaaa9999", "reject", "Boring", "old reject", "evans")
        # age the review record before the reason boundary
        rp = self.root / "9999aaaa9999" / "review.json"
        doc = json.loads(rp.read_text()); doc["reviews"][-1]["at"] = "2026-12-15T07:00:10-05:00"
        rp.write_text(json.dumps(doc))
        (self.root / "tickets-state.json").write_text(json.dumps(
            {"review_reason_since": "2026-12-15T07:30:00-05:00"}))
        self.sweep()
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(self.client.created[0]["external_ref"], "dustbake:9999aaaa9999")

    def test_backfill_files_every_failed_root_once_and_never_duplicates(self):
        # an old failed job (before the #1218 filing went live) and a new one already filed
        self.write_job("111111111111", finished_at="2026-12-13T19:00:00-05:00",
                       created_at="2026-12-13T18:59:00-05:00",
                       started_at="2026-12-13T18:59:10-05:00")
        self.write_job("222222222222")
        self.sweep()  # the live gate (since 2026-12-15 00:00 in this test) files only 222...
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(self.client.created[0]["external_ref"], "dustbake:222222222222")

        # backfill: no since gate, label backfill
        conf = ticketing._default_conf()
        conf["labels"] = ["kevu", "backfill"]
        conf["backfill"] = True
        from datetime import timezone
        r = ticketing.sweep(self.store, client=self.client, now=self.now,
                            since=datetime(1970, 1, 1, tzinfo=timezone.utc), conf=conf)
        self.assertEqual(r["errors"], [])
        self.assertEqual(len(self.client.created), 2)
        bead = [c for c in self.client.created if c["external_ref"] == "dustbake:111111111111"][0]
        self.assertEqual(bead["labels"], ["kevu", "backfill"])
        self.assertIn("Backfilled", bead["description"])
        self.assertEqual(bead["assignee"], "")  # 16:50 #1218: unassigned until Vela accepted

        # re-running the backfill is a no-op: still two beads, no duplicates
        ticketing.sweep(self.store, client=self.client, now=self.now,
                        since=datetime(1970, 1, 1, tzinfo=timezone.utc), conf=conf)
        self.assertEqual(len(self.client.created), 2)


    def test_a_refused_close_does_not_repeat_the_achieved_comment(self):
        self.write_job("aaaaaaaaaaaa")
        self.sweep()
        self.write_job("bbbbbbbbbbbb", status="succeeded", exit_code=0, error=None,
                       repair_of="aaaaaaaaaaaa", repair_class="F", repair_attempt=1,
                       postflight=self._passed_postflight(),
                       created_at="2026-12-15T07:05:00-05:00",
                       finished_at="2026-12-15T07:06:00-05:00")
        self.store.add_acceptance("bbbbbbbbbbbb", "dova", "accepted")
        self.client.close_fails = 1
        r1 = self.sweep()
        self.assertEqual(len(r1["errors"]), 1)             # the refusal is recorded
        n = len([c for c in self.client.comments if "Request achieved" in c["text"]])
        self.assertEqual(n, 1)
        r2 = self.sweep()                                   # retry: no second comment, close lands
        self.assertEqual(r2["errors"], [])
        n2 = len([c for c in self.client.comments if "Request achieved" in c["text"]])
        self.assertEqual(n2, 1)
        self.assertEqual(len(self.client.closed), 1)


if __name__ == "__main__":
    unittest.main()
