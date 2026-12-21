#!/usr/bin/env python3
"""repairs.py — attempted repairs for the classes where a repair is mechanical
and safe (ticket #1175).

THE LIFECYCLE RULE THIS KEEPS (nime, #1174 / vault spec dustbake-generation-lifecycle):

  * a repair is a NEW run with a pointer to the run it tried to fix — the
    original record is NEVER rewritten;
  * an attempt is recorded on the new run (`repair_of`, `repair_class`,
    `repair_attempt`), so the record says what was tried;
  * ONE attempt per original run — no retry storms, no shadow ticket per retry;
  * a class without a mechanical repair is refused BY NAME, never guessed at.

Which classes get an attempt:

    A  object out of frame (scale)-> resubmit the same source; cameras are now
                                      fitted to the object's own bbox (issue #1,
                                      commit 9240831), so a scale miss cannot repeat
    B  depth/MOSS aspect mismatch  -> resubmit the same source; the pipeline
                                      that refused it is no longer the one that runs
    C  interrupted by a restart    -> resubmit the same source (the run is intact)
    F  MOSS generation failed      -> resubmit once (connection reset / generator error)

D, E, G are refused with the classifier's reason (see failure_classifier).
"""
from __future__ import annotations

import failure_classifier

# The classes this module will attempt, and what the attempt IS.
REPAIRS = {
    "A": "resubmit the same source (cameras are now fitted to the object's bbox across scales)",
    "B": "resubmit the same source (the sheet aspect that refused it is fixed in the running pipeline)",
    "C": "resubmit the same source (the interrupted run left its source and description intact)",
    "F": "resubmit once (the MOSS call failed on the far side: connection reset or generator error)",
}


class RepairRefused(Exception):
    """A repair that must not be attempted; the message says why."""


def _existing_attempts(store, run_id):
    """How many repair runs already point at this run (no retry storms)."""
    return [j for j in store.list() if j.get("repair_of") == run_id]


def plan(run_dir):
    """What a repair would do for one run, without doing it."""
    verdict = failure_classifier.classify(run_dir)
    cls = verdict["class"]
    if cls not in REPAIRS:
        return {"job": verdict["job"], "class": cls, "attempt": None,
                "reason": verdict.get("no_repair_reason") or "no mechanical repair for this class"}
    return {"job": verdict["job"], "class": cls, "attempt": REPAIRS[cls],
            "reason": None}


def attempt(store, run_id, trigger="manual"):
    """Attempt a repair for one run. Returns a record of what was tried.

    Never raises for a refusal: the answer says `attempted: false` and why.
    `trigger` is recorded on the new run (`repair_trigger`): 'manual' from
    POST /repair, 'auto' from the drain hook on a failed job (#1175).
    """
    run_dir = store.root / run_id
    verdict = failure_classifier.classify(run_dir)
    cls = verdict["class"]
    result = {"job": run_id, "class": cls, "label": verdict["label"],
              "sentence": verdict["sentence"], "attempted": False,
              "new_job": None, "reason": None, "trigger": trigger}

    if cls not in REPAIRS:
        result["reason"] = verdict.get("no_repair_reason") or "no mechanical repair for this class"
        return result

    previous = _existing_attempts(store, run_id)
    if previous:
        result["reason"] = "already attempted (%s)" % previous[0].get("id")
        result["new_job"] = previous[0].get("id")
        return result

    status = failure_classifier._read_json(run_dir / "status.json") or {}
    filename = status.get("filename")
    source = run_dir / "source" / str(filename or "")
    if not filename or not source.is_file():
        result["reason"] = "the original source is not in the run directory; nothing to resubmit"
        return result
    payload = source.read_bytes()
    try:
        # A repair is the same request run again: keep the control label and the
        # pinned MOSS seed, or a pinned A/B control would silently change seed
        # (f6381c51efda -> 7e31b1c04bdb had seed_requested null).
        job = store.create(
            filename, status.get("description") or "", int(status.get("views") or 4),
            int(status.get("atlas") or 512), payload,
            control=status.get("control"), seed_requested=status.get("seed_requested"),
            moss_prefix=status.get("moss_prefix"), moss_neg=status.get("moss_neg_override"),
            extra={"repair_of": run_id, "repair_class": cls, "repair_attempt": 1,
                   "repair_trigger": trigger},
        )
    except Exception as exc:  # preflight unavailable, or the store refused
        result["reason"] = "the service refused the repair run: %s: %s" % (type(exc).__name__, exc)
        return result

    result["attempted"] = True
    result["new_job"] = job["id"]
    result["action"] = REPAIRS[cls]
    return result
