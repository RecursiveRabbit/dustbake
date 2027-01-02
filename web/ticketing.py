#!/usr/bin/env python3
"""ticketing.py — a failed Dustbake generation files ONE bead in the house's Beads store (#1218).

Evans, 2026-12-15: "Every failed Dustbake generation files a ticket to Lark, tagging Kevu.
Lark starts work on the issue, Kevu documents the issue, classifies it, explains it to me,
researches potential solutions."

THE CARRIER IS BEADS (#1214, owner studi; Taiga abandoned 2026-12-15). This module writes
beads through the `bd` CLI against the house's `bd serve` on z620 (http://100.64.0.1:18902).

THE SHAPE (carrier-independent, agreed on #1218):

  * ONE bead per failed GENERATION — the ROOT job (a repair run carries `repair_of`; the
    root is found by following those pointers). A repeat failure or a new attempt APPENDS
    a comment to the same bead; a repair attempt is a link inside it, never a second bead.
  * created with assignee from DUSTBAKE_TICKET_ASSIGNEE (the service's systemd drop-in sets
    `vela`, 2026-12-24 #1301: Evans — Dustbake-originated tickets route to Vela, who owns
    Dustbake maintenance (#1300); bomu reviews/designs.  Without the env the default is empty
    = unassigned), labelled `kevu`, external-ref `dustbake:<job id>`.
    "tagging Kevu" is the label and the @kevu line in the body.  Review-reason beads and
    their comments carry an @vela mention: beads-wake only wakes on
    assigned/reassigned/reopened/mentioned, and a reject is a direct message to Vela
    (existing reason ticket -> comment + @vela; new reason -> new ticket + @vela).
  * the description carries: job id, the requester's description verbatim, classifier
    class, the failure sentence as the classifier reads it (error field -> postflight
    failures -> out/run.log, even when `error` is null), postflight numbers, the grade
    record if out/grade.json exists, run-log pointer, job link.
  * the bead is the engineering-defect carrier, NOT a second completion state: the
    Dustbake job stays the open request (#1174).
  * the bead's own lifecycle (#1222): it opens on the failed generation and stays OPEN
    until the service's checks pass on a result (the postflight correspondence check,
    `postflight.ok`) AND the requester accepts it; a requester flag (or a failing
    attempt after an acceptance) REOPENS the same bead — never a second row. See the
    `lifecycle` section below for the phase definitions and the close/reopen calls.
  * dedupe by job id twice: `ticket.json` beside the root job's record, AND a bd lookup
    by exact external-ref before a create — a crash between the two writes cannot make a
    second bead.
  * a failure that predates the feature was NOT ticketed until #1222: the first sweep
    wrote `tickets-state.json` with `since`; #1222 backfills the 19 pre-filing failures
    with `python3 web/ticketing.py backfill` (no since gate, label `backfill` on the
    bead, same sweep, idempotent) and then moves `since` back. DUSTBAKE_TICKETS_SINCE
    overrides.

Config (environment; the defaults work on z620):
  DUSTBAKE_TICKETS=0                 disable ticketing
  DUSTBAKE_BD                        bd binary (default /mnt/storage/beads/bin/bd)
  DUSTBAKE_BEADS_WORKSPACE           bd client workspace (default /home/sexton/beads-dustbake)
  DUSTBAKE_BEADS_TOKEN_FILE          the service's own serve-token line (default /mnt/storage/beads/dustbake.token)
  DUSTBAKE_BEADS_HOSTPORT            host:port the token is bound to (default 100.64.0.1:18902)
  DUSTBAKE_BEADS_ACTOR               caller-asserted actor (default dustbake)
  DUSTBAKE_TICKET_ASSIGNEE           (empty = unassigned; the drop-in sets vela, #1301)
  DUSTBAKE_TICKET_MENTION            @handle carried by review-reason beads/comments
                                     (default: @<assignee> if set, else @vela)
  DUSTBAKE_TICKET_LABELS             kevu
  DUSTBAKE_PUBLIC_URL                the service's own door for links (default http://100.64.0.1:18900)

The token is read from the file on every call and never printed or written into a bead.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import failure_classifier

HOUSE_TZ = ZoneInfo("America/Detroit")
DEFAULT_BD = "/mnt/storage/beads/bin/bd"
DEFAULT_WORKSPACE = "/home/sexton/beads-dustbake"
DEFAULT_TOKEN_FILE = "/mnt/storage/beads/dustbake.token"
DEFAULT_HOSTPORT = "100.64.0.1:18902"
DEFAULT_ACTOR = "dustbake"
DEFAULT_ASSIGNEE = ""   # 2026-12-15 16:50 (#1218, nime): no handle until Vela accepts #1230
DEFAULT_MENTION = "@vela"   # 2026-12-24 #1301 Evans: a review reject → Vela (was @bomu)
DEFAULT_LABELS = "kevu"
DEFAULT_PUBLIC_URL = "http://100.64.0.1:18900"
EXTERNAL_REF_PREFIX = "dustbake:"
SWEEP_INTERVAL_S = 15.0
TICKET_FILE = "ticket.json"
STATE_FILE = "tickets-state.json"
REVIEW_REASON_PREFIX = "dustbake:review-reason:"
REVIEW_REASON_DIR = "review-reasons"


# Pre-#1233 /accept (rating review) also wrote a flag record whose text starts
# "review: accept". It is a rating, not a user report: never a rejection, never reopens
# or files a bead. Forward accepts write no flag (add_review is rating-only on accept);
# any legacy accept-flag already on disk is ignored wherever flags are read.
LEGACY_ACCEPT_FLAG_PREFIX = "review: accept"


def is_legacy_accept_flag(flag) -> bool:
    return (isinstance(flag, dict)
            and str(flag.get("whats_wrong") or "").strip().startswith(LEGACY_ACCEPT_FLAG_PREFIX))


def effective_flags(flags) -> list:
    """Flag entries that are actual user reports (legacy accept-flag records dropped)."""
    return [f for f in (flags or []) if isinstance(f, dict) and not is_legacy_accept_flag(f)]


# ---------------------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------------------

def config():
    """The Beads door, or None when ticketing is off or has no credential."""
    if os.environ.get("DUSTBAKE_TICKETS", "1") == "0":
        return None
    token_file = Path(os.environ.get("DUSTBAKE_BEADS_TOKEN_FILE", DEFAULT_TOKEN_FILE))
    if not token_file.is_file():
        return None
    assignee = os.environ.get("DUSTBAKE_TICKET_ASSIGNEE", DEFAULT_ASSIGNEE)
    return {
        "bd": os.environ.get("DUSTBAKE_BD", DEFAULT_BD),
        "workspace": os.environ.get("DUSTBAKE_BEADS_WORKSPACE", DEFAULT_WORKSPACE),
        "token_file": str(token_file),
        "hostport": os.environ.get("DUSTBAKE_BEADS_HOSTPORT", DEFAULT_HOSTPORT),
        "actor": os.environ.get("DUSTBAKE_BEADS_ACTOR", DEFAULT_ACTOR),
        "assignee": assignee,
        "mention": os.environ.get("DUSTBAKE_TICKET_MENTION") or (("@" + assignee) if assignee else DEFAULT_MENTION),
        "labels": [x.strip() for x in os.environ.get("DUSTBAKE_TICKET_LABELS", DEFAULT_LABELS).split(",") if x.strip()],
        "public_url": os.environ.get("DUSTBAKE_PUBLIC_URL", DEFAULT_PUBLIC_URL).rstrip("/"),
    }


def _default_conf() -> dict:
    """Config without a credential — for a caller that injects its own client (tests)."""
    return {"bd": DEFAULT_BD, "workspace": DEFAULT_WORKSPACE, "token_file": DEFAULT_TOKEN_FILE,
            "hostport": DEFAULT_HOSTPORT, "actor": DEFAULT_ACTOR, "assignee": DEFAULT_ASSIGNEE,
            "mention": DEFAULT_MENTION,
            "labels": [DEFAULT_LABELS], "public_url": DEFAULT_PUBLIC_URL}


# ---------------------------------------------------------------------------------------
# the Beads door: the `bd` CLI against `bd serve`
# ---------------------------------------------------------------------------------------

class BeadsError(Exception):
    """bd could not be reached, refused the call, or answered with something unreadable."""


class BeadsClient:
    """Four calls over the house's `bd` CLI. The credential is the service's OWN line in
    the house's `bd serve` token list: `/mnt/storage/beads/dustbake.token` (0400 sexton,
    added by the store's administrator 2026-12-15 07:04, #1218) — never the shared serve
    token. The actor (`dustbake`) is caller-asserted provenance, in bd serve's own words,
    not authenticated identity; the store's administrator owns that question."""

    def __init__(self, cfg, timeout_s=30.0):
        self.cfg = cfg
        self.timeout_s = timeout_s

    def _env(self) -> dict:
        token = Path(self.cfg["token_file"]).read_text(encoding="utf-8").strip()
        env = dict(os.environ)
        env["BEADS_HTTP_TOKEN"] = "%s=%s" % (self.cfg["hostport"], token)
        env["BEADS_HTTP_ALLOW_INSECURE"] = "1"
        env["BEADS_ACTOR"] = self.cfg["actor"]
        return env

    def _run(self, args: list, stdin: str | None = None) -> str:
        try:
            proc = subprocess.run([self.cfg["bd"]] + args, cwd=self.cfg["workspace"], env=self._env(),
                                  input=stdin, capture_output=True, text=True, timeout=self.timeout_s)
        except Exception as exc:
            raise BeadsError("bd %s: %s: %s" % (args[0] if args else "?", type(exc).__name__, exc)) from None
        if proc.returncode != 0:
            said = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise BeadsError("bd %s failed (rc=%s): %s" % (args[0] if args else "?", proc.returncode,
                                                           said[-1] if said else "no message"))
        return proc.stdout

    def find_by_external_ref(self, ref: str):
        out = self._run(["list", "--all", "--external-ref", ref, "--json"])
        rows = json.loads(out or "[]")
        return rows[0] if rows else None

    def create(self, title: str, description: str, external_ref: str, assignee: str, labels: list) -> dict:
        args = ["create", title, "--stdin", "--json", "--external-ref", external_ref]
        if assignee:
            args += ["--assignee", assignee]
        if labels:
            args += ["--labels", ",".join(labels)]
        out = self._run(args, stdin=description)
        row = json.loads(out)
        if not isinstance(row, dict) or not row.get("id"):
            raise BeadsError("bd create answered without a bead id")
        return row

    def comment(self, bead_id: str, text: str) -> str:
        return self._run(["comment", bead_id, "--stdin"], stdin=text)

    def close(self, bead_id: str, reason: str) -> str:
        # --force: bd refuses a close by an actor that is not the assignee (the bead is
        # assigned to an engineer; the Dustbake service owns the lifecycle state, #1222).
        # The refusal at 12:25 read "assignee is lark, actor is dustbake;
        # reclaim or use --force to override". Force is the override, named here.
        return self._run(["close", bead_id, "--reason", reason, "--force"])

    def reopen(self, bead_id: str, reason: str) -> str:
        return self._run(["reopen", bead_id, "--reason", reason])


# ---------------------------------------------------------------------------------------
# the record (ticket.json beside the root job's record) and the gate state
# ---------------------------------------------------------------------------------------

def ticket_path(store, job_id: str) -> Path:
    return Path(store.root) / job_id / TICKET_FILE


def read_ticket(store, job_id: str):
    try:
        with ticket_path(store, job_id).open(encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def write_ticket(store, job_id: str, record: dict) -> None:
    path = ticket_path(store, job_id)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def review_reason_key(reason) -> str:
    """Canonical reason key: lowercased, trimmed, whitespace-collapsed."""
    return " ".join(str(reason or "").strip().lower().split())


def review_reason_display(reason) -> str:
    """Display spelling: trimmed, whitespace-collapsed, case preserved."""
    return " ".join(str(reason or "").strip().split())


def reason_ticket_path(store, key: str) -> Path:
    name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] + ".json"
    return Path(store.root) / REVIEW_REASON_DIR / name


def read_reason_ticket(store, key: str):
    try:
        with reason_ticket_path(store, key).open(encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def write_reason_ticket(store, key: str, record: dict) -> None:
    path = reason_ticket_path(store, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _review_reject_comment(store, conf: dict, review: dict) -> str:
    job_id = str(review.get("job") or "")
    try:
        job = store._read(job_id) if hasattr(store, "_read") else {}
    except Exception:
        job = {}
    public_url = (conf or {}).get("public_url") or _public_from_store(store)
    filename = job.get("filename") or review.get("filename")
    control = job.get("control")
    seed = job.get("seed")
    seed_req = job.get("seed_requested")
    seed_text = ("seed %s%s" % (seed, " (pinned)" if job.get("seed_pinned") else "")) if seed is not None         else ("seed_requested %s" % seed_req if seed_req is not None else "seed not recorded")
    mention = ((conf or {}).get("mention") or "").strip()
    lines = [
        ("%s — " % mention if mention else "") + "Review reject on job `%s` at %s%s" % (
              job_id, review.get("at") or "",
              (" by " + str(review.get("by"))) if review.get("by") else ""),
        "- job: %s — %s/api/jobs/%s" % (job_id, public_url, job_id),
        "- filename: %s" % (filename or "—"),
        "- control: %s" % (control if control else "—"),
        "- seed: %s" % seed_text,
        "- prompt/description: %s" % ((job.get("description") or review.get("description") or "—")),
        "- reviewer corrections: %s" % ((review.get("corrections") or "").strip() or "—"),
        "- review anchor: %s/review#job-%s" % (public_url, job_id),
    ]
    return "\n".join(lines)


def _sweep_review_reasons(store, client, conf: dict, now_dt, review_since: str,
                          actions: list, errors: list) -> None:
    """Route review rejects after the boundary into one bead per canonical reason."""
    try:
        rows = store.reviews() if hasattr(store, "reviews") else []
    except Exception as exc:
        errors.append({"job": "review-reasons", "error": "%s: %s" % (type(exc).__name__, exc)})
        return
    for review in sorted(rows, key=lambda r: str(r.get("at") or "")):
        if review.get("rating") != "reject":
            continue
        at = str(review.get("at") or "")
        if review_since and at and at <= review_since:
            continue  # earlier rejects stay on their existing per-job beads (history)
        key = review_reason_key(review.get("reason")) or "unspecified"
        display = review_reason_display(review.get("reason")) or "unspecified"
        review_id = "%s|%s" % (review.get("job"), at)
        try:
            record = read_reason_ticket(store, key)
            if record and review_id in (record.get("comments") or {}):
                continue
            external_ref = REVIEW_REASON_PREFIX + key
            if record is None:
                row = client.find_by_external_ref(external_ref)
                if row is None:
                    title = "review reason: " + display
                    mention = ((conf or {}).get("mention") or "").strip()
                    description = (("%s — " % mention if mention else "")
                                   + "Review rejects grouped by reason `%s` (canonical key `%s`, external-ref `%s`). "
                                   "One bead per reason; each reject appends a job comment below and mentions %s."
                                   % (display, key, external_ref, mention or "the assignee"))
                    row = client.create(title, description, external_ref,
                                        (conf or {}).get("assignee", DEFAULT_ASSIGNEE),
                                        (conf or {}).get("labels", [DEFAULT_LABELS]))
                record = {"reason_key": key, "reason": display, "external_ref": external_ref,
                          "bead": {"id": row.get("id"), "title": row.get("title") or ("review reason: " + display)},
                          "filed_at": now_dt.isoformat(timespec="seconds"), "comments": {}}
            bead_id = (record.get("bead") or {}).get("id")
            if not bead_id:
                continue
            client.comment(bead_id, _review_reject_comment(store, conf, review))
            record.setdefault("comments", {})[review_id] = now_dt.isoformat(timespec="seconds")
            write_reason_ticket(store, key, record)
            actions.append({"job": review.get("job"), "action": "review_reason",
                            "reason": key, "bead": bead_id})
        except Exception as exc:
            errors.append({"job": review.get("job"), "error": "%s: %s" % (type(exc).__name__, exc)})


def _read_state(store) -> dict:
    try:
        with (Path(store.root) / STATE_FILE).open(encoding="utf-8") as handle:
            doc = json.load(handle)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(store, doc: dict) -> None:
    path = Path(store.root) / STATE_FILE
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parse_stamp(value):
    if not value or not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=HOUSE_TZ)
    return stamp


def since_of(store, now_dt: datetime) -> datetime:
    """The gate: the moment ticketing went live. A failure older than this is left to the
    survey (#1172) — 19 jobs were already failed when this was built, and filing 19 beads
    at once would be the ticket storm #1218 forbids."""
    override = os.environ.get("DUSTBAKE_TICKETS_SINCE")
    if override:
        stamp = _parse_stamp(override)
        if stamp:
            return stamp
    state = _read_state(store)
    stamp = _parse_stamp(state.get("since"))
    if stamp:
        return stamp
    stamp = now_dt
    state["since"] = stamp.isoformat(timespec="seconds")
    state.setdefault("created_at", state["since"])
    try:
        _write_state(store, state)
    except OSError:
        pass
    return stamp


# ---------------------------------------------------------------------------------------
# what the bead says
# ---------------------------------------------------------------------------------------

def _short(text, limit: int = 300) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _verdict(run_dir: Path) -> dict:
    try:
        return failure_classifier.classify(Path(run_dir))
    except Exception as exc:  # a classifier fault must not lose the bead
        return {"failure": None, "class": None, "label": None, "sentence": None,
                "source": None, "error_field_null": None, "repairable": None,
                "no_repair_reason": "classifier failed: %s: %s" % (type(exc).__name__, exc)}


def _job_url(conf: dict, job_id: str, suffix: str = "") -> str:
    return "%s/api/jobs/%s%s" % (conf["public_url"], job_id, suffix)


def _class_word(verdict: dict) -> str:
    if verdict.get("class"):
        return "class %s — %s" % (verdict.get("class"), verdict.get("label") or "")
    return "no failure class (user report; pipeline did not fail)"


def _postflight_lines(postflight) -> list:
    if not isinstance(postflight, dict):
        return ["**Postflight**: not recorded (the run failed before the correspondence check)."]
    lines = ["**Postflight**: ok=%s" % ("true" if postflight.get("ok") else "false")]
    failures = postflight.get("failures") or []
    if failures:
        lines.append("- failures: " + "; ".join(_short(x, 200) for x in failures))
    views = postflight.get("views") or []
    if views:
        bits = []
        for v in views:
            if not isinstance(v, dict):
                continue
            try:
                bits.append("%s bg %.4f IoU %.3f" % (
                    v.get("view"), float(v.get("bg_fraction") or 0), float(v.get("iou") or 0)))
            except (TypeError, ValueError):
                bits.append(str(v.get("view")))
        lines.append("- views: " + " · ".join(bits))
    atlas = postflight.get("atlas") or {}
    if isinstance(atlas, dict) and atlas:
        bits = ["%s=%s" % (k, atlas[k]) for k in
                ("atlas_px", "island_area_fraction", "island_black_fraction") if k in atlas]
        if bits:
            lines.append("- atlas: " + ", ".join(bits))
    return lines


def _grade_lines(run_dir: Path, public_url: str, job_id: str) -> list:
    gpath = Path(run_dir) / "out" / "grade.json"
    if not gpath.is_file():
        return ["**Grade**: none (no out/grade.json; POST /grade has not been written for this job)"]
    try:
        g = json.loads(gpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["**Grade**: out/grade.json exists but is unreadable"]
    at = g.get("at")
    at = at.get("value") if isinstance(at, dict) else at
    art = g.get("artifact") or {}
    facts = g.get("facts") or {}
    sees = g.get("sees") or {}
    align = g.get("alignment") or {}
    says = g.get("says") or {}
    lines = ["**Grade** (out/grade.json, record read at filing time):"]
    lines.append("- at: %s" % at)
    if art:
        lines.append("- artifact: %s sha256 %s" % (art.get("glb"), art.get("sha256")))
    keys = ("triangles", "materials", "meshes", "atlas_px", "atlas_black_fraction",
            "island_area_fraction", "island_black_fraction", "texel_density_per_cm")
    if facts:
        bits = ["%s=%s" % (k, facts[k]) for k in keys if k in facts]
        if bits:
            lines.append("- facts: " + ", ".join(bits))
    if sees:
        lines.append("- sees: model=%s could_not_see=%s" % (sees.get("model"), sees.get("could_not_see")))
    if align:
        lines.append("- alignment: cos_intent=%s cos_format=%s cos_wrong=%s margins=%s"
                     % (align.get("cos_intent"), align.get("cos_format"), align.get("cos_wrong"),
                        json.dumps(align.get("margins") or {}, sort_keys=True)))
    if says and says.get("maker_sentence"):
        lines.append("- says (maker's sentence): %s" % _short(says.get("maker_sentence"), 300))
    lines.append("- record: %s" % _job_url({"public_url": public_url}, job_id, "/grade"))
    return lines


def _repair_lines(store, root_id: str, group: list, conf: dict) -> list:
    repairs = sorted([g for g in group if g.get("repair_of")],
                     key=lambda x: (x.get("created_at") or "", x.get("id") or ""))
    if not repairs:
        return ["**Repair attempts**: none yet"]
    lines = ["**Repair attempts**:"]
    for r in repairs:
        rid = r.get("id")
        st = r.get("status") or "?"
        lines.append("- `%s` class %s, attempt %s, trigger %s — %s — %s"
                     % (rid, r.get("repair_class"), r.get("repair_attempt"), r.get("repair_trigger"),
                        st, _job_url(conf, rid)))
    return lines


def _failure_lines(root: dict, req: dict, verdict: dict) -> list:
    lines = []
    cls = verdict.get("class")
    lines.append("- **class**: " + _class_word(verdict))
    if verdict.get("repairable") is False and verdict.get("no_repair_reason"):
        lines.append("- **mechanical repair**: no — " + _short(verdict.get("no_repair_reason"), 240))
    elif verdict.get("repairable"):
        lines.append("- **mechanical repair**: yes — %s" % verdict.get("label"))
    sentence = verdict.get("sentence")
    source = verdict.get("source")
    if sentence:
        lines.append("- **failure sentence** (from %s): %s" % (source or "the record", sentence))
    else:
        lines.append("- **failure sentence**: none found (classifier %s)" % (cls or "n/a"))
    if verdict.get("error_field_null"):
        lines.append("- **status.json error field**: null — the sentence above is the one the classifier read (%s)"
                     % (source or "record"))
    reason = req.get("reason")
    if reason:
        lines.append("- **request reason**: " + _short(reason, 300))
    return lines


def build_title(root: dict, verdict: dict) -> str:
    job_id = root.get("id") or "?"
    sentence = verdict.get("sentence")
    lead = _class_word(verdict) if verdict.get("class") else "user report"
    tail = _short(sentence or root.get("error") or "", 120)
    title = "%s — %s%s" % (job_id, lead, (": " + tail) if tail else "")
    return title[:250]


def build_description(store, root: dict, req: dict, group: list, verdict: dict, conf: dict,
                      backfill: bool = False) -> str:
    job_id = root.get("id") or "?"
    run_dir = Path(store.root) / job_id
    lines = []
    lines.append("Automatically filed by the Dustbake service (#1218): one bead per failed "
                 "generation. The Dustbake job stays the open request (#1174); this bead is "
                 "the engineering-defect carrier.")
    if backfill:
        lines.append("")
        lines.append("**Backfilled** 2026-12-15 (#1222): this failure predates the automatic filing "
                     "(#1218, live 07:08:12 EST) and is filed from the pre-filing failure list — "
                     "not a new failure; the bead carries the label `backfill`.")
    lines.append("")
    lines.append("- **job**: `%s`" % job_id)
    lines.append("- **file**: `%s`" % (root.get("filename") or "?"))
    lines.append("- **requested**: %s" % root.get("created_at"))
    lines.append("- **failed**: %s" % (root.get("finished_at") or req.get("updated_at")))
    lines.append("- **request state**: %s (open=%s)" % (req.get("state"), req.get("open")))
    lines.extend(_failure_lines(root, req, verdict))
    lines.append("")
    lines.append("**Intent — the requester's description, verbatim:**")
    desc = str(root.get("description") or "").strip()
    for ln in (desc.splitlines() or [""]):
        lines.append("> " + ln)
    lines.append("")
    lines.extend(_postflight_lines(root.get("postflight")))
    lines.append("")
    lines.extend(_grade_lines(run_dir, conf["public_url"], job_id))
    lines.append("")
    lines.extend(_repair_lines(store, job_id, group, conf))
    flags = []
    if hasattr(store, "read_flag"):
        for g in group:
            gid = g.get("id")
            if not gid:
                continue
            try:
                flags += [(gid, f) for f in effective_flags(
                          (store.read_flag(gid) or {}).get("flags") or [])]
            except Exception:
                pass
    if flags:
        lines.append("")
        lines.append("**User report(s):**")
        for gid, f in flags:
            lines.append("- %s%s%s: %s" % (
                f.get("at"), (" by " + str(f.get("by"))) if f.get("by") else "",
                "" if gid == job_id else " (on attempt %s)" % gid,
                _short(f.get("whats_wrong") or "", 400)))
    lines.append("")
    lines.append("**Links**")
    lines.append("- job: %s" % _job_url(conf, job_id))
    lines.append("- run log: %s" % _job_url(conf, job_id, "/log"))
    lines.append("- open work: %s/open" % conf["public_url"])
    lines.append("")
    lines.append("Reporter's beat: @kevu")
    return "\n".join(lines)[:60000]


def _event_comments(store, root: dict, group: list, public_url: str | None = None,
                    review_since: str | None = None) -> dict:
    """key -> comment text for every appendable fact the bead should carry."""
    out: dict[str, str] = {}
    public_url = public_url or _public_from_store(store)
    root_id = root.get("id")
    for r in sorted([g for g in group if g.get("repair_of")],
                    key=lambda x: (x.get("created_at") or "", x.get("id") or "")):
        rid = r.get("id")
        cls = r.get("repair_class") or "?"
        trig = r.get("repair_trigger") or "?"
        attempt = r.get("repair_attempt")
        st = r.get("status")
        out["repair:%s:attempt" % rid] = (
            "Repair attempt `%s` (class %s, attempt %s, trigger %s) — status %s at %s: %s"
            % (rid, cls, attempt, trig, st, r.get("finished_at") or r.get("created_at") or "",
               _job_url({"public_url": public_url}, rid)))
        if st == "failed":
            v = _verdict(Path(store.root) / rid)
            out["repair:%s:failed" % rid] = (
                "Repair attempt `%s` FAILED: %s" % (rid, _short(v.get("sentence") or "no sentence", 300)))
        elif st == "succeeded":
            out["repair:%s:succeeded" % rid] = (
                "Repair attempt `%s` finished with status succeeded: the artifact exists and the "
                "request is generated_unverified, awaiting a reader's acceptance — %s"
                % (rid, _job_url({"public_url": public_url}, rid)))
    flags = []
    if hasattr(store, "read_flag"):
        for g in group:
            gid = g.get("id")
            if not gid:
                continue
            try:
                flags += [(gid, f) for f in effective_flags(
                          (store.read_flag(gid) or {}).get("flags") or [])]
            except Exception:
                pass
    for gid, f in flags:
        if not isinstance(f, dict):
            continue
        # new review rejects route to the reason bead; do not double-post them on a per-job bead
        if (review_since and str(f.get("at") or "") > review_since
                and str(f.get("whats_wrong") or "").startswith("review: reject")):
            continue
        key = ("flag:%s" % (f.get("at") or "")) if gid == root_id else ("flag:%s:%s" % (gid, f.get("at") or ""))
        out[key] = (
            "User report at %s%s%s: %s"
            % (f.get("at"), (" by " + str(f.get("by"))) if f.get("by") else "",
               "" if gid == root_id else " (on attempt %s)" % gid,
               _short(f.get("whats_wrong") or "", 400)))
    # NOTE: acceptances are NOT a plain event any more — the achieved transition (see
    # `_apply_lifecycle`) posts the acceptance AND the checks together, and closes the bead.
    return out


def _public_from_store(store) -> str:
    return os.environ.get("DUSTBAKE_PUBLIC_URL", DEFAULT_PUBLIC_URL).rstrip("/")


def _root_id(store, job: dict):
    cur, seen = job, set()
    while isinstance(cur, dict) and cur.get("repair_of") and cur.get("id") not in seen:
        seen.add(cur.get("id"))
        try:
            cur = store._read(str(cur.get("repair_of")))
        except Exception:
            return cur.get("id")
    return cur.get("id") if isinstance(cur, dict) else None


# ---------------------------------------------------------------------------------------
# the bead's lifecycle: open until the checks AND the requester accept (#1222 / #1174)
# ---------------------------------------------------------------------------------------
#
# THE CHECKS. The service has exactly one automated verdict on a result: the postflight
# correspondence check the pipeline runs after a successful bake (`postflight.ok`,
# web/postflight.py — the "correspondence checked" of #1160). The grade record is a witness
# with no verdict field (#1161) and the failure classifier only names FAILURES. So "the
# classifier likes the result" is read here as: the newest attempt in the request's group
# (the root job plus its repair attempts) is `succeeded` AND its `postflight.ok` is true —
# and the reason is written out when it is not (`_checks`).
#
# THE BEAD'S STATE derives from that check plus the requester's own acts (flag /
# acceptance from a token-derived reader), across the whole group:
#
#     failed          no attempt passes the checks, or the requester flagged the newest
#                     attempt's result (a flag on an older, superseded attempt no longer
#                     holds a newer passing attempt back; the bead stays open)
#     checks_passed   the checks pass; the request is generated_unverified, awaiting the
#                     requester's acceptance (the bead stays open)
#     achieved        checks pass AND an acceptance is the newest act — the bead CLOSES
#     reopened        a flag or a failing attempt came after an acceptance — the bead is
#                     REOPENED on the same row; no second bead is ever created


def _latest_attempt(group: list):
    attempts = sorted([g for g in group if g.get("id")],
                      key=lambda g: (g.get("created_at") or "", g.get("id") or ""))
    return attempts[-1] if attempts else None


def _checks(attempt: dict | None) -> dict:
    """Does the service's own check pass on this attempt's result? (postflight.ok)"""
    if not attempt:
        return {"passed": False, "why": "no attempt in the group"}
    aid = attempt.get("id")
    status = attempt.get("status")
    if status != "succeeded":
        return {"passed": False, "why": "attempt %s is %s" % (aid, status)}
    pf = attempt.get("postflight")
    if not isinstance(pf, dict):
        return {"passed": False,
                "why": "attempt %s has no postflight record (no correspondence check)" % aid}
    if pf.get("ok") is True:
        return {"passed": True,
                "why": "postflight ok=true on attempt %s (views %d, failures %d)"
                       % (aid, len(pf.get("views") or []), len(pf.get("failures") or []))}
    return {"passed": False,
            "why": "postflight ok=false on attempt %s: %s"
                   % (aid, _short("; ".join(str(x) for x in (pf.get("failures") or []))
                                  or "no failure list", 240))}


def lifecycle(store, group: list) -> dict:
    """The derived phase of a request's bead, from the group's attempts, flags and accepts."""
    ids = [g.get("id") for g in group if g.get("id")]
    attempt = _latest_attempt(group)
    attempt_id = attempt.get("id") if attempt else None
    flags, accepts = [], []
    for gid in ids:
        try:
            flags += [(gid, f) for f in effective_flags(
                      (store.read_flag(gid) or {}).get("flags") or [])]
        except Exception:
            pass
        try:
            accepts += [a for a in ((store.read_acceptance(gid) or {}).get("acceptances") or [])
                        if isinstance(a, dict) and a.get("reader")]
        except Exception:
            pass
    # A flag belongs to the attempt it was filed on (flag.json is per job). Once a newer
    # attempt has superseded the flagged one, the request is awaiting a read of the new
    # result, not failed: only a flag on the newest attempt counts against it (th-zl3).
    attempt_flags = [f for gid, f in flags if gid == attempt_id]
    last_flag = max(attempt_flags, key=lambda x: x.get("at") or "") if attempt_flags else None
    last_accept = max(accepts, key=lambda x: x.get("at") or "") if accepts else None
    checks = _checks(attempt)
    accept_current = bool(last_accept) and (not last_flag
                                            or (last_accept.get("at") or "") > (last_flag.get("at") or ""))
    if checks["passed"] and accept_current:
        phase = "achieved"
    elif checks["passed"] and not last_flag:
        phase = "checks_passed"
    elif last_accept is not None:
        phase = "reopened"
    else:
        phase = "failed"
    return {"phase": phase, "attempt": attempt_id,
            "checks": checks, "acceptance": last_accept, "flag": last_flag}


def _apply_lifecycle(store, client, root: dict, record: dict, group: list,
                     now_dt: datetime) -> list:
    """Move the bead with the derived phase: comment on a change, close on achieved,
    reopen on a flag after an acceptance. Idempotent: a repeat sweep does nothing."""
    out = []
    bead_id = (record.get("bead") or {}).get("id")
    if not bead_id:
        return out
    lc = lifecycle(store, group)
    phase = lc["phase"]
    events = record.setdefault("events", {})
    prev = record.get("phase")
    record["phase"] = phase
    if prev != phase:
        record["phase_since"] = now_dt.isoformat(timespec="seconds")
    record["lifecycle"] = {"phase": phase, "attempt": lc["attempt"],
                           "checks_passed": lc["checks"]["passed"],
                           "checks_why": lc["checks"]["why"],
                           "observed_at": now_dt.isoformat(timespec="seconds")}
    stamp = now_dt.isoformat(timespec="seconds")

    if phase == "checks_passed":
        key = "phase:checks_passed:%s" % (lc["attempt"] or "")
        if key not in events:
            client.comment(bead_id,
                           "The checks pass — %s. The request is generated_unverified and awaits "
                           "the requester's acceptance; the bead stays open until then."
                           % lc["checks"]["why"])
            events[key] = stamp
            write_ticket(store, root["id"], record)
            out.append("checks_passed")
    elif phase == "achieved":
        a = lc["acceptance"] or {}
        key = "phase:achieved:%s" % (a.get("at") or "")
        if key not in events:
            client.comment(bead_id,
                           "Request achieved: accepted by %s at %s (evidence: %s), checks pass (%s). "
                           "Closing the bead; it reopens on the same row if the requester flags the "
                           "result."
                           % (a.get("reader"), a.get("at"), _short(a.get("evidence") or "", 200),
                              lc["checks"]["why"]))
            events[key] = stamp
            # persist the event BEFORE the close call: a refused close must not make the
            # next sweep post the same comment again (it did at 12:25:54, two in a row)
            write_ticket(store, root["id"], record)
            out.append("achieved:comment")
        if record.get("bead_status") != "closed":
            client.close(bead_id, "request achieved: accepted by %s at %s"
                         % (a.get("reader"), a.get("at")))
            record["bead_status"] = "closed"
            record["closed_at"] = stamp
            write_ticket(store, root["id"], record)
            out.append("closed")
    elif record.get("bead_status") == "closed":
        # a closed bead whose request is no longer achieved reopens on the same row
        f = lc.get("flag") or {}
        if phase == "reopened" and f:
            why = "requester flag at %s%s: %s" % (
                f.get("at"), (" by " + str(f.get("by"))) if f.get("by") else "",
                _short(f.get("whats_wrong") or "", 300))
        else:
            why = "the checks no longer pass — " + str(lc["checks"]["why"])
        key = "phase:reopened:%s:%s" % (phase, f.get("at") or lc["attempt"] or "")
        if key not in events:
            client.comment(bead_id, "Reopened: %s." % why)
            events[key] = stamp
            write_ticket(store, root["id"], record)
            out.append("reopened:comment")
        client.reopen(bead_id, "reopened: " + _short(why, 200))
        record["bead_status"] = "open"
        record["reopened_at"] = stamp
        write_ticket(store, root["id"], record)
        out.append("reopened")
    return out


# ---------------------------------------------------------------------------------------
# the sweep
# ---------------------------------------------------------------------------------------

def _open_bead(store, conf: dict, client, root: dict, req: dict, group: list, now_dt: datetime) -> dict:
    job_id = root["id"]
    run_dir = Path(store.root) / job_id
    verdict = _verdict(run_dir)
    external_ref = EXTERNAL_REF_PREFIX + job_id
    row = client.find_by_external_ref(external_ref)
    if row is None:
        title = build_title(root, verdict)
        description = build_description(store, root, req, group, verdict, conf,
                                        backfill=bool(conf.get("backfill")))
        row = client.create(title, description, external_ref, conf["assignee"], conf["labels"])
    record = {
        "job": job_id,
        "external_ref": external_ref,
        "bead": {"id": row.get("id"), "title": row.get("title") or build_title(root, verdict)},
        "filed_at": now_dt.isoformat(timespec="seconds"),
        "events": {},
    }
    # the description already carries every fact known now: mark them so they are not
    # posted as comments on the same pass
    record["events"] = {k: "in-body" for k in _event_comments(store, root, group)}
    # the lifecycle's starting phase: the body says it too (a repair that already succeeded
    # is in the repair lines), so a bead filed on a group with a passing attempt does not
    # also get the checks_passed comment on the same pass
    lc = lifecycle(store, group)
    record["phase"] = lc["phase"]
    record["bead_status"] = "open"
    record["lifecycle"] = {"phase": lc["phase"], "attempt": lc["attempt"],
                           "checks_passed": lc["checks"]["passed"],
                           "checks_why": lc["checks"]["why"],
                           "observed_at": now_dt.isoformat(timespec="seconds")}
    if lc["phase"] == "checks_passed":
        record["events"]["phase:checks_passed:%s" % (lc["attempt"] or "")] = "in-body"
    write_ticket(store, job_id, record)
    return record


def _append_events(store, client, root: dict, record: dict, group: list, now_dt: datetime,
                   review_since: str | None = None) -> list:
    posted = []
    existing = record.setdefault("events", {})
    bead_id = (record.get("bead") or {}).get("id")
    if not bead_id:
        return posted
    for key, text in _event_comments(store, root, group, review_since=review_since).items():
        if key in existing:
            continue
        client.comment(bead_id, text)
        existing[key] = now_dt.isoformat(timespec="seconds")
        write_ticket(store, root["id"], record)
        posted.append(key)
    return posted


def sweep(store, client=None, now: datetime | None = None, since: datetime | None = None,
          conf: dict | None = None) -> dict:
    """One pass: file a bead for each newly failed request; append new events to fired ones."""
    conf = conf or config()
    if client is None:
        if conf is None:
            return {"enabled": False, "actions": [], "errors": []}
        client = BeadsClient(conf)
    elif conf is None:
        conf = _default_conf()
    now_dt = now or datetime.now(HOUSE_TZ)
    since_dt = since if since is not None else since_of(store, now_dt)
    state0 = _read_state(store)
    review_since = state0.get("review_reason_since")
    if review_since is None:
        review_since = now_dt.isoformat(timespec="seconds")
        state0["review_reason_since"] = review_since
        try:
            _write_state(store, state0)
        except OSError:
            pass

    groups: dict = {}
    for row in store.list():
        root_id = _root_id(store, row)
        if root_id:
            groups.setdefault(root_id, []).append(row)

    actions, errors = [], []
    _sweep_review_reasons(store, client, conf, now_dt, review_since, actions, errors)
    # jobs whose current rejection is a routed review reject: no per-job bead for that reject
    review_rejected_roots = set()
    try:
        latest_reviews = {}
        for review in sorted(store.reviews(), key=lambda r: str(r.get("at") or "")):
            latest_reviews[review.get("job")] = review
        for root_id, group in groups.items():
            for member in group:
                lr = latest_reviews.get(member.get("id"))
                if lr and lr.get("rating") == "reject" and str(lr.get("at") or "") > review_since:
                    review_rejected_roots.add(root_id)
                    break
    except Exception:
        pass
    for root_id, group in groups.items():
        root = next((r for r in group if r.get("id") == root_id), None)
        if root is None:
            continue
        req = root.get("request") or {}
        try:
            record = read_ticket(store, root_id)
            if record is None:
                if root_id in review_rejected_roots:
                    continue  # the reject is carried by the review-reason bead, not a per-job bead
                # A user reject (flag) is a report even when the automatic re-run already
                # succeeded and the request reads `updated` (or is re-running): file it.
                flagged = any(effective_flags((store.read_flag(g.get("id")) or {}).get("flags") or [])
                              for g in group if g.get("id")) if hasattr(store, "read_flag") else False
                if req.get("state") not in ("failed", "repair_queue", "needs_work"):
                    if not flagged or lifecycle(store, group)["phase"] not in ("failed", "reopened"):
                        continue
                when = _parse_stamp(req.get("updated_at"))
                if since_dt and when and when < since_dt:
                    continue
                record = _open_bead(store, conf, client, root, req, group, now_dt)
                actions.append({"job": root_id, "action": "filed",
                                "bead": (record.get("bead") or {}).get("id")})
            posted = _append_events(store, client, root, record, group, now_dt,
                                    review_since=review_since)
            if posted:
                actions.append({"job": root_id, "action": "appended", "events": posted})
            moved = _apply_lifecycle(store, client, root, record, group, now_dt)
            if moved:
                actions.append({"job": root_id, "action": "lifecycle", "moves": moved})
            write_ticket(store, root_id, record)
        except Exception as exc:  # a board fault must not take the sweep down
            errors.append({"job": root_id, "error": "%s: %s" % (type(exc).__name__, exc)})

    state = _read_state(store)
    state["last_sweep_at"] = now_dt.isoformat(timespec="seconds")
    state["last_error"] = errors[-1]["error"] if errors else None
    state["last_actions"] = len(actions)
    try:
        _write_state(store, state)
    except OSError:
        pass
    return {"enabled": True, "actions": actions, "errors": errors}


def health(store) -> dict:
    conf = config()
    state = _read_state(store)
    filed = 0
    closed = 0
    phases: dict = {}
    try:
        for path in Path(store.root).glob("*/" + TICKET_FILE):
            filed += 1
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            ph = doc.get("phase") or "unknown"
            phases[ph] = phases.get(ph, 0) + 1
            if doc.get("bead_status") == "closed":
                closed += 1
    except OSError:
        pass
    return {"enabled": conf is not None, "carrier": "beads", "since": state.get("since"),
            "filed": filed, "closed": closed, "phases": phases,
            "last_sweep_at": state.get("last_sweep_at"),
            "last_error": state.get("last_error"),
            "assignee": (conf or {}).get("assignee"), "labels": (conf or {}).get("labels")}


def sweeper_loop(store, interval: float = SWEEP_INTERVAL_S) -> None:
    """The ticketing thread: one sweep per interval, forever; it never raises out."""
    while True:
        try:
            sweep(store)
        except Exception as exc:
            try:
                state = _read_state(store)
                state["last_error"] = "%s: %s" % (type(exc).__name__, exc)
                _write_state(store, state)
            except Exception:
                pass
        time.sleep(interval)


# ---------------------------------------------------------------------------------------
# one-off sweeps for the service's operator (#1222 backfill)
# ---------------------------------------------------------------------------------------

def main(argv=None) -> int:
    """`python3 web/ticketing.py {status|sweep|backfill}` over the runs dir.

    A READ-ONLY store is built (no worker, no queue, no _resume): a sweep from this CLI
    must never pick up or requeue a job the live service is running.

    backfill runs the SAME sweep with no since gate (#1222): a bead per failed ROOT job
    that has no ticket.json and no bead by external_ref, labelled `backfill`, with the
    backfill note in the body. It is idempotent (re-running is a no-op) and, when it
    finishes without errors, moves the `since` gate back so the live sweep no longer
    excludes anything.
    """
    import argparse
    from datetime import timezone

    parser = argparse.ArgumentParser(prog="ticketing.py",
                                     description="Dustbake failed-generation beads (#1218/#1222)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("status", "sweep", "backfill"):
        sp = sub.add_parser(name)
        sp.add_argument("--runs", default=os.environ.get("DUSTBAKE_RUNS",
                                                        "/home/sexton/dustbake-api/var/runs"))
    sub.choices["sweep"].add_argument("--since", default=None)
    sub.choices["backfill"].add_argument("--label", action="append", default=["backfill"])
    args = parser.parse_args(argv)

    from dustbake_dashboard import JobStore  # imported here: that module imports us at load
    store = JobStore.read_only(Path(args.runs))
    if args.cmd == "status":
        print(json.dumps(health(store), indent=2, sort_keys=True))
        return 0

    conf = config()
    if conf is None:
        print("ticketing: disabled or no credential (DUSTBAKE_TICKETS=0, or the token file is missing)")
        return 2
    client = BeadsClient(conf)
    if args.cmd == "backfill":
        conf = dict(conf)
        conf["labels"] = sorted(set(conf["labels"]) | {x for x in args.label if x})
        conf["backfill"] = True
        result = sweep(store, client=client, since=datetime(1970, 1, 1, tzinfo=timezone.utc), conf=conf)
        if not result.get("errors"):
            state = _read_state(store)
            state["since"] = "2026-12-13T00:00:00-05:00"
            state["backfilled_at"] = datetime.now(HOUSE_TZ).isoformat(timespec="seconds")
            try:
                _write_state(store, state)
            except OSError:
                pass
    else:
        since = _parse_stamp(args.since) if args.since else None
        result = sweep(store, client=client, since=since)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if not result.get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())
