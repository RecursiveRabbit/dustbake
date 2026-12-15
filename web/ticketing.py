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
  * created ASSIGNED to lark, labelled `kevu`, with `--external-ref "dustbake:<job id>"`.
    bd has no mention parser: "tagging Kevu" is the label and the @kevu line in the body.
  * the description carries: job id, the requester's description verbatim, classifier
    class, the failure sentence as the classifier reads it (error field -> postflight
    failures -> out/run.log, even when `error` is null), postflight numbers, the grade
    record if out/grade.json exists, run-log pointer, job link.
  * the bead is the engineering-defect carrier, NOT a second completion state: the
    Dustbake job stays the open request (#1174). The service never closes the bead.
  * dedupe by job id twice: `ticket.json` beside the root job's record, AND a bd lookup
    by exact external-ref before a create — a crash between the two writes cannot make a
    second bead.
  * a failure that predates the feature is NOT ticketed: the first sweep writes
    `tickets-state.json` with `since`; older failed jobs stay the survey's (#1172).
    DUSTBAKE_TICKETS_SINCE overrides.

Config (environment; the defaults work on z620):
  DUSTBAKE_TICKETS=0                 disable ticketing
  DUSTBAKE_BD                        bd binary (default /mnt/storage/beads/bin/bd)
  DUSTBAKE_BEADS_WORKSPACE           bd client workspace (default /home/sexton/beads-dustbake)
  DUSTBAKE_BEADS_TOKEN_FILE          the service's own serve-token line (default /mnt/storage/beads/dustbake.token)
  DUSTBAKE_BEADS_HOSTPORT            host:port the token is bound to (default 100.64.0.1:18902)
  DUSTBAKE_BEADS_ACTOR               caller-asserted actor (default dustbake)
  DUSTBAKE_TICKET_ASSIGNEE           lark
  DUSTBAKE_TICKET_LABELS             kevu
  DUSTBAKE_PUBLIC_URL                the service's own door for links (default http://100.64.0.1:18900)

The token is read from the file on every call and never printed or written into a bead.
"""
from __future__ import annotations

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
DEFAULT_ASSIGNEE = "lark"
DEFAULT_LABELS = "kevu"
DEFAULT_PUBLIC_URL = "http://100.64.0.1:18900"
EXTERNAL_REF_PREFIX = "dustbake:"
SWEEP_INTERVAL_S = 15.0
TICKET_FILE = "ticket.json"
STATE_FILE = "tickets-state.json"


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
    return {
        "bd": os.environ.get("DUSTBAKE_BD", DEFAULT_BD),
        "workspace": os.environ.get("DUSTBAKE_BEADS_WORKSPACE", DEFAULT_WORKSPACE),
        "token_file": str(token_file),
        "hostport": os.environ.get("DUSTBAKE_BEADS_HOSTPORT", DEFAULT_HOSTPORT),
        "actor": os.environ.get("DUSTBAKE_BEADS_ACTOR", DEFAULT_ACTOR),
        "assignee": os.environ.get("DUSTBAKE_TICKET_ASSIGNEE", DEFAULT_ASSIGNEE),
        "labels": [x.strip() for x in os.environ.get("DUSTBAKE_TICKET_LABELS", DEFAULT_LABELS).split(",") if x.strip()],
        "public_url": os.environ.get("DUSTBAKE_PUBLIC_URL", DEFAULT_PUBLIC_URL).rstrip("/"),
    }


def _default_conf() -> dict:
    """Config without a credential — for a caller that injects its own client (tests)."""
    return {"bd": DEFAULT_BD, "workspace": DEFAULT_WORKSPACE, "token_file": DEFAULT_TOKEN_FILE,
            "hostport": DEFAULT_HOSTPORT, "actor": DEFAULT_ACTOR, "assignee": DEFAULT_ASSIGNEE,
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
        args = ["create", title, "--stdin", "--json",
                "--assignee", assignee, "--external-ref", external_ref]
        if labels:
            args += ["--labels", ",".join(labels)]
        out = self._run(args, stdin=description)
        row = json.loads(out)
        if not isinstance(row, dict) or not row.get("id"):
            raise BeadsError("bd create answered without a bead id")
        return row

    def comment(self, bead_id: str, text: str) -> str:
        return self._run(["comment", bead_id, "--stdin"], stdin=text)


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


def build_description(store, root: dict, req: dict, group: list, verdict: dict, conf: dict) -> str:
    job_id = root.get("id") or "?"
    run_dir = Path(store.root) / job_id
    lines = []
    lines.append("Automatically filed by the Dustbake service (#1218): one bead per failed "
                 "generation. The Dustbake job stays the open request (#1174); this bead is "
                 "the engineering-defect carrier.")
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
    lines.append("")
    lines.append("**Links**")
    lines.append("- job: %s" % _job_url(conf, job_id))
    lines.append("- run log: %s" % _job_url(conf, job_id, "/log"))
    lines.append("- open work: %s/open" % conf["public_url"])
    lines.append("")
    lines.append("Reporter's beat: @kevu")
    return "\n".join(lines)[:60000]


def _event_comments(store, root: dict, group: list, public_url: str | None = None) -> dict:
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
    flags = ((store.read_flag(root_id) or {}).get("flags") or []) if hasattr(store, "read_flag") else []
    for f in flags:
        if not isinstance(f, dict):
            continue
        out["flag:%s" % (f.get("at") or "")] = (
            "User report at %s%s: %s"
            % (f.get("at"), (" by " + str(f.get("by"))) if f.get("by") else "",
               _short(f.get("whats_wrong") or "", 400)))
    accepts = ((store.read_acceptance(root_id) or {}).get("acceptances") or []) if hasattr(store, "read_acceptance") else []
    for a in accepts:
        if not isinstance(a, dict) or not a.get("reader"):
            continue
        out["accept:%s" % (a.get("at") or "")] = (
            "Request achieved: accepted by %s at %s (artifact sha256 %s). Evidence: %s"
            % (a.get("reader"), a.get("at"), _short(a.get("artifact_sha256") or "", 64),
               _short(a.get("evidence") or "", 300)))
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
        description = build_description(store, root, req, group, verdict, conf)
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
    write_ticket(store, job_id, record)
    return record


def _append_events(store, client, root: dict, record: dict, group: list, now_dt: datetime) -> list:
    posted = []
    existing = record.setdefault("events", {})
    bead_id = (record.get("bead") or {}).get("id")
    if not bead_id:
        return posted
    for key, text in _event_comments(store, root, group).items():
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

    groups: dict = {}
    for row in store.list():
        root_id = _root_id(store, row)
        if root_id:
            groups.setdefault(root_id, []).append(row)

    actions, errors = [], []
    for root_id, group in groups.items():
        root = next((r for r in group if r.get("id") == root_id), None)
        if root is None:
            continue
        req = root.get("request") or {}
        try:
            record = read_ticket(store, root_id)
            if record is None:
                if req.get("state") != "failed":
                    continue
                when = _parse_stamp(req.get("updated_at"))
                if since_dt and when and when < since_dt:
                    continue
                record = _open_bead(store, conf, client, root, req, group, now_dt)
                actions.append({"job": root_id, "action": "filed",
                                "bead": (record.get("bead") or {}).get("id")})
            posted = _append_events(store, client, root, record, group, now_dt)
            if posted:
                actions.append({"job": root_id, "action": "appended", "events": posted})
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
    try:
        filed = sum(1 for _ in Path(store.root).glob("*/" + TICKET_FILE))
    except OSError:
        pass
    return {"enabled": conf is not None, "carrier": "beads", "since": state.get("since"),
            "filed": filed, "last_sweep_at": state.get("last_sweep_at"),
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
