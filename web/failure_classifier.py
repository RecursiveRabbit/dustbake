#!/usr/bin/env python3
"""failure_classifier.py — name the failure from the record (ticket #1175).

Labels only. It does not grade and it does not judge: the output names a CLASS
and quotes the SENTENCE the record holds. No `ok`, no `quality`, no score.

The taxonomy is the survey's (#1172), six classes over the 17 failed runs of
2026-12-13/14:

    A  object out of frame (scale)
    B  depth sheet vs MOSS sheet aspect mismatch
    C  interrupted by a service restart
    D  CLI usage error
    E  sculta compile error
    F  MOSS generation failed
    G  unclassified — the record did not match any rule (and says so)

WHERE THE SENTENCE LIVES, and this is the point of reading three places:
`status.json.error` is NULL on six of the 17 (the D×3, E×1, F×2 runs) — the
failure sentence is only in `out/run.log`. So a classifier that reads the
summary alone sees a failed job with no reason. This one reads the error
field, then `postflight.failures`, then the run log, and reports WHICH of the
three the sentence came from.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

CLASSES = {
    "A": "object out of frame (scale)",
    "B": "depth sheet vs MOSS sheet aspect mismatch",
    "C": "interrupted by a service restart",
    "D": "CLI usage error",
    "E": "sculta compile error",
    "F": "MOSS generation failed",
    "G": "unclassified",
}

# (class, pattern).  A pattern is looked for in the error field, then in the
# postflight failures list, then in the run log — separately, so `source` says
# which place the sentence came from.
RULES = (
    ("A", re.compile(r"view_\d+\.png is empty: object covers [0-9.]+% of the frame")),
    ("A", re.compile(r"view_\d+\.png does not correspond: best-panel IoU [0-9.]+ \(floor [0-9.]+\)")),
    ("A", re.compile(r"panel \d+ does not correspond: same-camera IoU [0-9.]+ \(floor [0-9.]+\)")),
    ("A", re.compile(r"visual acceptance failure: .*atlas is essentially unwritten")),
    ("B", re.compile(r"postflight correspondence failure: depth sheet \([^)]*\) but MOSS sheet \([^)]*\)")),
    ("C", re.compile(r"interrupted by a service restart")),
    ("D", re.compile(r"unexpected argument '--out'")),
    ("E", re.compile(r"sculta: compile failed")),
    ("F", re.compile(r"moss generation failed", re.IGNORECASE)),
)

# Which classes a mechanical retry could previously attempt.  E/D are not:
# they are a user's file and a CLI flag respectively — the classifier says so
# rather than trying.  A (object out of frame / scale) is resubmissible since
# the fitted-camera path (issue #1, 9240831) landed: cameras now fit the
# object's own bbox across scales.  The service no longer reruns automatically.
NO_REPAIR_REASON = {
    "D": "a CLI usage error in the service's own command line — a code fix, not a retry",
    "E": "the uploaded .sculta file does not compile — the user's file, nothing mechanical to retry",
    "G": "no rule matched; an unclassified failure is not repaired by guessing",
}


def _read_json(path):
    try:
        with Path(path).open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None


def _tail_lines(text, limit=4000):
    return text[-limit:]


def _sentence_at(pattern, text):
    """The first line of `text` that the pattern matches, trimmed."""
    if not text:
        return None
    for line in text.splitlines():
        if pattern.search(line):
            return line.strip()[:300]
    m = pattern.search(text)
    if m:
        return text[max(0, m.start() - 40):m.end() + 40].strip()[:300]
    return None


def collect(run_dir):
    """The three places the failure sentence can live, read once."""
    run_dir = Path(run_dir)
    status = _read_json(run_dir / "status.json") or {}
    failures = []
    pf = status.get("postflight")
    if isinstance(pf, dict):
        failures = [str(x) for x in (pf.get("failures") or [])]
    log_path = run_dir / "out" / "run.log"
    log = ""
    if log_path.is_file():
        try:
            log = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log = ""
    return status, failures, log


def classify(run_dir):
    """{class, label, sentence, source, error_field_null, repairable, ...}.

    A run that did not fail gets a NAMED non-failure answer (#1175 follow-up):
    class null, label 'not failed', failure false, status named.  Calling this on a
    succeeded job must never look like an unclassified failure — G is kept for a
    FAILED run no rule matched.
    """
    run_dir = Path(run_dir)
    status, failures, log = collect(run_dir)
    state = status.get("status") if isinstance(status, dict) else None
    if state != "failed":
        return {
            "job": status.get("id") or run_dir.name,
            "failure": False,
            "class": None,
            "label": "not failed",
            "status": state,
            "sentence": None,
            "source": None,
            "error_field_null": not ((status.get("error") or "").strip() if isinstance(status, dict) else True),
            "repairable": False,
            "no_repair_reason": "the run did not fail (status: %s); there is no failure to classify" % state,
            "checked": ["status.json:status"],
        }
    error = (status.get("error") or "").strip() if isinstance(status, dict) else ""
    places = (
        ("error", error),
        ("postflight.failures", "\n".join(failures)),
        ("run.log", _tail_lines(log)),
    )
    hit = None
    for cls, pattern in RULES:
        for source, text in places:
            sentence = _sentence_at(pattern, text)
            if sentence:
                hit = (cls, source, sentence)
                break
        if hit:
            break
        # a single class may have several patterns: try the next rule with the
        # same class before moving on is the natural reading of RULES order.

    if hit:
        cls, source, sentence = hit
    else:
        cls = "G"
        # An unclassified failure still quotes the record in the documented order:
        # error field, then postflight failures, then the last non-empty log line.
        # (Preferring the log line over a present error showed postflight JSON as the
        # "sentence" on a run whose error field already held the reason.)
        lines = [ln.strip() for ln in log.splitlines() if ln.strip()]
        if error:
            source, sentence = "error", error[:300]
        elif failures:
            source, sentence = "postflight.failures", failures[-1][:300]
        elif lines:
            source, sentence = "run.log", lines[-1][:300]
        else:
            source, sentence = None, None

    repairable = cls not in ("D", "E", "G")
    return {
        "job": status.get("id") or run_dir.name,
        "failure": True,
        "class": cls,
        "label": CLASSES[cls],
        "sentence": sentence,
        "source": source,
        "error_field_null": not error,
        "repairable": repairable,
        "no_repair_reason": None if repairable else NO_REPAIR_REASON.get(cls),
        "checked": ["status.json:error", "status.json:postflight.failures", "out/run.log"],
    }


def classify_many(run_dirs):
    return [classify(d) for d in run_dirs]
