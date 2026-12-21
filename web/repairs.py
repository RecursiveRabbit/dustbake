#!/usr/bin/env python3
"""repairs.py — re-run a failed or review-rejected generation (#1175, #1233 ruling 2026-12-20).

Evans: "all of those generations are supposed to succeed. If something was bad, I want
it run again and updated. All Dustbake generations succeed."

THE RULES THIS KEEPS:

  * a re-run is a NEW run with a pointer to the run it replaces (`repair_of`); the
    original record is never rewritten and stays as evidence;
  * the request's attempts form one chain (root + successors); every POSTFLIGHT-failed
    or REVIEW-REJECTED run gets a new attempt on the current pipeline and prompt;
  * the new attempt is the same request run again: same source, description, control,
    prompt/prefix/NEG overrides; a pinned seed_requested keeps its pin, an unpinned
    request re-rolls a random seed (no `seed` copied); a review-reject drops a legacy
    Moss enrich experiment mode (clause/parts/neutral_pos) so the attempt runs the
    current default prompt instead of pinning the old prompt;
  * bounded, never a dead end: ATTEMPT_CAP attempts per request (default 5, env
    DUSTBAKE_RERUN_CAP). At the cap no further automatic attempt is made — the ticket
    asks for pipeline/prompt/source work instead of a terminal failed record;
  * non-mechanical repeat guard: if a rerun of a D/E/G failure (source/pipeline input)
    fails with the same class, automatic chaining stops after that attempt; the ticket
    asks for source/pipeline work rather than burning the cap;
  * trigger values: 'manual' (POST /repair), 'auto' (drain hook on a failed run),
    'review-reject' (POST /api/jobs/<id>/review rating=reject).
"""
from __future__ import annotations

import os

import failure_classifier

ATTEMPT_CAP_DEFAULT = 5
NON_MECHANICAL = ("D", "E", "G")


def attempt_cap() -> int:
    try:
        cap = int(os.environ.get("DUSTBAKE_RERUN_CAP", str(ATTEMPT_CAP_DEFAULT)))
    except ValueError:
        cap = ATTEMPT_CAP_DEFAULT
    return max(1, cap)


def _raw_job(store, job_id):
    return failure_classifier._read_json(store.root / job_id / "status.json") or {}


def _request_group(store, run_id):
    """Every run of this request (root + attempts), sorted oldest -> newest."""
    rows = {}
    try:
        paths = list((store.root).glob("*/status.json"))
    except OSError:
        paths = []
    for path in paths:
        doc = failure_classifier._read_json(path) or {}
        jid = doc.get("id") or path.parent.name
        rows[jid] = doc
    if run_id not in rows:
        doc = _raw_job(store, run_id)
        if doc:
            rows[run_id] = doc

    def root_of(jid):
        seen, cur = set(), jid
        while cur in rows and cur not in seen:
            seen.add(cur)
            parent = rows[cur].get("repair_of")
            if not parent or parent not in rows:
                return cur
            cur = parent
        return cur

    def depth(jid):
        n, seen, cur = 0, set(), jid
        while cur in rows and cur not in seen:
            seen.add(cur)
            parent = rows[cur].get("repair_of")
            if not parent or parent not in rows:
                return n
            n += 1
            cur = parent
        return n
    root = root_of(run_id)
    members = [doc for jid, doc in rows.items() if doc and root_of(jid) == root]
    members.sort(key=lambda d: (depth(d.get("id") or ""), str(d.get("created_at") or ""),
                                str(d.get("id") or "")))
    return members


def plan(run_dir):
    """What a re-run would do for one run, without doing it."""
    verdict = failure_classifier.classify(run_dir)
    return {"job": verdict["job"], "class": verdict["class"],
            "attempt": "re-run on the current pipeline and prompt",
            "reason": None}


def attempt(store, run_id, trigger="manual"):
    """Queue a new attempt for one run's request. Never raises for a refusal."""
    run_dir = store.root / run_id
    status = failure_classifier._read_json(run_dir / "status.json") or {}
    if trigger == "review-reject" and status.get("status") == "succeeded":
        verdict = {"job": run_id, "class": "R", "label": "review reject",
                   "sentence": "review rejected the result"}
    else:
        verdict = failure_classifier.classify(run_dir)
    cls = verdict.get("class")
    result = {"job": run_id, "class": cls, "label": verdict.get("label"),
              "sentence": verdict.get("sentence"), "attempted": False,
              "new_job": None, "reason": None, "trigger": trigger,
              "attempt_cap": attempt_cap(), "cap_reached": False, "needs_work": False}

    if not status:
        result["reason"] = "no status.json in the run directory"
        return result

    group = _request_group(store, run_id)
    cap = attempt_cap()
    result["request_root"] = str(group[0].get("id")) if group else run_id
    result["attempts"] = len(group)
    result["attempt_cap"] = cap

    active = [m for m in group if m.get("status") in ("queued", "running")]
    if active:
        result["reason"] = "the request already has an active attempt (%s %s)" % (
            active[-1].get("id"), active[-1].get("status"))
        result["new_job"] = active[-1].get("id")
        return result

    children = [m for m in group if m.get("repair_of") == run_id]
    if children:
        result["reason"] = "already attempted (%s)" % children[0].get("id")
        result["new_job"] = children[0].get("id")
        return result

    if len(group) >= cap:
        result["reason"] = ("attempt cap reached (%d/%d) — needs pipeline/prompt/source work"
                            % (len(group), cap))
        result["cap_reached"] = True
        result["needs_work"] = True
        return result

    if trigger == "auto" and cls in NON_MECHANICAL and status.get("repair_of"):
        result["reason"] = ("class %s repeated after an attempt (%s) — needs pipeline/prompt/source work"
                            % (cls, status.get("repair_of")))
        result["needs_work"] = True
        return result

    filename = status.get("filename")
    source = run_dir / "source" / str(filename or "")
    if not filename or not source.is_file():
        result["reason"] = "the original source is not in the run directory; nothing to resubmit"
        result["needs_work"] = True
        return result
    payload = source.read_bytes()
    # A review reject asks for a new attempt on the CURRENT prompt (#1233 ruling
    # 2026-12-20). The legacy Moss enrich modes were A/B experiment switches, not part
    # of the request: carrying one pins the old prompt even after the settled template
    # became the default (th-e2l: 6b720319d8ab neutral_pos -> auto rerun cd59645e0550
    # re-ran the old prompt verbatim). Drop it for review-reject only; a manual or auto
    # re-run keeps the exact request arm.
    enrich = status.get("moss_enrich_override")
    if trigger == "review-reject" and enrich in ("clause", "parts", "neutral_pos"):
        enrich = None
    try:
        # same request run again: carry control, pinned seed_requested (if any), and the
        # prompt/NEG overrides; an unpinned request re-rolls its random seed (no `seed` copied).
        try:
            requester = store.requester_of(run_id, status)
        except Exception:
            requester = status.get("requested_by")
        job = store.create(
            filename, status.get("description") or "", int(status.get("views") or 4),
            int(status.get("atlas") or 512), payload,
            requested_by=requester,
            control=status.get("control"), seed_requested=status.get("seed_requested"),
            moss_prefix=status.get("moss_prefix"), moss_neg=status.get("moss_neg_override"),
            moss_enrich=enrich,
            extra={"repair_of": run_id, "repair_class": cls,
                   "repair_attempt": len(group),
                   "repair_trigger": trigger},
        )
    except Exception as exc:  # preflight unavailable, or the store refused
        result["reason"] = "the service refused the rerun: %s: %s" % (type(exc).__name__, exc)
        return result

    result["attempted"] = True
    result["new_job"] = job["id"]
    result["action"] = "re-run on the current pipeline and prompt (attempt %d/%d)" % (len(group), cap)
    return result
