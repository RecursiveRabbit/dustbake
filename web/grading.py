#!/usr/bin/env python3
"""grading.py — POST /grade: one finished run -> one record (ticket #1161).

ONE RECORD, FOUR WITNESSES, NO VERDICT.

    asset, intent, at{value,clock}
    facts     {uv_coverage_fraction, island_area_fraction, island_black_fraction,
               outside_black_fraction, texel_density_per_cm, world_area_m2,
               triangles, materials, ...}          <- asset_facts.bundle_facts (dova's leg, CALLED)
    sees      {described, could_not_see[], model, at}   <- JoyCaption on loopback, blind
    alignment {cos_intent, cos_format, cos_wrong, margins}  <- CLIP, CPU, one metric space
    says      {maker_sentence, ...}              <- the maker's words, or empty and saying so
    moss      {image, sha256, prompt, neg, seed, seed_pinned, source, generator, recorded}
              <- the generated MOSS sheet + the verbatim prompt/NEG/seed actually sent

THE FOUR RULES (from the row, and they are enforced here, not described):

  1. NO VERDICT FIELD. `assert_no_verdict` refuses to emit a record carrying any
     top-level key named quality, ok, usable, grade or score.
  2. `could_not_see` IS MANDATORY from the model, and the disagreement is the
     product: the record holds both the blind-spot list and the measured facts
     side by side and explains neither away.
  3. NO THRESHOLD anywhere. The margins are subtraction with both terms quoted
     beside them; nothing says "below X means bad".
  4. THE MAKER'S SENTENCE IS NEVER GENERATED. It is read from the run's own
     record if the maker wrote one; otherwise the field is empty and says so.

Refusals are by name: `GradeRefused` for anything we could not measure, and
`asset_facts.NoAtlas` (from the facts leg) for a GLB that embeds no atlas.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import asset_facts

SEE_URL = os.environ.get("GRADE_SEE_URL", "http://100.64.0.1:8791/see")  # the faculty binds the mesh address, not loopback
CALLER_HANDLE = os.environ.get("GRADE_CALLER_HANDLE", "dustbake")
CLIP_PYTHON = os.environ.get("GRADE_CLIP_PYTHON", "/home/sexton/joycaption/venv/bin/python")
CLIP_SCRIPT = Path(__file__).resolve().with_name("clip_score.py")

# The two control lines the alignment block subtracts. THEY ARE CONSTANTS AND
# THE RECORD PRINTS THEM BESIDE THEIR COSINES, so a reader can see what the
# margin was taken against instead of taking a number on trust.
FORMAT_LINE = "a 3D-rendered object on a plain dark grey background, one view, no text"
WRONG_LINE = "a wooden ship in a bottle on a table"

VERDICT_KEYS = ("quality", "ok", "usable", "grade", "score")

VIEW_ORDER = ("view_045.png", "view_135.png", "view_225.png", "view_315.png", "moss.png")


class GradeRefused(Exception):
    """A refusal that names its cause. The route answers 422 with this text."""


def _now():
    return {"value": datetime.now().astimezone().isoformat(), "clock": "host"}


def _read_json(path, default=None):
    try:
        with Path(path).open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default if default is not None else {}


def assert_no_verdict(record):
    """Rule 1 as a structural check: refuse the record if a verdict key is in it."""
    bad = sorted(set(record) & set(VERDICT_KEYS))
    if bad:
        raise GradeRefused("the record would carry a verdict key (%s); this grader has none" % ", ".join(bad))
    return record


def see(image_path):
    """Blind describe through the shared JoyCaption faculty on loopback.

    The faculty takes base64 (paths outside its declared roots are refused) and
    requires X-House-Handle — the caller identity is this service, and it is
    logged as such.
    """
    raw = Path(image_path).read_bytes()
    body = json.dumps({"image": base64.b64encode(raw).decode("ascii"), "mode": "describe"}).encode("utf-8")
    request = urllib.request.Request(SEE_URL, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-House-Handle": CALLER_HANDLE,
    })
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            value = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            value = json.loads(exc.read().decode("utf-8"))
        except Exception:
            value = {"error": "the faculty answered %s with no body" % exc.code}
        value.setdefault("could_not_see", ["the faculty refused the call: %s" % value.get("error")])
        value["_status"] = exc.code
    except Exception as exc:  # unreachable faculty is a refusal, not a crash
        value = {"error": "the faculty could not be reached: %s: %s" % (type(exc).__name__, exc),
                 "could_not_see": ["model unavailable; no image was described"]}

    block = {
        "described": value.get("described"),
        "could_not_see": value.get("could_not_see"),
        "model": value.get("model"),
        "at": value.get("at") or _now(),
    }
    if not isinstance(block["could_not_see"], list) or not block["could_not_see"]:
        raise GradeRefused("the sees block came back without could_not_see; it is mandatory (rule 2)")
    if not block["described"]:
        block["error"] = value.get("error")
    return block


def alignment(image_path, intent):
    """CLIP, in one metric space: intent, the format control, the wrong control."""
    texts = {"intent": intent, "format": FORMAT_LINE, "wrong": WRONG_LINE}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
        json.dump(texts, handle)
        texts_path = handle.name
    try:
        proc = subprocess.run([CLIP_PYTHON, str(CLIP_SCRIPT), str(image_path), texts_path],
                              capture_output=True, text=True, timeout=900)
        if proc.returncode != 0 or not proc.stdout.strip():
            raise GradeRefused("the CLIP leg failed (%d): %s" % (proc.returncode, (proc.stderr or "")[-400:]))
        value = json.loads(proc.stdout.strip().splitlines()[-1])
    finally:
        try:
            os.unlink(texts_path)
        except OSError:
            pass
    cos = value.get("cosines") or {}
    if not all(k in cos for k in ("intent", "format", "wrong")):
        raise GradeRefused("the CLIP leg returned no cosines: %s" % value)
    return {
        "cos_intent": cos["intent"],
        "cos_format": cos["format"],
        "cos_wrong": cos["wrong"],
        "margins": {
            "intent_minus_wrong": round(cos["intent"] - cos["wrong"], 6),
            "intent_minus_format": round(cos["intent"] - cos["format"], 6),
        },
        "controls": {"format": FORMAT_LINE, "wrong": WRONG_LINE},
        "model": value.get("model"),
        "image_px": value.get("image_px"),
        "tokens": value.get("tokens"),
        "token_limit": value.get("token_limit"),
        "at": _now(),
    }


def _first_image(out_dir):
    for name in VIEW_ORDER:
        candidate = out_dir / name
        if candidate.is_file():
            return candidate
    return None


def artifact_identity(run_dir, facts=None):
    """The GLB that was graded: its name, sha256 and bytes (#1188).

    A record says WHICH artifact it measured, so a second grade on a changed
    file cannot masquerade as the first one."""
    out = Path(run_dir) / "out"
    name = (facts or {}).get("file") or "model_textured.glb"
    path = out / name
    if not path.is_file():
        path = out / "model.glb"
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return {"glb": path.name, "sha256": h.hexdigest(), "bytes": path.stat().st_size}


def _first_value(*values):
    for value in values:
        if value is not None:
            return value
    return None


def moss_identity(run_dir, status, run_json, rendered_view=None):
    """The MOSS sheet + the verbatim MOSS prompt/NEG/seed/pointers that produced it.

    Read from status.json (web-persisted) with run.json as fallback for older records.
    moss.png's sha256 keys the generated sheet; /grade's sees/alignment measure the
    rendered view instead, named in `rendered_view_measured`.
    """
    out = Path(run_dir) / "out"
    path = out / "moss.png"
    present = path.is_file()
    sha = None
    size = None
    if present:
        h = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                h.update(chunk)
        sha = h.hexdigest()
        size = path.stat().st_size
    status = status if isinstance(status, dict) else {}
    run_json = run_json if isinstance(run_json, dict) else {}
    prompt = _first_value(status.get("moss_prompt"), run_json.get("moss_prompt"))
    return {
        "image": "moss.png" if present else None,
        "present": present,
        "sha256": sha,
        "bytes": size,
        "prompt": prompt,
        "neg": _first_value(status.get("moss_neg"), run_json.get("moss_neg")),
        "seed": _first_value(status.get("seed"), run_json.get("seed")),
        "seed_pinned": _first_value(status.get("seed_pinned"), run_json.get("seed_pinned")),
        "source": _first_value(status.get("moss_source"), run_json.get("moss_source")),
        "generator": _first_value(status.get("moss_generator"), run_json.get("moss_generator")),
        "recorded": prompt is not None,
        "rendered_view_measured": rendered_view,
    }


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=1, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def persist(run_dir, record):
    """Write the record to out/grade.json; archive a DIFFERENT artifact's record first.

    Returns the record as persisted (with `supersedes` when it replaced a record
    made on another artifact).  History is preserved under out/grades/, never
    silently overwritten."""
    out = Path(run_dir) / "out"
    path = out / "grade.json"
    new_sha = (record.get("artifact") or {}).get("sha256")
    old = None
    if path.is_file():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            old = None
    supersedes = None
    if isinstance(old, dict):
        old_sha = (old.get("artifact") or {}).get("sha256")
        if old_sha and new_sha and old_sha != new_sha:
            at = old.get("at") if isinstance(old.get("at"), dict) else {}
            stamp = str(at.get("value", "unknown")).replace(":", "").replace("-", "").replace("T", "-")[:18]
            arch = out / "grades" / ("%s-%s.json" % (stamp or "unknown", old_sha[:12]))
            _atomic_json(arch, old)
            supersedes = {"archived": "grades/" + arch.name, "sha256": old_sha, "at": old.get("at")}
    if supersedes:
        record = dict(record)
        record["supersedes"] = supersedes
    _atomic_json(path, record)
    return record


def maker_says(status, run_json):
    """The maker's sentence, quoted or empty — never generated, never a placeholder (#1151).

    Read from the run's own record: `status.json` first, then `run.json`. The source file is
    named, and `maker_sentence_by` / `maker_sentence_at` travel with the quote when the
    writer recorded them, so a sentence is attributed to a hand and a date.
    """
    for name, doc in (("status.json", status), ("run.json", run_json)):
        if isinstance(doc, dict):
            text = doc.get("maker_sentence")
            if isinstance(text, str) and text.strip():
                return {
                    "maker_sentence": text,
                    "source": name,
                    "by": doc.get("maker_sentence_by"),
                    "at": doc.get("maker_sentence_at"),
                    "note": "the maker's sentence, quoted from %s" % name,
                }
    return {"maker_sentence": None, "source": None, "by": None, "at": None,
            "note": "the maker has not written a sentence for this asset; this field is never generated"}


def grade(run_dir):
    """One finished run directory -> one record. Raises GradeRefused / asset_facts.NoAtlas."""
    run_dir = Path(run_dir)
    status = _read_json(run_dir / "status.json")
    if not status:
        raise GradeRefused("no status.json in %s" % run_dir)
    out = run_dir / "out"
    run_json = _read_json(out / "run.json")

    intent = (run_json.get("prompt") or status.get("description") or "").strip()
    if not intent:
        raise GradeRefused("this run has no intent sentence (status.description is empty); "
                           "the alignment leg needs a sentence to align against")

    facts = asset_facts.bundle_facts(run_dir)          # may raise asset_facts.NoAtlas

    image = _first_image(out)
    if image is None:
        raise GradeRefused("no render image in %s (looked for %s)" % (out, ", ".join(VIEW_ORDER)))

    sees = see(image)
    align = alignment(image, intent)

    says = maker_says(status, run_json)

    record = {
        "asset": {
            "job": status.get("id") or run_dir.name,
            "filename": status.get("filename"),
            "glb": facts.get("file"),
            "atlas_px": facts.get("atlas_px"),
        },
        "intent": intent,
        "at": _now(),
        "facts": facts,
        "sees": sees,
        "alignment": align,
        "says": says,
        "moss": moss_identity(run_dir, status, run_json, image.name),
    }
    record["artifact"] = artifact_identity(run_dir, facts)
    return assert_no_verdict(record)
