#!/usr/bin/env python3
"""Dustbake's executive dashboard and small JSON API.

Stdlib only. Runs one pipeline job at a time, persists every status transition,
and never interpolates user input into a shell command.
"""
from __future__ import annotations

import argparse
import base64
import gzip
import io
import zipfile
import binascii
import hashlib
import json
import math
import mimetypes
import os
import queue
import re
import signal
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import asset_facts
import failure_classifier
import grading
import render
import ticketing

REPO = Path(os.environ.get("DUSTBAKE_REPO", Path(__file__).resolve().parents[1])).resolve()
DUSTBAKE_BIN = os.environ.get("DUSTBAKE_BIN", str(REPO / "target" / "release" / "dustbake"))
COMFY_HOST = os.environ.get("COMFY_HOST", "")
# The generator is MOSS through ComfyUI; these nodes must exist BEFORE a job is accepted.
MOSS_REQUIRED_NODES = ("TextEncodeMOSSImageEdit",)
MOSS_PREFLIGHT_TTL = 60.0
# Snapshot TTL for the read paths every open page polls (/api/health, /api/reviews).
# Freshness is decided by the per-job signature (status.json, ticket.json, out/grade.json)
# and immediate invalidation on store writes; this TTL only bounds records changed by an
# unknown path. It must outlive the 4 s page poll or every poll pays a cold rebuild.
SNAPSHOT_TTL_S = float(os.environ.get("DUSTBAKE_SNAPSHOT_TTL", "10.0"))
# SSE keepalive (comment line) and the single shared revision watcher interval.
SSE_KEEPALIVE_S = float(os.environ.get("DUSTBAKE_SSE_KEEPALIVE", "15.0"))
REVISION_WATCH_S = float(os.environ.get("DUSTBAKE_REVISION_WATCH_S", "1.0"))
BLEND_PY = os.environ.get("DUSTBAKE_BPY", "/home/sexton/blender/venv/bin/python")
SCULTA_BIN = os.environ.get("DUSTBAKE_SCULTA", "/home/sexton/dustbake-api/bin/sculta")
MAX_JSON = 70 * 1024 * 1024
MAX_MODEL = 32 * 1024 * 1024
ALLOWED_SUFFIXES = {".glb", ".sculta", ".blend"}
SAFE_INPUT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
# What /static/ will serve, by extension. Deliberately a closed list: the viewer needs JS, CSS,
# images and the vendored three.js, and nothing else. A `.glb` is served by the JOB files route,
# not from here, so that a model is always tied to a job that recorded where it came from.
STATIC_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".map": "application/json; charset=utf-8",
}
SAFE_JOB_ID = re.compile(r"^[0-9a-f]{12}$")

class JobActiveError(Exception):
    """A queued/running job cannot be deleted; withdraw it after it finishes."""

# Forced hero shots (th-s3q): each `--view AZ/EL` passed to `dustbake run` pins that
# camera to the planner's hero rung (locked into the order, never dropped; see
# viewcov::optimize). Shorthands cover the four cardinal shots.
FORCED_VIEW_SHORTHAND = {
    "top": (0.0, 90.0), "bottom": (0.0, -90.0),
    "front": (0.0, 0.0), "back": (180.0, 0.0),
}
# The depth sheet is 4 columns of 512 px tiles; 16 shots fill the 2048x2048 master.
MAX_FORCED_VIEWS = 16


def _view_number(value: float) -> str:
    value = float(value)
    return str(int(value)) if value.is_integer() else ("%g" % value)


def normalize_view_spec(spec) -> str:
    """Validate one forced shot ('AZ/EL' degrees or top/bottom/front/back) -> canonical 'AZ/EL'."""
    if not isinstance(spec, str):
        raise ValueError("views_forced entries must be 'AZ/EL' strings or top/bottom/front/back")
    text = spec.strip().lower()
    if text in FORCED_VIEW_SHORTHAND:
        az, el = FORCED_VIEW_SHORTHAND[text]
    else:
        parts = text.split("/")
        if len(parts) != 2:
            raise ValueError("views_forced expects 'AZ/EL' (e.g. '0/90') or top/bottom/front/back, got %r" % spec)
        try:
            az = float(parts[0].strip())
            el = float(parts[1].strip())
        except ValueError:
            raise ValueError("views_forced expects numeric AZ/EL (e.g. '0/90'), got %r" % spec) from None
        if not (math.isfinite(az) and math.isfinite(el)):
            raise ValueError("views_forced AZ/EL must be finite numbers, got %r" % spec)
        if not (-90.0 <= el <= 90.0):
            raise ValueError("views_forced elevation must be between -90 and 90, got %r" % spec)
        az = az % 360.0
    return "%s/%s" % (_view_number(az), _view_number(el))


def normalize_views_forced(value) -> list[str] | None:
    """Validate a POSTed views_forced list; dedupes, returns None when empty/absent."""
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("views_forced must be a list of 'AZ/EL' strings (or top/bottom/front/back)")
    if len(value) > MAX_FORCED_VIEWS:
        raise ValueError("views_forced allows at most %d shots" % MAX_FORCED_VIEWS)
    out: list[str] = []
    for item in value:
        spec = normalize_view_spec(item)
        if spec not in out:
            out.append(spec)
    return out or None


# READER TOKENS (#1176). The operator's 0600 file maps reader name -> token; the only way to BE a
# reader is to hold a token (`Authorization: Bearer <token>`). A name in a request body is a
# string, not an identity, and is never read as one.
READERS_FILE = Path(os.environ.get("DUSTBAKE_READERS", "/home/sexton/dustbake-api/readers.json"))


def load_readers(path: Path | None = None) -> dict[str, str]:
    """token -> reader name; empty when the file is absent or unreadable (then nobody is an
    authenticated reader, and acceptance is refused by name rather than trusted)."""
    path = Path(path) if path else READERS_FILE
    try:
        with path.open(encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    readers = doc.get("readers") if isinstance(doc, dict) else None
    out: dict[str, str] = {}
    if isinstance(readers, dict):
        for name, entry in readers.items():
            token = entry.get("token") if isinstance(entry, dict) else entry
            if isinstance(token, str) and token:
                out[token] = str(name)
    return out


class ClaimTaken(Exception):
    """The job already has a requester; a claim on it is refused."""

    def __init__(self, owner: str):
        super().__init__(owner)
        self.owner = owner
OUTPUT_NAMES = {
    "atlas.png", "depth.png", "moss.png", "model_textured.glb", "spin.gif",
    "run.log", "status.json", "cams.json", "groups.json", "model_uv.glb", "model.glb",
    "hero_paint.png", "three_quarter_paint.png", "fill_paint.png", "bench.json",
    "run.json", "layers.ora",
    # Diagnostics the pipeline already writes beside every bake, and the evidence surface #1142
    # consumes. Listed rather than globbed so a new output is a deliberate act.
    "atlas_counts.png", "atlas_coverage.png", "atlas_fallback.png", "atlas_observability.png",
    "atlas_smear.png", "atlas_smear.json",
    "contact_sheet.png", "metrics.json", "validator.json",
    # the persisted grade record (#1188) — an explicit POST /grade writes it
    "grade.json",
}
# Per-camera renders are named for their bearing, so they cannot be a literal list. Three digits
# and a fixed prefix/suffix: an output name cannot escape the job's own out/ directory through this.
OUTPUT_PATTERNS = (re.compile(r"^view_\d{3}\.png$"), re.compile(r"^thumb_\d{3}\.jpg$"),
                   # downsampled export copies of the 2048 master atlas (th-bn4)
                   re.compile(r"^atlas_\d+\.png$"))


def is_output_name(name: str) -> bool:
    return name in OUTPUT_NAMES or any(pattern.fullmatch(name) for pattern in OUTPUT_PATTERNS)
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PzWvWQAAAABJRU5ErkJggg=="
)


def png_dimensions(path: Path) -> tuple[int, int]:
    with path.open("rb") as handle:
        data = handle.read(24)
    if len(data) != 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError(f"not a readable PNG: {path}")
    return struct.unpack(">II", data[16:24])


def now() -> str:
    return datetime.now(ZoneInfo("America/Detroit")).isoformat(timespec="seconds")


def now_us() -> str:
    """Microsecond timestamps for user acts (flag, acceptance): two acts inside one second must
    still order — 'which came last' decides whether a request is achieved or reopened."""
    return datetime.now(ZoneInfo("America/Detroit")).isoformat(timespec="microseconds")


_preflight = {"at": 0.0, "ok": False, "detail": "not checked yet"}
_preflight_lock = threading.Lock()

# THE DEMAND SIGNAL (#1187). Policy on TheMachine (Evans): Gaming > Dustbake > Valley — with no
# Dustbake queue the Valley voice may hold the 4090, and ComfyUI is started on demand instead
# of wanted permanently. A request that is refused because the generator is not available is
# therefore a fact someone else needs: it is recorded here and carried in /api/health as
# generator.demanded (fresh for DEMAND_FRESH_S), so the host that holds the card can bring the
# generator back. One field, one writer (create, on the refusal); no new endpoint.
DEMAND_FRESH_S = 900.0
_demand = {"at": 0.0, "detail": None}


def record_generator_demand(detail: str) -> None:
    """A requester wanted a bake and the generator was not there."""
    _demand["at"] = time.time()
    _demand["detail"] = detail


def demand_state() -> dict:
    """The demand fields carried in /api/health (fresh -> demanded true, ages out)."""
    if not _demand["at"]:
        return {"demanded": False, "demand_at": None, "demand_detail": None, "demand_age_s": None}
    age = round(time.time() - _demand["at"], 1)
    at = datetime.fromtimestamp(_demand["at"], ZoneInfo("America/Detroit")).isoformat(timespec="seconds")
    return {"demanded": age < DEMAND_FRESH_S, "demand_at": at,
            "demand_detail": _demand["detail"], "demand_age_s": age}


def moss_preflight(force: bool = False) -> tuple[bool, str]:
    """The generator's required nodes must be present before a job is accepted.

    A missing node is a refusal to start, never a queued job that fails minutes later.

    The answer is cached for MOSS_PREFLIGHT_TTL (60 s) so a status read is cheap — but
    ACCEPTANCE ALWAYS ASKS FRESH (#1213): the generator can be drained between two reads
    and a cached ok would accept a job into a dead generator (measured 19:04:44 on
    #1187: probe 5c9461217e66 accepted 202 into a freshly drained generator and failed
    with `views failed`). `_preflight["at"]` is the time of the last REAL check.
    """
    if not COMFY_HOST:
        return False, "COMFY_HOST is not set: no generator is configured"
    now_s = time.time()
    if not force and now_s - _preflight["at"] < MOSS_PREFLIGHT_TTL:
        return _preflight["ok"], _preflight["detail"]
    # One probe at a time. Every open page polls /api/health; when the TTL expires, waiters
    # re-check the cache after the winner writes it instead of each hitting /object_info.
    with _preflight_lock:
        now_s = time.time()
        if not force and now_s - _preflight["at"] < MOSS_PREFLIGHT_TTL:
            return _preflight["ok"], _preflight["detail"]
        import urllib.request
        url = COMFY_HOST.rstrip("/") + "/object_info"
        try:
            with urllib.request.urlopen(url, timeout=8) as response:
                info = json.load(response)
        except Exception as exc:
            ok, detail = False, "generator unreachable at %s: %s: %s" % (COMFY_HOST, type(exc).__name__, exc)
        else:
            missing = [name for name in MOSS_REQUIRED_NODES if name not in info]
            ok = not missing
            detail = ("generator nodes present: " + ", ".join(MOSS_REQUIRED_NODES)) if ok else \
                     ("generator is missing required nodes: " + ", ".join(missing))
        _preflight.update(at=now_s, ok=ok, detail=detail)
        return ok, detail


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _group_reasons(rows: list[dict]) -> list[dict]:
    """Distinct review reasons: case/whitespace-folded, first spelling kept, ordered by use
    count then most recent. One pass over an already-read review list."""
    groups = {}
    for row in reversed(rows):   # oldest first -> first spelling kept
        display = " ".join(str(row.get("reason") or "").split())
        if not display:
            continue
        key = display.lower()
        g = groups.setdefault(key, {"reason": display, "key": key, "count": 0, "last_at": ""})
        g["count"] += 1
        at = str(row.get("at") or "")
        if at > g["last_at"]:
            g["last_at"] = at
    out = sorted(groups.values(), key=lambda g: g["key"])
    out.sort(key=lambda g: g["last_at"], reverse=True)
    out.sort(key=lambda g: g["count"], reverse=True)
    return out


class JobStore:
    @classmethod
    def read_only(cls, root: Path) -> "JobStore":
        """A store over the runs dir with NO worker and NO queue: for a one-off sweep
        (ticketing backfill, #1222). Only the reading methods are safe to use — a CLI
        sweep must never pick up or requeue a job the live service is running."""
        store = cls.__new__(cls)
        store.root = Path(root)
        store.mock = False
        store._init_cache()
        return store

    def __init__(self, root: Path, mock: bool = False):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.mock = mock
        self._init_cache()
        self._queue: queue.Queue[str] = queue.Queue()
        self._worker = threading.Thread(target=self._drain, name="dustbake-worker", daemon=True)
        self._worker.start()
        self._resume()

    def _init_cache(self) -> None:
        self._cache_lock = threading.RLock()
        self._rev_cond = threading.Condition(self._cache_lock)
        self._cache: dict | None = None
        # Monotonic revision of the view: +1 on every store write and on every
        # status-signature change seen from disk. Pages, fragments and the SSE
        # stream are keyed by it.
        self._revision = 0
        self._revision_watcher: threading.Thread | None = None

    def invalidate(self) -> None:
        """Drop the read snapshot; the next reader rebuilds it. Any write is a revision."""
        with self._cache_lock:
            self._cache = None
            self._revision += 1
            self._rev_cond.notify_all()

    def _status_signature(self):
        """Cheap change detector: per job, the mtimes+sizes of its status record and the two
        records written by other paths (ticketing's ticket.json, grading's out/grade.json).
        A new/edited record invalidates the snapshot without waiting for the TTL."""
        entries = []
        try:
            with os.scandir(self.root) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    sig = [entry.name]
                    for rel in ("status.json", "ticket.json", "out/grade.json"):
                        try:
                            st = os.stat(os.path.join(entry.path, rel))
                        except OSError:
                            continue
                        sig.extend((rel, st.st_mtime_ns, st.st_size))
                    if len(sig) > 1 and sig[1] == "status.json":
                        entries.append(tuple(sig))
        except OSError:
            return ()
        entries.sort()
        return tuple(entries)

    def _snapshot(self) -> dict:
        """One decorated read of the runs dir, shared by concurrent polls (single flight).

        /api/health and /api/reviews run from every open tab every 4 s. Re-reading and
        re-decorating every job per request put the whole history on the GIL per poll; at
        186 jobs × several tabs that exceeded one core and requests queued for tens of
        seconds. Build once per TTL/change and let waiters share the result.
        """
        with self._cache_lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        """The snapshot build/check; caller must hold _cache_lock (re-entrant).

        Callers doing several snapshot-backed reads in one request (review_page) take the
        lock once and call this directly: calling _snapshot() per row re-ran the 200-job
        _status_signature() scan per row, which cost ~1 s per /api/reviews on 2026-12-22.
        """
        sig = self._status_signature()
        cache = self._cache
        if (cache is not None and cache["signature"] == sig
                and (time.monotonic() - cache["at"]) < SNAPSHOT_TTL_S):
            return cache
        if cache is not None and cache["signature"] != sig:
            # a status/ticket/grade record changed from outside the store (worker,
            # ticketing, grading): that is a new revision like any write.
            self._revision += 1
            self._rev_cond.notify_all()
        raw = []
        for entry_sig in sig:
            path = self.root / entry_sig[0] / "status.json"
            try:
                with path.open(encoding="utf-8") as handle:
                    doc = json.load(handle)
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(doc, dict):
                raw.append(doc)
        rows = {(doc.get("id") or ""): doc for doc in raw}
        jobs = []
        for doc in raw:
            try:
                jobs.append(self._decorate(doc, rows=rows))
            except Exception:
                continue
        jobs.sort(key=lambda job: job.get("created_at") or "", reverse=True)
        reviews = self._reviews_from_rows(rows)
        cache = {"at": time.monotonic(), "signature": sig, "jobs": jobs, "rows": rows,
                 "reviews": reviews, "reasons": _group_reasons(reviews), "files": {}}
        self._cache = cache
        return cache

    def revision(self) -> int:
        """Current monotonic revision (also refreshes the snapshot if the signature moved)."""
        with self._cache_lock:
            self._snapshot_locked()
            return self._revision

    def revision_cached(self) -> int:
        """The last known revision without scanning the runs dir.

        Store writes bump it immediately (invalidate); the shared watcher keeps it
        current for changes made from outside the store. Used on the render cache
        hit path so 30 tabs swapping after one SSE event do not each re-scan."""
        with self._cache_lock:
            return self._revision

    def _ensure_revision_watcher(self) -> None:
        """One watcher per store: it turns external status-file changes into condition
        notifications so N SSE tabs wait on a condition instead of each scanning the dir."""
        with self._cache_lock:
            if self._revision_watcher is not None:
                return
            watcher = threading.Thread(target=self._revision_watch,
                                       name="dustbake-revision-watch", daemon=True)
            self._revision_watcher = watcher
            watcher.start()

    def _revision_watch(self) -> None:
        while True:
            try:
                with self._cache_lock:
                    before = self._revision
                    self._snapshot_locked()
                    if self._revision != before:
                        self._rev_cond.notify_all()
            except Exception:
                pass
            time.sleep(REVISION_WATCH_S)

    def wait_for_revision(self, since: int, timeout: float = 15.0) -> int:
        """Block until the revision differs from `since` (or timeout); returns the revision."""
        self._ensure_revision_watcher()
        with self._rev_cond:
            deadline = time.monotonic() + timeout
            while self._revision == since:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._rev_cond.wait(remaining)
            return self._revision

    def _snapshot_files_locked(self, snap: dict, job_id: str) -> list[str]:
        fmap = snap.setdefault("files", {})
        if job_id not in fmap:
            if job_id in (snap.get("rows") or {}):
                try:
                    out = self.root / job_id / "out"
                    fmap[job_id] = sorted(path.name for path in out.iterdir()
                                          if path.is_file() and is_output_name(path.name))
                except OSError:
                    fmap[job_id] = []
            else:
                fmap[job_id] = []
        return list(fmap[job_id])

    def _resume(self) -> None:
        """Jobs live on disk: a restart must not orphan queued work or lie about a run it killed."""
        for path in sorted(self.root.glob("*/status.json")):
            try:
                with path.open(encoding="utf-8") as handle:
                    job = json.load(handle)
            except (OSError, json.JSONDecodeError):
                continue
            if job.get("status") == "queued":
                self._queue.put(job["id"])
            elif job.get("status") == "running":
                # A restart delays a generation, it does not cancel it: the requester asked
                # for a textured object, so requeue the work instead of marking it failed.
                pid = job.get("pid")
                if isinstance(pid, int) and pid > 0:
                    try:
                        os.killpg(pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                job.update(status="queued", pid=None,
                           note="resumed after a service restart; the run is restarted")
                self._queue.put(job["id"])
                atomic_json(path, job)

    def create(self, filename: str, description: str, views: int, atlas: int, payload: bytes, extra: dict | None = None,
               requested_by: str | None = None, control: str | None = None,
               seed_requested: int | None = None, moss_prefix: str | None = None,
               moss_neg: str | None = None, moss_enrich: str | None = None,
               views_forced: list | None = None) -> dict:
        if not SAFE_INPUT_NAME.fullmatch(filename or ""):
            raise ValueError("Use a simple filename with letters, digits, dot, underscore or dash")
        suffix = Path(filename).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise ValueError("Only .glb, .sculta or .blend models are accepted")
        if not payload:
            raise ValueError("The uploaded model is empty")
        if len(payload) > MAX_MODEL:
            raise ValueError("Model exceeds the 32 MiB limit")
        description = (description or "").strip()
        if not description or len(description) > 1000:
            raise ValueError("Description must contain 1–1000 characters")
        # (b) control/lifecycle metadata (e.g. "restart-survival control") is a separate
        # record field, never sent to MOSS as part of the appearance prompt (--desc).
        control = (control or "").strip() if isinstance(control, str) else ""
        if len(control) > 200:
            raise ValueError("Control label is limited to 200 characters")
        # (d) per-job seed pin for intentional A/B pairs only; ordinary jobs stay random.
        if seed_requested is not None:
            if isinstance(seed_requested, bool) or not isinstance(seed_requested, int):
                raise ValueError("seed_requested must be an integer")
            if not (0 <= seed_requested < 2 ** 31):
                raise ValueError("seed_requested must be between 0 and 2147483647")
        # per-job prompt overrides for A/B cells (#1233): defaults unchanged when omitted;
        # always persisted verbatim and passed only in this job's child env.
        if moss_prefix is not None:
            if not isinstance(moss_prefix, str):
                raise ValueError("moss_prefix must be a string")
            if len(moss_prefix) > 500:
                raise ValueError("moss_prefix is limited to 500 characters")
        if moss_neg is not None:
            if not isinstance(moss_neg, str):
                raise ValueError("moss_neg must be a string")
            if not moss_neg.strip():
                raise ValueError("moss_neg must not be empty")
            if len(moss_neg) > 1000:
                raise ValueError("moss_neg is limited to 1000 characters")
        if moss_enrich is not None:
            if not isinstance(moss_enrich, str):
                raise ValueError("moss_enrich must be a string")
            moss_enrich = moss_enrich.strip().lower()
            if moss_enrich not in ("off", "clause", "parts", "neutral_pos", "camera"):
                raise ValueError("moss_enrich must be off, clause, parts, neutral_pos or camera")
        views_forced = normalize_views_forced(views_forced)
        if views not in (4, 8, 16):
            raise ValueError("Views must be 4, 8 or 16")
        if atlas not in (512, 1024, 2048):
            raise ValueError("Atlas must be 512, 1024 or 2048")
        if not self.mock:
            # #1213: ALWAYS a fresh check at acceptance — never the 60 s cached ok. One GET
            # (/object_info) per POST; the status read keeps the cache.
            ok, detail = moss_preflight(force=True)
            if not ok:
                record_generator_demand(detail)
                raise ValueError("Generator unavailable: " + detail)

        job_id = uuid.uuid4().hex[:12]
        job_dir = self.root / job_id
        source_dir = job_dir / "source"
        out_dir = job_dir / "out"
        source_dir.mkdir(parents=True)
        out_dir.mkdir()
        source = source_dir / filename
        source.write_bytes(payload)
        job = {
            "id": job_id,
            "filename": filename,
            "description": description,
            "control": control or None,
            "seed_requested": seed_requested,
            "moss_prefix": moss_prefix,
            "moss_neg_override": moss_neg,
            "moss_enrich_override": moss_enrich,
            "views_forced": views_forced,
            "views": views,
            "atlas": atlas,
            "status": "queued",
            "created_at": now(),
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "error": None,
            "files": [],
            "requested_by": requested_by,
        }
        if extra:
            job.update(extra)
        self._write(job_id, job)
        self._queue.put(job_id)
        return job

    def _path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        return self.root / job_id / "status.json"

    def _read(self, job_id: str) -> dict:
        with self._path(job_id).open(encoding="utf-8") as handle:
            return json.load(handle)

    def _write(self, job_id: str, job: dict) -> None:
        atomic_json(self._path(job_id), job)
        self.invalidate()

    def _update(self, job_id: str, **changes) -> dict:
        job = self._read(job_id)
        job.update(changes)
        self._write(job_id, job)
        return job

    def _record_moss_seed(self, job_id: str, out: Path) -> None:
        """Persist the seed + verbatim MOSS prompt/NEG/pointers moss_one.py wrote beside moss.png."""
        changes = {}
        try:
            doc = json.loads((out / "moss.seed.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            doc = None
        if isinstance(doc, dict):
            seed = doc.get("seed")
            if not isinstance(seed, bool) and isinstance(seed, int):
                changes["seed"] = seed
                changes["seed_pinned"] = bool(doc.get("seed_pinned", False))
        try:
            pdoc = json.loads((out / "moss.prompt.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            pdoc = None
        if isinstance(pdoc, dict):
            if "seed" not in changes:
                seed = pdoc.get("seed")
                if not isinstance(seed, bool) and isinstance(seed, int):
                    changes["seed"] = seed
                    changes["seed_pinned"] = bool(pdoc.get("seed_pinned", False))
            if isinstance(pdoc.get("prompt"), str):
                changes["moss_prompt"] = pdoc["prompt"]
            if isinstance(pdoc.get("neg"), str):
                changes["moss_neg"] = pdoc["neg"]
            if isinstance(pdoc.get("source"), str):
                changes["moss_source"] = pdoc["source"]
            if isinstance(pdoc.get("generator"), dict):
                changes["moss_generator"] = pdoc["generator"]
        if changes:
            self._update(job_id, **changes)

    def _record_atlas_sizes(self, job_id: str, out: Path) -> None:
        """Persist the master/export atlas sizes the run recorded (th-bn4): run.json's
        bake_atlas (always 2048) and output_atlas (the requested export size)."""
        try:
            doc = json.loads((out / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(doc, dict):
            return
        changes = {}
        for key in ("bake_atlas", "output_atlas"):
            value = doc.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                changes[key] = value
        # th-s3q: echo the forced shots the run received and the ones the planner
        # actually pinned (run.json view_plan.views[*].forced).
        forced = doc.get("views_forced")
        if isinstance(forced, list) and all(isinstance(x, str) for x in forced):
            changes["views_forced_run"] = forced
        vp = doc.get("view_plan")
        if isinstance(vp, dict) and isinstance(vp.get("views"), list):
            planned = []
            for view in vp["views"]:
                if isinstance(view, dict) and view.get("forced") is True:
                    az, el = view.get("az"), view.get("el")
                    if isinstance(az, (int, float)) and isinstance(el, (int, float)):
                        planned.append("%s/%s" % (_view_number(az), _view_number(el)))
            changes["views_forced_planned"] = planned
        if changes:
            self._update(job_id, **changes)

    # --- flags (ticket #1173) -------------------------------------------------------------
    # A flag is the USER'S verdict on a generation, and it lives BESIDE the record, never in
    # it: its own file `flag.json` in the job directory. status, exit_code, postflight and the
    # /grade record are untouched by a flag. Append-only: every flag keeps its time and hand.

    def flag_path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        return self.root / job_id / "flag.json"

    def read_flag(self, job_id: str) -> dict | None:
        try:
            with self.flag_path(job_id).open(encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    def add_flag(self, job_id: str, whats_wrong: str, by: str | None = None) -> dict:
        self._read(job_id)   # ValueError on a bad id, OSError if there is no such job
        text = (whats_wrong or "").strip()
        if not text:
            raise ValueError("whats_wrong must say what is wrong with the generation")
        if len(text) > 2000:
            raise ValueError("whats_wrong is limited to 2000 characters")
        who = (by or "").strip()[:80] or None
        record = self.read_flag(job_id) or {"job": job_id, "flags": []}
        flags = record.get("flags") if isinstance(record.get("flags"), list) else []
        entry = {"at": now_us(), "by": who, "whats_wrong": text}
        flags = flags + [entry]
        atomic_json(self.flag_path(job_id), {"job": job_id, "flags": flags})
        self.invalidate()
        return {"job": job_id, "at": entry["at"], "by": who, "whats_wrong": text, "count": len(flags)}

    def flags(self) -> list[dict]:
        """Every flag across every job, newest first: the survey's one-request read."""
        rows = []
        for path in self.root.glob("*/flag.json"):
            try:
                with path.open(encoding="utf-8") as handle:
                    record = json.load(handle)
            except (OSError, json.JSONDecodeError):
                continue
            job_id = path.parent.name
            try:
                job = self._read(job_id)
            except (OSError, ValueError, json.JSONDecodeError):
                job = {"id": job_id}
            for entry in ticketing.effective_flags(record.get("flags") or []):
                rows.append({"job": job_id, "filename": job.get("filename"),
                             "description": job.get("description"),
                             "status": job.get("status"), "at": entry.get("at"),
                             "by": entry.get("by"), "whats_wrong": entry.get("whats_wrong")})
        return sorted(rows, key=lambda row: row.get("at") or "", reverse=True)

    # --- operator review (ticket #1233, Evans 2026-12-20) ---------------------------------
    # /review is the rating place in the Dustbake interface: one append-only `review.json`
    # per run, beside flag/acceptance and never in status, postflight, grade or acceptance.
    # A reject writes the existing flag record (flag.json), which is what files/reopens
    # the bead through ticketing.sweep. An accept is rating-only: any corrections text is
    # kept as notes in review.json and never flags or reopens the request.

    def review_path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        return self.root / job_id / "review.json"

    def read_review(self, job_id: str) -> dict | None:
        try:
            with self.review_path(job_id).open(encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    def add_review(self, job_id: str, rating: str, reason: str = "", corrections: str = "",
                   by: str | None = None) -> dict:
        """Record one operator rating (accept|reject) + reason/corrections beside the job."""
        job = self._read(job_id)   # ValueError on a bad id, OSError if there is no such job
        job_status = job.get("status")
        if job_status not in ("succeeded", "failed"):
            # th-6jd: a review is a verdict on an output; a queued/running attempt has none yet.
            # A reject stamped before the run finishes wrote a flag and filed a false
            # failed-generation bead for a job that then succeeded.
            raise ValueError("job is still %s; a review needs a finished run (succeeded or failed)"
                             % job_status)
        rating = (rating or "").strip().lower()
        if rating not in ("accept", "reject"):
            raise ValueError("rating must be accept or reject")
        reason = (reason or "").strip()
        corrections = (corrections or "").strip()
        if len(reason) > 1000:
            raise ValueError("reason is limited to 1000 characters")
        if len(corrections) > 1000:
            raise ValueError("corrections are limited to 1000 characters")
        who = (by or "").strip()[:80] or None
        record = self.read_review(job_id) or {"job": job_id, "reviews": []}
        reviews = record.get("reviews") if isinstance(record.get("reviews"), list) else []
        entry = {"at": now_us(), "by": who, "rating": rating,
                 "reason": reason, "corrections": corrections}
        reviews = reviews + [entry]
        atomic_json(self.review_path(job_id), {"job": job_id, "reviews": reviews})
        self.invalidate()
        flag_record = None
        if rating == "reject":
            parts = ["review: " + rating]
            if reason:
                parts.append("reason: " + reason)
            if corrections:
                parts.append("corrections: " + corrections)
            flag_record = self.add_flag(job_id, " · ".join(parts)[:2000], who)
        return {"job": job_id, "at": entry["at"], "by": who, "rating": rating,
                "reason": reason, "corrections": corrections, "count": len(reviews),
                "flag": flag_record}

    def _reviews_from_rows(self, rows: dict) -> list[dict]:
        """Every review across every job, newest first, joined to the snapshot's status rows
        so one request does not re-read every status.json per reviewed job."""
        out = []
        for path in self.root.glob("*/review.json"):
            try:
                with path.open(encoding="utf-8") as handle:
                    record = json.load(handle)
            except (OSError, json.JSONDecodeError):
                continue
            job_id = path.parent.name
            job = rows.get(job_id) or {}
            for entry in record.get("reviews") or []:
                if not isinstance(entry, dict):
                    continue
                out.append({"job": job_id, "filename": job.get("filename"),
                            "description": job.get("description"),
                            "status": job.get("status"), "at": entry.get("at"),
                            "by": entry.get("by"), "rating": entry.get("rating"),
                            "reason": entry.get("reason"),
                            "corrections": entry.get("corrections")})
        return sorted(out, key=lambda row: row.get("at") or "", reverse=True)

    def reviews(self) -> list[dict]:
        """Every review across every job, newest first: the survey's one-request read."""
        return [dict(row) for row in self._snapshot()["reviews"]]

    def review_reasons(self, review_rows: list[dict] | None = None) -> list[dict]:
        """Distinct previous review reasons: case/whitespace-folded, first spelling,
        ordered by use count then most recent. Pass review_rows to reuse one reviews() read."""
        if review_rows is None:
            return [dict(g) for g in self._snapshot()["reasons"]]
        return [dict(g) for g in _group_reasons(review_rows)]

    def review_queue(self, first_ids: list[str] | None = None) -> list[dict]:
        """Review order: most recent first (created_at descending, id as tie-break).

        `first_ids` (the shadow candidates) is kept in the API response as a badge list; it
        no longer reorders the queue (Evans 2026-12-20: the new generations were hard to
        find).  Only finished runs are reviewable: queued/running attempts have no output
        yet and stay out of the queue (th-6jd).
        """
        jobs = [job for job in self.list() if job.get("status") in ("succeeded", "failed")]

        def newest(job):
            return (job.get("created_at") or "", job.get("id") or "")

        return sorted(jobs, key=newest, reverse=True)

    # --- acceptance and the request state (lifecycle standard, #1174 / #1173) ---------------
    # `status` is the pipeline's own record and no user act rewrites it. The REQUEST state is
    # DERIVED from the files: a generated artifact is OPEN (`generated_unverified`) until a named
    # reader accepts it (`achieved`); any user flag moves the request back to `failed` OPEN and
    # the measurements and an earlier acceptance stay in the record.

    def acceptance_path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        return self.root / job_id / "accept.json"

    def read_acceptance(self, job_id: str) -> dict | None:
        try:
            with self.acceptance_path(job_id).open(encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    def add_acceptance(self, job_id: str, reader: str, evidence: str) -> dict:
        """Append a reader's acceptance. `reader` is the token-derived identity, never a body field."""
        self._read(job_id)
        who = (reader or "").strip()[:80]
        ev = (evidence or "").strip()[:2000]
        if not who:
            raise ValueError("an acceptance has a reader; identity comes from the token, never from a name field")
        if not ev:
            raise ValueError("an acceptance names the evidence read (evidence)")
        artifact = self.root / job_id / "out" / "model_textured.glb"
        sha = hashlib.sha256(artifact.read_bytes()).hexdigest() if artifact.is_file() else None
        record = self.read_acceptance(job_id) or {"job": job_id, "acceptances": []}
        accepts = list(record.get("acceptances") or [])
        entry = {"at": now_us(), "reader": who, "evidence": ev,
                 "artifact": "model_textured.glb", "artifact_sha256": sha}
        accepts.append(entry)
        atomic_json(self.acceptance_path(job_id), {"job": job_id, "acceptances": accepts})
        self.invalidate()
        return {"job": job_id, **entry, "count": len(accepts)}

    def delegates_path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        return self.root / job_id / "delegates.json"

    def read_delegates(self, job_id: str) -> list[dict]:
        try:
            with self.delegates_path(job_id).open(encoding="utf-8") as handle:
                value = json.load(handle)
            return list(value.get("delegates") or []) if isinstance(value, dict) else []
        except (OSError, ValueError, json.JSONDecodeError):
            return []

    def delegates_for(self, job_id: str) -> set:
        """Delegates named on any attempt in this request's lineage."""
        out = set()
        for member in self._lineage(job_id).get("members") or []:
            for entry in self.read_delegates(str(member.get("id") or "")):
                if entry.get("delegate"):
                    out.add(entry["delegate"])
        return out

    def add_delegate(self, job_id: str, delegate: str, by: str) -> dict:
        self._read(job_id)
        who = (delegate or "").strip()[:80]
        if not who:
            raise ValueError("delegate must name a reader")
        entries = self.read_delegates(job_id)
        if any(e.get("delegate") == who for e in entries):
            return {"job": job_id, "delegate": who, "already": True}
        entry = {"at": now_us(), "delegate": who, "by": by}
        entries.append(entry)
        atomic_json(self.delegates_path(job_id), {"job": job_id, "delegates": entries})
        self.invalidate()
        return {"job": job_id, **entry, "already": False}

    # --- supersession: a failed original linked to an achieved same-intent successor ----------
    # Lifecycle standard (#1174, nime 2026-12-15): terminal non-success `superseded`,
    # `superseded_by: <job id>`, `open: false`. Only the requester or a named delegate may
    # perform it; the successor must already be `achieved` for the same intent (same source
    # bytes); the original keeps its failure evidence and is never reclassified as achieved.

    def superseded_path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        return self.root / job_id / "superseded.json"

    def read_supersession(self, job_id: str) -> dict | None:
        try:
            with self.superseded_path(job_id).open(encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except (OSError, ValueError, json.JSONDecodeError):
            return None

    def _source_digest(self, job_id: str) -> str | None:
        """sha256 over the job's source files (names and bytes, sorted): the intent's geometry."""
        src = self.root / job_id / "source"
        if not src.is_dir():
            return None
        files = sorted(p for p in src.iterdir() if p.is_file())
        if not files:
            return None
        digest = hashlib.sha256()
        for path in files:
            digest.update(path.name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
        return digest.hexdigest()

    def add_supersession(self, job_id: str, by: str, successor: str, evidence: str) -> dict:
        """The requester links this failed original to a successor that achieved the same intent.
        The original's status, evidence, flag and acceptance record are untouched: only the
        derived request state becomes terminal `superseded` (standard: #1174, 2026-12-15)."""
        self._read(job_id)
        who = (by or "").strip()[:80]
        succ = (successor or "").strip()
        ev = (evidence or "").strip()[:2000]
        if not who:
            raise ValueError("a supersession names the requester's hand (reader); identity comes from the token")
        if not SAFE_JOB_ID.fullmatch(succ or ""):
            raise ValueError("successor must be a job id (12 hex): got %r" % (successor,))
        if succ == job_id:
            raise ValueError("a job cannot supersede itself; name the successor that achieved the intent")
        try:
            successor_job = self._read(succ)
        except (OSError, ValueError, json.JSONDecodeError):
            raise ValueError("successor job %s not found" % succ)
        succ_state = self._request_state(successor_job)
        if succ_state.get("state") != "achieved":
            raise ValueError("successor %s is not achieved (state %r); only an achieved successor "
                             "may supersede" % (succ, succ_state.get("state")))
        here = self._source_digest(job_id)
        there = self._source_digest(succ)
        if not here or not there or here != there:
            raise ValueError("successor %s is not the same intent: source digest %s vs %s"
                             % (succ, (here or "none")[:12], (there or "none")[:12]))
        record = self.read_supersession(job_id) or {"job": job_id, "supersessions": []}
        entries = list(record.get("supersessions") or [])
        if any(e.get("successor") == succ for e in entries):
            return {"job": job_id, "successor": succ, "already": True, "count": len(entries)}
        entry = {"at": now_us(), "by": who, "successor": succ, "evidence": ev, "source_sha256": here}
        entries.append(entry)
        atomic_json(self.superseded_path(job_id), {"job": job_id, "supersessions": entries})
        self.invalidate()
        return {"job": job_id, **entry, "count": len(entries), "already": False}

    # --- claim: an authenticated reader claims an unowned job (#1176) -----------------------
    # The 24 jobs that predate the bearer-token door have `requested_by: null`. A claim records
    # who the requester is (reader + time, append-only `claim.json`); it is NOT an acceptance
    # and does not move the derived request state. Once claimed, the normal delegate rules
    # apply: only the requester may add a delegate, a delegate may accept.

    def claim_path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        return self.root / job_id / "claim.json"

    def read_claims(self, job_id: str) -> list[dict]:
        try:
            with self.claim_path(job_id).open(encoding="utf-8") as handle:
                value = json.load(handle)
            return list(value.get("claims") or []) if isinstance(value, dict) else []
        except (OSError, ValueError, json.JSONDecodeError):
            return []

    def requester_of(self, job_id: str, job: dict | None = None) -> str | None:
        """The requester: `requested_by` from the job, else the latest claim by a reader."""
        if job is None:
            try:
                job = self._read(job_id)
            except (OSError, ValueError, json.JSONDecodeError):
                job = {}
        if job.get("requested_by"):
            return str(job["requested_by"])
        claims = self.read_claims(job_id)
        for entry in reversed(claims):
            if isinstance(entry, dict) and entry.get("reader"):
                return str(entry["reader"])
        # a successor run inherits the request's requester across the repair_of lineage
        parent = job.get("repair_of")
        if parent and parent != job_id and SAFE_JOB_ID.fullmatch(str(parent)):
            try:
                parent_job = self._read(str(parent))
            except (OSError, ValueError, json.JSONDecodeError):
                parent_job = None
            if isinstance(parent_job, dict):
                return self.requester_of(str(parent), parent_job)
        return None

    def add_claim(self, job_id: str, reader: str) -> dict:
        job = self._read(job_id)
        who = (reader or "").strip()[:80]
        if not who:
            raise ValueError("a claim names a reader; identity comes from the token")
        existing = self.requester_of(job_id, job)
        if existing:
            raise ClaimTaken(existing)
        entry = {"at": now_us(), "reader": who}
        claims = self.read_claims(job_id) + [entry]
        atomic_json(self.claim_path(job_id), {"job": job_id, "claims": claims})
        self.invalidate()
        return {"job": job_id, **entry, "count": len(claims)}

    def _lineage(self, job_id: str, rows: dict | None = None) -> dict:
        """The request's attempt chain (root + repair_of successors), oldest -> newest."""
        if rows is None:
            rows = {}
            for path in self.root.glob("*/status.json"):
                try:
                    doc = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(doc, dict):
                    rows[doc.get("id") or path.parent.name] = doc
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
        root = root_of(job_id)
        members = [doc for jid, doc in rows.items() if root_of(jid) == root]
        members.sort(key=lambda d: (depth(d.get("id") or ""), str(d.get("created_at") or ""),
                                    str(d.get("id") or "")))
        ids = [m.get("id") for m in members]
        idx = ids.index(job_id) if job_id in ids else -1
        successor = None
        if idx >= 0 and idx + 1 < len(members):
            successor = members[idx + 1].get("id")
        return {"root": root, "members": members, "ids": ids, "successor": successor,
                "attempts": len(members), "latest": (members[-1] if members else {"id": job_id})}

    def version_target(self, job_id: str) -> dict:
        """Resolve a version request: the referenced job must exist; the new version
        attaches to the latest member of that job's chain (root + repair_of successors)."""
        jid = job_id.strip() if isinstance(job_id, str) else ""
        if not SAFE_JOB_ID.fullmatch(jid):
            raise ValueError("version_of must be a job id (12 hex): got %r" % (job_id,))
        try:
            doc = self._read(jid)
        except (OSError, ValueError, json.JSONDecodeError):
            raise LookupError("version_of job %s not found" % jid)
        lin = self._lineage(jid)
        ids = lin.get("ids") or [jid]
        latest_id = ids[-1]
        latest = lin.get("latest") or doc
        return {"root": lin.get("root") or jid, "latest": latest_id,
                "latest_job": latest, "count": len(ids), "ids": ids}

    def create_version(self, job_id: str, overrides: dict | None = None,
                       requested_by: str | None = None) -> dict:
        """Create version N+1 of a job's request from its latest version.

        Same source bytes and parameters unless overridden: description, views, atlas,
        views_forced, control, moss_prefix/neg/enrich, seed_requested (a pinned seed stays
        pinned; unpinned re-rolls unless seed_requested is passed). The new job carries
        repair_of = the latest version, so the chain stays linear V1 -> V2 -> V3. Refuses
        while a version is still queued/running."""
        ov = dict(overrides or {})
        tgt = self.version_target(job_id)
        latest_id = tgt["latest"]
        latest = tgt["latest_job"] or {}
        if latest.get("status") in ("queued", "running"):
            raise ValueError("the request already has an active version (%s %s); wait for it to finish"
                             % (latest_id, latest.get("status")))

        def pick(key, default_key=None):
            return ov[key] if key in ov else latest.get(default_key or key)

        filename = str(pick("filename") or "")
        if ov.get("data_b64"):
            payload = base64.b64decode(str(ov["data_b64"]), validate=True)
        else:
            source = self.root / latest_id / "source" / filename
            if not filename or not source.is_file():
                raise ValueError("the previous version's source is not in the run directory; pass filename + data_b64")
            payload = source.read_bytes()
        requester = self.requester_of(latest_id, latest) or requested_by
        job = self.create(
            filename, str(pick("description") or ""), int(pick("views") or 16),
            int(pick("atlas") or 2048), payload,
            requested_by=requester,
            control=str(pick("control") or ""),
            seed_requested=pick("seed_requested"),
            moss_prefix=pick("moss_prefix"),
            moss_neg=ov["moss_neg"] if "moss_neg" in ov else latest.get("moss_neg_override"),
            moss_enrich=pick("moss_enrich", "moss_enrich_override"),
            views_forced=ov["views_forced"] if "views_forced" in ov else latest.get("views_forced"),
            extra={"repair_of": latest_id, "repair_trigger": "manual"},
        )
        return self.get(job["id"])

    def _request_state(self, job: dict, lineage: dict | None = None) -> dict:
        """The request's derived state across its attempt chain (status + flags + acceptance).

        No automatic rerun: a postflight failure, review reject or failed run leaves the
        request in `needs_work` (the ticket asks for pipeline/prompt/source repair). A
        successor that succeeded reads `updated` until acceptance; acceptance stays the
        reader-token act (`achieved`).
        """
        job_id = job.get("id", "")
        lin = lineage or self._lineage(job_id)
        members = lin.get("members") or ([job] if job else [])
        latest = lin.get("latest") or job
        latest_id = latest.get("id", job_id)
        attempts = lin.get("attempts", max(1, len(members)))
        requester = self.requester_of(job_id, job)
        if not requester:
            for member in members:
                requester = self.requester_of(str(member.get("id") or ""), member)
                if requester:
                    break

        flags_job = ticketing.effective_flags((self.read_flag(job_id) or {}).get("flags") or [])
        last_flag_job = flags_job[-1] if flags_job else None
        flags_latest = ticketing.effective_flags((self.read_flag(latest_id) or {}).get("flags") or [])
        last_flag = flags_latest[-1] if flags_latest else None
        accepts_all = []
        for member in members:
            mid = member.get("id")
            if not mid:
                continue
            accepts_all += [a for a in ((self.read_acceptance(str(mid)) or {}).get("acceptances") or [])
                            if isinstance(a, dict) and a.get("reader")]
        latest_stamp = str(latest.get("finished_at") or latest.get("created_at") or "")
        accepts_current = [a for a in accepts_all
                           if not latest_stamp or str(a.get("at") or "") > latest_stamp]
        last_accept = (max(accepts_current, key=lambda a: str(a.get("at") or ""))
                       if accepts_current else None)
        reviews_latest = (self.read_review(latest_id) or {}).get("reviews") or []
        last_review = reviews_latest[-1] if reviews_latest else None
        sups = ((self.read_supersession(job_id) or {}).get("supersessions") or [])
        last_sup = sups[-1] if sups else None
        latest_status = latest.get("status")
        updated = max([str(x) for x in (latest.get("finished_at"), latest.get("started_at"),
                                         latest.get("created_at"), job.get("finished_at"),
                                         job.get("created_at")) if x]
                      + ([last_flag.get("at")] if last_flag and last_flag.get("at") else [])
                      + ([last_accept.get("at")] if last_accept and last_accept.get("at") else [])
                      + ([last_sup.get("at")] if last_sup and last_sup.get("at") else [])
                      + ([""]))
        flagged_after = bool(last_flag) and (last_accept is None
                                             or (last_flag.get("at") or "") > (last_accept.get("at") or ""))
        rejected = (bool(last_review) and last_review.get("rating") == "reject") or flagged_after
        superseded = bool(last_sup) and not (
            last_flag_job and (last_flag_job.get("at") or "") > (last_sup.get("at") or ""))
        pf = latest.get("postflight") if isinstance(latest.get("postflight"), dict) else None
        pf_ok = bool(pf.get("ok")) if pf is not None else True
        active = [m for m in members if m.get("status") in ("queued", "running")]

        if active:
            act = active[-1]
            if len(members) == 1 and act.get("id") == job_id and latest_status == "queued":
                state, is_open, reason, owner, next_action = (
                    "received", True, "queued; work has not started", "service", "start the attempt")
            elif len(members) == 1 and act.get("id") == job_id and latest_status == "running":
                state, is_open, reason, owner, next_action = (
                    "running", True, "an attempt is running", "service", "wait for the attempt")
            else:
                state, is_open = "re_running", True
                reason = "attempt %s is %s" % (act.get("id"), act.get("status"))
                owner, next_action = "service", "wait for the successor attempt"
        elif latest_status == "succeeded":
            if rejected:
                state = "needs_work"
                is_open, owner = True, "desk"
                if last_flag and flagged_after:
                    reason = "user report: " + (last_flag.get("whats_wrong") or "")
                elif last_review and last_review.get("rating") == "reject":
                    reason = "review reject: " + ((last_review.get("reason") or last_review.get("corrections") or "")[:200])
                else:
                    reason = "user report: no reason recorded"
                next_action = "ticket open: repair the source or pipeline"
            elif not pf_ok:
                state = "needs_work"
                is_open, owner = True, "desk"
                reason = "latest attempt postflight failed: " + "; ".join(latest.get("postflight", {}).get("failures") or [])
                next_action = "ticket open: repair the source or pipeline"
            elif last_accept:
                state, is_open = "achieved", False
                reason = "accepted by " + str(last_accept.get("reader"))
                owner, next_action = last_accept.get("reader"), None
            elif len(members) > 1:
                state, is_open = "updated", True
                reason = "new attempt %s succeeded%s" % (
                    latest_id, " (postflight ok)" if pf is not None else "")
                owner, next_action = requester or "requester", "read the updated result and accept or flag it"
            else:
                state, is_open = "generated_unverified", True
                reason = "generated; no acceptance read yet"
                owner, next_action = requester or "requester", "read the artifact and accept or flag it"
        elif latest_status == "failed":
            state = "needs_work"
            is_open, owner = True, "desk"
            if last_flag and flagged_after:
                reason = "user report: " + (last_flag.get("whats_wrong") or "")
            elif last_review and last_review.get("rating") == "reject":
                reason = "review reject: " + ((last_review.get("reason") or "")[:200])
            else:
                reason = latest.get("error") or "attempt failed"
            next_action = "ticket open: repair the source or pipeline"
        else:
            state, is_open, reason, owner, next_action = (
                str(latest_status), True, "state %r has no lifecycle mapping" % latest_status, "desk", "inspect")
        if superseded and latest_status not in ("queued", "running"):
            state, is_open, owner, next_action = ("superseded", False, last_sup.get("by"), None)
            reason = "superseded by %s" % last_sup.get("successor")
        return {"state": state, "open": is_open, "reason": reason, "owner": owner,
                "next_action": next_action, "updated_at": updated, "acceptance": last_accept,
                "requester": requester, "flag_count": len(flags_job),
                "superseded_by": (last_sup.get("successor") if superseded else None),
                "successor": lin.get("successor"), "attempts": attempts,
                "versions": attempts, "latest_version": attempts,
                "version_root": lin.get("root"),
                "latest_attempt": latest_id, "request_root": lin.get("root")}

    def _decorate(self, job: dict, lineage: dict | None = None, rows: dict | None = None) -> dict:
        """Attach the last flag, the latest review, the derived request state and successor."""
        job_id = job.get("id", "")
        lin = lineage or self._lineage(job_id, rows)
        record = self.read_flag(job_id)
        flags = ticketing.effective_flags((record or {}).get("flags") or [])
        job["flag"] = dict(flags[-1], count=len(flags)) if flags else None
        review_record = self.read_review(job_id)
        reviews = (review_record or {}).get("reviews") or []
        job["review"] = dict(reviews[-1], count=len(reviews)) if reviews else None
        job["successor"] = lin.get("successor")
        job["attempts"] = lin.get("attempts")
        ids = lin.get("ids") or [job_id]
        version = ids.index(job_id) + 1 if job_id in ids else 1
        job["version"] = version
        job["versions_total"] = len(ids)
        job["version_root"] = lin.get("root")
        job["version_ids"] = list(ids)
        job["previous"] = ids[version - 2] if version >= 2 else None
        job["request"] = self._request_state(job, lin)
        # #1174 clause 3 (amended) / #1218: the failed-generation ticket and Kevu's beat need
        # the classifier class and the actual failure sentence (from the log when `error` is
        # null) on the row itself, not one lookup per job. No verdict field: this is the
        # classifier record only, and only for failed runs.
        if job.get("status") == "failed":
            try:
                job["failure"] = failure_classifier.classify(self.root / job.get("id", ""))
            except Exception:
                job["failure"] = None
        # the effective requester (requested_by or an authenticated claim) is visible on the row
        job.setdefault("requested_by", None)
        job["requester"] = job["request"].get("requester") or self.requester_of(job.get("id", ""), job)
        # #1188/#1195: the persisted grade record shows on EVERY job row — the list too —
        # so a status reader can count graded vs ungraded without asking per job.  Read
        # from the file; no model call.
        gpath = self.root / job_id / "out" / "grade.json" if job_id else None
        if gpath is not None and gpath.is_file():
            try:
                g = json.loads(gpath.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                g = {}
            job["grade"] = {"graded": True, "url": "/api/jobs/%s/grade" % job_id,
                            "graded_at": (g.get("at") or {}).get("value"),
                            "artifact_sha256": (g.get("artifact") or {}).get("sha256")}
        else:
            job["grade"] = {"graded": False, "url": "/api/jobs/%s/grade" % job_id}
        # #1218: the failed-generation bead filed for this request (the root job's ticket.json,
        # beside its record). A row with no bead carries {filed: false} so a reader can count
        # ticketed failures without a second request.
        record = ticketing.read_ticket(self, job_id) if job_id else None
        if record and isinstance(record.get("bead"), dict):
            job["ticket"] = {"filed": True, "bead": record["bead"].get("id"),
                             "external_ref": record.get("external_ref"),
                             "filed_at": record.get("filed_at")}
        else:
            job["ticket"] = {"filed": False, "bead": None, "external_ref": None}
        return job

    def delete(self, job_id: str) -> dict:
        """Remove a finished job's run dir and drop it from every read projection.

        For mistaken/probe submissions (Evans 2026-12-30, c9744b07cae9) that should never
        have been accepted. Only terminal jobs can be deleted; queued/running jobs raise
        JobActiveError (the worker owns their run dir). The snapshot invalidation bumps
        the revision so open pages/SSE see the row disappear immediately.
        """
        if not SAFE_JOB_ID.fullmatch(job_id):
            raise ValueError("Bad job id")
        with self._cache_lock:
            job_dir = self.root / job_id
            status_path = job_dir / "status.json"
            if not status_path.is_file():
                raise FileNotFoundError(job_id)
            job = self._read(job_id)
            status = job.get("status")
            if status in ("queued", "running"):
                raise JobActiveError("job %s is %s; only a finished job can be deleted" % (job_id, status))
            shutil.rmtree(job_dir)
            self.invalidate()
            return {"id": job_id, "deleted": True, "status": status,
                    "filename": job.get("filename")}

    def list(self) -> list[dict]:
        # Shallow copies: callers add presentation fields (e.g. /api/reviews sets "files")
        # and must not mutate the shared snapshot.
        return [dict(job) for job in self._snapshot()["jobs"]]

    def get(self, job_id: str) -> dict:
        return self._decorate(self._read(job_id))

    def files(self, job_id: str) -> list[str]:
        self._read(job_id)
        out = self.root / job_id / "out"
        return sorted(path.name for path in out.iterdir() if path.is_file() and is_output_name(path.name))

    def snapshot_files(self, job_id: str) -> list[str]:
        """Output names for a finished row in the review list, cached with the snapshot so a
        4 s poll does not iterdir every job's out/ directory again."""
        with self._cache_lock:
            snap = self._snapshot_locked()
            return self._snapshot_files_locked(snap, job_id)

    def _review_payload_locked(self, snap: dict, first: list[str]) -> dict:
        jobs = [job for job in snap["jobs"]
                if job.get("status") in ("succeeded", "failed")]
        jobs.sort(key=lambda job: ((job.get("created_at") or ""), job.get("id") or ""),
                  reverse=True)
        queue = []
        for job in jobs:
            row = dict(job)
            row["files"] = self._snapshot_files_locked(snap, row.get("id") or "")
            queue.append(row)
        return {"reviews": [dict(row) for row in snap["reviews"]],
                "reasons": [dict(group) for group in snap["reasons"]],
                "shadow_first": first, "queue": queue}

    def view_snapshot(self, first_ids: list[str] | None = None) -> dict:
        """The rendered-page data and its revision from ONE snapshot acquisition.

        The revision is read under the same lock as the data, so a render cache keyed
        by it can never pair a newer payload with an older revision."""
        first = [str(x) for x in (first_ids or [])]
        with self._cache_lock:
            snap = self._snapshot_locked()
            payload = self._review_payload_locked(snap, first)
            payload["revision"] = self._revision
            return payload

    def review_page(self, first_ids: list[str] | None = None) -> dict:
        """The whole /api/reviews payload from ONE snapshot acquisition.

        queue, file lists, reviews and reasons all come from the same lock hold, so a poll
        does one signature scan and never re-enters the snapshot per row."""
        payload = self.view_snapshot(first_ids)
        payload.pop("revision", None)
        return payload

    def file_path(self, job_id: str, name: str) -> Path | None:
        self._read(job_id)
        if not is_output_name(name):
            return None
        path = self.root / job_id / "out" / name
        return path if path.is_file() else None

    def log_path(self, job_id: str) -> Path | None:
        return self.file_path(job_id, "run.log")

    def bundle_bytes(self, job_id: str) -> bytes:
        """The downloadable bundle: outputs, the manifest, and the source as submitted."""
        self._read(job_id)
        job_dir = self.root / job_id
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted((job_dir / "out").iterdir()):
                if path.is_file() and is_output_name(path.name):
                    archive.write(path, arcname="out/" + path.name)
            status = job_dir / "status.json"
            if status.is_file():
                archive.write(status, arcname="status.json")
            source_dir = job_dir / "source"
            if source_dir.is_dir():
                for path in sorted(source_dir.iterdir()):
                    archive.write(path, arcname="source/" + path.name)
        return buf.getvalue()

    def _drain(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                job = self._update(job_id, status="running", started_at=now())
                if self.mock:
                    code = self._run_mock(job)
                else:
                    code = self._run_pipeline(job)
                if code != 0 and self._transient_moss_failure(job_id):
                    # "The job isn't over when the server sends a response." A MOSS failure is
                    # transient; reschedule with backoff instead of failing the request.
                    delay = self._moss_requeue(job_id)
                    self._queue.put(job_id) if delay == 0 else threading.Timer(
                        delay, lambda jid=job_id: self._queue.put(jid)).start()
                    continue
                self._update(job_id, status="succeeded" if code == 0 else "failed", exit_code=code,
                             finished_at=now(), files=self.files(job_id))
                if code != 0:
                    self._record_failure_sentence(job_id)
            except Exception as exc:  # the error belongs on the job, never on the service
                self._update(job_id, status="failed", error=f"{type(exc).__name__}: {exc}",
                             finished_at=now(), files=self.files(job_id))
            finally:
                self._queue.task_done()

    def _record_failure_sentence(self, job_id: str) -> str | None:
        """A failed run always carries the sentence that says why (#1172/#1218).

        Several exits are non-zero with the only failure sentence in `out/run.log`
        (the sculta compile error, a CLI refusal, an exhausted MOSS retry), leaving
        `error: null` in the record. The failure classifier reads the error field,
        postflight failures, and the log; store its sentence so every failed
        generation — the input to its ticket — has a readable reason. Never
        overwrites an error that is already present.
        """
        job = self._read(job_id)
        existing = (job.get("error") or "").strip()
        if existing:
            return existing
        try:
            verdict = failure_classifier.classify(self.root / job_id)
        except Exception:
            verdict = {}
        sentence = (verdict.get("sentence") or "").strip()
        if sentence:
            self._update(job_id, error=sentence[:300])
            return sentence[:300]
        return None

    def _transient_moss_failure(self, job_id: str) -> bool:
        """True when the run died in the generative step (retryable) rather than in the model."""
        for name in ("run.log", "out/run.log"):
            p = self.root / job_id / name
            try:
                t = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "moss generation failed" in t or "moss: ERROR" in t:
                return True
        return False

    def _moss_requeue(self, job_id: str):
        """Backoff for a retried MOSS run: 20s, 40s, 80s ... capped at 10 min. Never gives up."""
        job = self._read(job_id)
        n = int(job.get("moss_attempts") or 0) + 1
        delay = min(600, 20 * (2 ** min(n - 1, 5)))
        self._update(job_id, status="queued", pid=None, moss_attempts=n,
                     note="moss attempt %d failed; requeued in %ds" % (n, delay))
        return delay

    def _run_mock(self, job: dict) -> int:
        job_dir = self.root / job["id"]
        out = job_dir / "out"
        (out / "atlas.png").write_bytes(PNG_1PX)
        (out / "depth.png").write_bytes(PNG_1PX)
        (out / "spin.gif").write_bytes(PNG_1PX)
        source = next((job_dir / "source").iterdir())
        (out / "model_textured.glb").write_bytes(source.read_bytes())
        (out / "run.log").write_text("mock executor: no model was called\n", encoding="utf-8")
        return 0

    def _run_pipeline(self, job: dict) -> int:
        job_dir = self.root / job["id"]
        source = next((job_dir / "source").iterdir())
        out = job_dir / "out"
        model = source
        with (out / "run.log").open("w", encoding="utf-8") as log:
            if source.suffix.lower() == ".sculta":
                model = job_dir / "model.glb"
                log.write("sculta: compiling %s -> %s with %s eval --scene\n"
                          % (source.name, model.name, SCULTA_BIN))
                log.flush()
                conv = subprocess.run(
                    [SCULTA_BIN, "eval", "--scene", "--out", str(model), str(source)],
                    stdout=log, stderr=subprocess.STDOUT, text=True, timeout=600,
                )
                if conv.returncode != 0 or not model.is_file():
                    log.write("sculta: compile failed (exit %s)\n" % conv.returncode)
                    log.flush()
                    return conv.returncode or 6
            if source.suffix.lower() == ".blend":
                model = job_dir / "model.glb"
                converter = REPO / "web" / "blend_to_glb.py"
                log.write("blend: converting %s -> %s with bpy (%s, headless)\n"
                          % (source.name, model.name, BLEND_PY))
                log.flush()
                conv = subprocess.run(
                    [BLEND_PY, str(converter), str(source), str(model)],
                    stdout=log, stderr=subprocess.STDOUT, text=True, timeout=600,
                )
                if conv.returncode != 0 or not model.is_file():
                    log.write("blend: conversion failed (exit %s)\n" % conv.returncode)
                    log.flush()
                    return conv.returncode or 4
            # The core derives the MOSS sheet resolution from the depth grid itself
            # (#1148): 4 columns of 512 px tiles, rows = ceil(views/4). No sidecar
            # resolution file is needed, and a rectangular sheet can no longer meet a
            # square MOSS sheet (failure class B, #1172).
            # `dustbake run` takes OUT as a positional: run <model> --desc <d> <out>.
            # The repo README says --out and the binary refuses it (measured 2026-12-13).
            command = [
                DUSTBAKE_BIN, "run", str(model), "--desc", job["description"],
                str(out), "--views", str(job["views"]), "--atlas", str(job["atlas"]),
            ]
            for spec in job.get("views_forced") or []:
                command += ["--view", str(spec)]
            if COMFY_HOST:
                command += ["--comfy", COMFY_HOST]
            # seed pin / prompt overrides travel in THIS job's child env only; ordinary
            # jobs inherit none of MOSS_SEED / MOSS_PREFIX / MOSS_NEG.
            env = dict(os.environ)
            for key in ("MOSS_SEED", "MOSS_PREFIX", "MOSS_NEG", "MOSS_ENRICH"):
                env.pop(key, None)
            if job.get("seed_requested") is not None:
                env["MOSS_SEED"] = str(job["seed_requested"])
            if job.get("moss_prefix") is not None:
                env["MOSS_PREFIX"] = str(job["moss_prefix"])
            if job.get("moss_neg_override") is not None:
                env["MOSS_NEG"] = str(job["moss_neg_override"])
            if job.get("moss_enrich_override") is not None:
                env["MOSS_ENRICH"] = str(job["moss_enrich_override"])
            process = subprocess.Popen(
                command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, start_new_session=True, env=env,
            )
            self._update(job["id"], pid=process.pid)
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                code = process.wait(timeout=1800)
                self._record_moss_seed(job["id"], out)
                self._record_atlas_sizes(job["id"], out)
                if code == 0:
                    depth_size = png_dimensions(out / "depth.png")
                    moss_size = png_dimensions(out / "moss.png")
                    if depth_size != moss_size:
                        message = (f"postflight correspondence failure: depth sheet {depth_size} "
                                   f"but MOSS sheet {moss_size}; the GLB is retained but not accepted")
                        log.write(message + "\n")
                        raise RuntimeError(message)
                    # A render is not a success until it has been compared to the sheet MOSS
                    # handed us. The module's numbers and floors are in web/postflight.py.
                    from postflight import correspondence
                    # Small posters for a history list: a 1000px view is ~1 MB, a 256px JPEG
                    # is ~20 KB, and only the small one belongs on a row at rest (#1162).
                    try:
                        from PIL import Image
                        for view in out.glob("view_*.png"):
                            thumb = out / ("thumb_" + view.stem.split("_", 1)[1] + ".jpg")
                            with Image.open(view) as image:
                                image.convert("RGB").resize((256, 256), Image.LANCZOS).save(
                                    thumb, quality=85, optimize=True)
                    except Exception as exc:  # a poster is a convenience; never fail a bake for it
                        log.write("thumbs: skipped (%s: %s)\n" % (type(exc).__name__, exc))
                    metrics = correspondence(out)
                    log.write("postflight: " + json.dumps(metrics, sort_keys=True) + "\n")
                    log.flush()
                    self._update(job["id"], postflight=metrics)
                    if not metrics["ok"]:
                        raise RuntimeError("correspondence failure: " + "; ".join(metrics["failures"][:3]))
                return code
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=15)
                self._record_moss_seed(job["id"], out)
                self._record_atlas_sizes(job["id"], out)
                raise


_BINARY_FP = {"key": None, "value": None}


def binary_fingerprint() -> dict:
    """The running binary's identity (#1222): a stale runner binary was live while src moved.
    mtime + bytes are cheap; sha256 is cached by (mtime, size) and recomputed when it moves."""
    try:
        st = os.stat(DUSTBAKE_BIN)
    except OSError:
        return {"present": False, "mtime": None, "bytes": None, "sha256": None}
    key = (st.st_mtime_ns, st.st_size)
    if _BINARY_FP["key"] != key:
        import hashlib
        digest = hashlib.sha256()
        with open(DUSTBAKE_BIN, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        _BINARY_FP.update(key=key, value=digest.hexdigest())
    return {"present": True, "bytes": st.st_size, "sha256": _BINARY_FP["value"],
            "mtime": datetime.fromtimestamp(st.st_mtime, ZoneInfo("America/Detroit")).isoformat(timespec="seconds")}


def review_shadow_ids() -> list[str]:
    """Queue order file: shadow candidates first (ticket #1233)."""
    path = REPO / "web" / "review_shadow.json"
    try:
        ids = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    return [str(x) for x in ids] if isinstance(ids, list) else []


def repo_head() -> str:
    """The served commit (8 hex). Read the ref file directly when it is a normal checkout:
    /api/health is polled every few seconds and does not need a git subprocess each time."""
    git_dir = REPO / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:].strip()
            loose = git_dir / ref
            if loose.is_file():
                return loose.read_text(encoding="utf-8").strip()[:8]
            packed = git_dir / "packed-refs"
            if packed.is_file():
                for line in packed.read_text(encoding="utf-8").splitlines():
                    if line and not line.startswith(("#", "^")):
                        sha, _, name = line.partition(" ")
                        if name.strip() == ref:
                            return sha.strip()[:8]
        elif head:
            return head[:8]
    except OSError:
        pass
    try:
        return subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "--short=8", "HEAD"],
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return "unknown"


def health_payload(store: JobStore) -> dict:
    """The /api/health object; shared by the JSON route and the server-rendered page."""
    jobs = store.list()
    counts = {state: sum(job["status"] == state for job in jobs)
              for state in ("queued", "running", "succeeded", "failed")}
    gen_ok, gen_detail = (True, "mock") if store.mock else moss_preflight()
    checked_at = datetime.fromtimestamp(_preflight["at"], ZoneInfo("America/Detroit")).isoformat(timespec="seconds") \
        if _preflight.get("at") else None
    checked_age = round(time.time() - _preflight["at"], 1) if _preflight.get("at") else None
    return {
        "service": "dustbake-dashboard", "time": now(), "mock": store.mock,
        "repo": str(REPO), "repo_head": repo_head(), "binary_present": os.path.isfile(DUSTBAKE_BIN),
        "binary": binary_fingerprint(),
        "generator": {"host": COMFY_HOST, "moss_nodes_ok": gen_ok, "detail": gen_detail,
                      "checked_at": checked_at, "checked_age_s": checked_age,
                      **demand_state()},
        "jobs": counts, "worker_alive": store._worker.is_alive(),
        "tickets": ticketing.health(store),
    }


def make_handler(store: JobStore, allowed_hosts: set[str], readers_file: Path | None = None):
    readers_path = Path(readers_file) if readers_file else None

    # Rendered page/fragment bytes cached per (revision, template key): an unchanged
    # revision never re-renders (identical bytes for the test), and a shell-only edit
    # to index.html still takes effect without a service restart. Renders are
    # single-flight: when a revision changes, all tabs waking on the SSE event wait
    # for the one render instead of each rebuilding the 200-job payload.
    render_cond = threading.Condition(threading.Lock())
    render_cache: dict = {"key": None, "page": None, "fragment": None,
                          "page_gz": None, "fragment_gz": None,
                          "revision": None, "rendering": False}

    def rendered() -> dict:
        store._ensure_revision_watcher()
        with render_cond:
            while True:
                rev = store.revision_cached()
                key = (rev, tuple(render.template_key() or []))
                if render_cache["key"] == key and render_cache["page"] is not None:
                    return dict(render_cache)
                if not render_cache["rendering"]:
                    render_cache["rendering"] = True
                    break
                render_cond.wait(timeout=5.0)
        try:
            payload = store.view_snapshot(review_shadow_ids())
            rev = payload["revision"]
            key = (rev, tuple(render.template_key() or []))
            with render_cond:
                if render_cache["key"] == key and render_cache["page"] is not None:
                    result = dict(render_cache)
                    render_cache["rendering"] = False
                    render_cond.notify_all()
                    return result
            payload["health"] = health_payload(store)
            page = render.render_page(payload).encode("utf-8")
            fragment = render.render_jobs_fragment(payload).encode("utf-8")
            fresh = {"key": key, "revision": rev, "etag": '"%s"' % rev,
                     "page": page, "fragment": fragment,
                     "page_gz": gzip.compress(page), "fragment_gz": gzip.compress(fragment)}
            with render_cond:
                if render_cache["revision"] is None or rev >= render_cache["revision"]:
                    render_cache.update(fresh)
                result = dict(render_cache)
                render_cache["rendering"] = False
                render_cond.notify_all()
                return result
        except Exception:
            with render_cond:
                render_cache["rendering"] = False
                render_cond.notify_all()
            raise

    class Handler(BaseHTTPRequestHandler):
        server_version = "DustbakeDashboard/0.1"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _headers(self, content_type="application/json; charset=utf-8",
                     cache_control="no-store") -> None:
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", cache_control)
            # `blob:` is required, and the reason is measured rather than assumed: a GLB that
            # EMBEDS its textures hands them to the loader as blob: URLs, and three's GLTFLoader
            # fetches them. Without it the console says
            #   Connecting to 'blob:http://...' violates "default-src 'self'". Note that
            #   'connect-src' was not explicitly set, so 'default-src' is used as a fallback.
            #   THREE.GLTFLoader: Couldn't load texture blob:...
            # and the asset renders as untextured grey with no other symptom. Blob URLs are
            # created by this document, not fetched from the network, so this widens no origin.
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; "
                "img-src 'self' data: blob:; "
                "connect-src 'self' blob: data:; "
                "style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'",
            )

        def _json(self, value, status=HTTPStatus.OK) -> None:
            raw = json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n"
            body = raw
            encoding = None
            # The review list is ~900 KB at 186 jobs and is polled every 4 s; gzip cuts it to
            # ~30 KB with no change for clients that do not ask for it.
            if len(raw) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
                body = gzip.compress(raw)
                encoding = "gzip"
            self.send_response(status)
            self._headers()
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _bytes(self, value: bytes, content_type: str, status=HTTPStatus.OK) -> None:
            self.send_response(status)
            self._headers(content_type)
            self.send_header("Content-Length", str(len(value)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(value)

        def _etag_matches(self, etag: str) -> bool:
            header = self.headers.get("If-None-Match") or ""
            for part in header.split(","):
                token = part.strip()
                if not token:
                    continue
                if token == "*":
                    return True
                if token.startswith("W/"):
                    token = token[2:].strip()
                if token == etag or token.strip('"') == etag.strip('"'):
                    return True
            return False

        def _rendered(self, body: bytes, gzip_body: bytes, etag: str,
                      content_type="text/html; charset=utf-8") -> None:
            """Serve cached rendered HTML with ETag/304 and gzip when accepted."""
            if self._etag_matches(etag):
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self._headers(content_type, cache_control="no-cache")
                self.send_header("ETag", etag)
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                return
            use_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            payload = gzip_body if use_gzip else body
            self.send_response(HTTPStatus.OK)
            self._headers(content_type, cache_control="no-cache")
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def _events(self) -> None:
            """GET /api/events: one SSE stream per open tab.

            The server sends `event: revision` with `data: <rev>` only when the
            store revision changes (shared watcher; no per-tab queue data). A
            `since=<rev>` query makes the stream catch up immediately when the
            page was rendered just before the stream connected."""
            query = parse_qs(urlsplit(self.path).query)
            since_raw = (query.get("since") or [None])[0]
            since = None
            if since_raw is not None:
                try:
                    since = int(since_raw)
                except (TypeError, ValueError):
                    since = None
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.close_connection = True
            if self.command == "HEAD":
                return
            try:
                rev = store.revision()
                if since is not None and since != rev:
                    self.wfile.write(("event: revision\ndata: %s\n\n" % rev).encode("utf-8"))
                    self.wfile.flush()
                last = rev
                while True:
                    nxt = store.wait_for_revision(last, timeout=SSE_KEEPALIVE_S)
                    if nxt != last:
                        last = nxt
                        self.wfile.write(("event: revision\ndata: %s\n\n" % last).encode("utf-8"))
                        self.wfile.flush()
                    else:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def _static(self, relative: str) -> None:
            """Serve the viewer's own assets from web/static, and nothing else.

            The vendored three.js and the viewer's own JS/CSS have to come from this host for the
            page to have no CDN dependency, and the dashboard previously served only `/` and the
            API. This is the whole of the new surface, so it is guarded rather than general: the
            resolved path must stay inside web/static, must be a regular file, and must carry an
            extension on STATIC_TYPES. No listing, no traversal, no dotfiles.
            """
            base = (REPO / "web" / "static").resolve()
            target = (base / relative).resolve()
            if target != base and base not in target.parents:
                return self._json({"error": "path outside web/static"}, HTTPStatus.NOT_FOUND)
            if target.suffix.lower() not in STATIC_TYPES or not target.is_file():
                return self._json({"error": "not a static asset"}, HTTPStatus.NOT_FOUND)
            return self._bytes(target.read_bytes(), STATIC_TYPES[target.suffix.lower()])

        def _readers(self) -> dict[str, str]:
            return load_readers(readers_path)

        def _reader(self) -> str | None:
            """The authenticated reader from `Authorization: Bearer <token>` (#1176).

            Identity is derived from the operator's readers file only — never from `by` or any
            other field the caller writes into a body. Unknown or absent token -> None.
            """
            header = (self.headers.get("Authorization") or "").strip()
            if not header.lower().startswith("bearer "):
                return None
            token = header[7:].strip()
            if not token:
                return None
            return self._readers().get(token)

        def _host_ok(self) -> bool:
            host = self.headers.get("Host", "").split(":", 1)[0].lower()
            return not allowed_hosts or host in allowed_hosts

        def _origin_ok(self) -> bool:
            """The Origin must be one of the allowed hosts AND use this service's own port.

            A browser Origin always carries the port when it is non-default, so comparing it to a
            bare host refused every browser POST through the tailnet door — Firefox reports that
            403 as "NetworkError when attempting to fetch resource" (#1158). Comparing hostnames
            would allow any service on the same host to post; comparing ports too keeps it to
            same-origin (same host family, same service port).
            """
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return True
            host_header = self.headers.get("Host") or ""
            if not host_header:
                return False
            request_host, _, request_port = host_header.partition(":")
            try:
                parts = urlsplit(origin)
                origin_port = parts.port or (443 if parts.scheme == "https" else 80)
            except ValueError:
                return False
            if (parts.hostname or "").lower() not in allowed_hosts:
                return False
            if request_port.isdigit():
                return origin_port == int(request_port)
            return origin_port == (443 if parts.scheme == "https" else 80)

        def _read_json(self) -> dict:
            if self.headers.get("Content-Type", "").split(";", 1)[0].lower() != "application/json":
                raise ValueError("POST requires application/json")
            if self.headers.get("X-Requested-With", "") != "XMLHttpRequest":
                raise ValueError("POST requires X-Requested-With: XMLHttpRequest")
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_JSON:
                raise ValueError("Request body is empty or too large")
            value = json.loads(self.rfile.read(length))
            if not isinstance(value, dict):
                raise ValueError("Expected a JSON object")
            return value

        def do_HEAD(self) -> None:
            """HEAD answers what GET answers, without the body.

            One route table, two methods: the GET handlers run as usual and only the body
            write is skipped, so a route added later cannot answer HEAD differently by accident.
            """
            self.do_GET()

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._json({"error": "host not allowed"}, HTTPStatus.FORBIDDEN)
            path = unquote(urlsplit(self.path).path)
            if path in ("/", "/index.html", "/review", "/review.html"):
                # merged work-surface page: server-rendered from the snapshot, ETag/304
                cache = rendered()
                return self._rendered(cache["page"], cache["page_gz"], cache["etag"])
            if path in ("/fragment/jobs", "/fragment/review"):
                cache = rendered()
                return self._rendered(cache["fragment"], cache["fragment_gz"], cache["etag"])
            if path == "/api/events":
                return self._events()
            if path in ("/viewer", "/viewer.html"):
                page = REPO / "web" / "viewer.html"
                if not page.is_file():
                    return self._json({"error": "viewer.html is not installed"}, HTTPStatus.NOT_FOUND)
                return self._bytes(page.read_bytes(), "text/html; charset=utf-8")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/health":
                return self._json(health_payload(store))
            if path == "/api/info":
                return self._json({
                    "project": "Dustbake",
                    "repository": "http://100.64.0.1:3005/lark/dustbake",
                    "repository_mirror": "https://github.com/RecursiveRabbit/dustbake",
                    "pipeline": ["model", "depth views + camera manifest", "texture generator", "median bake", "GLB + atlas"],
                    "generators": {"established": "MOSS", "candidate": "Qwen-Image 2.1 + Fun-ControlNet-Union"},
                    "docs": ["README.md", "PIPELINE.md", "NOTES.md", "generators/README.md"],
                    "input_tags": {"low_priority": "glTF material name dustbake_lowprio* or node/mesh name lowprio*/dustbake_lowprio* (case-insensitive): objective weight 0.1, no coverage floor, low-priority-only directions capped at the 256 px tile and cannot win the hero rung (th-01o)"},
                    "api": ["GET /api/health", "GET /api/info", "GET /api/jobs", "POST /api/jobs",
                            "POST /api/jobs optional views_forced: [\"AZ/EL\" | \"top\"|\"bottom\"|\"front\"|\"back\"] (each pinned to the hero rung, max 16)",
                            "POST /api/jobs optional version_of: \"<job id>\" — create the next version (V2, V3, ...) of that job's request (rows carry version, versions_total, version_root, previous, version_ids)",
                            "POST /api/jobs/<id>/version {overrides...} — create the next version from the request's latest version (same source/parameters unless overridden: description, views, atlas, views_forced, control, seed_requested, moss_prefix, moss_neg, moss_enrich, filename+data_b64)",
                            "POST /grade {\"job\": \"<run id>\"}",
                            "POST /api/jobs/<id>/flag {\"whats_wrong\": \"...\", \"by\": \"...\"}",
                            "POST /api/jobs/<id>/accept {\"evidence\": \"...\"} + Authorization: Bearer <reader token>",
                            "POST /api/jobs/<id>/delegate {\"delegate\": \"<reader>\"} + requester token",
                            "POST /api/jobs/<id>/claim + reader token (claim an unowned job)",
                            "POST /api/jobs/<id>/supersede {\"successor\": \"<job id>\", \"evidence\": \"...\"} + requester/delegate token (#1174)",
                            "GET /api/flags", "GET /api/reviews", "GET /review",
                            "GET /fragment/jobs (server-rendered runs fragment, ETag/304)",
                            "GET /api/events (SSE revision stream)",
                            "POST /api/jobs/<id>/review {\"rating\": \"accept\"|\"reject\", \"reason\": \"...\", \"corrections\": \"...\", \"by\": \"...\"}",
                            "GET /api/open", "GET /renders", "GET /open",
                            "GET /api/jobs/<id>/failure",
                            "GET /api/jobs/<id>/grade",
                            "GET /api/jobs/<id>", "GET /api/jobs/<id>/files", "GET /api/jobs/<id>/files/<name>",
                            "GET /api/jobs/<id>/log",
                            "DELETE /api/jobs/<id> (delete a finished mistaken/probe job: removes its run dir, drops it from /api/jobs, /api/open, /api/reviews)",
                            "POST /api/jobs/<id>/withdraw (alias for DELETE /api/jobs/<id>)",],
                })
            if path == "/api/jobs":
                return self._json({"jobs": store.list()})
            if path == "/api/flags":
                return self._json({"flags": store.flags()})
            if path == "/api/open":
                return self._json({"open": [job for job in store.list()
                                                if (job.get("request") or {}).get("open")]})
            if path in ("/open", "/open.html"):
                page = REPO / "web" / "open.html"
                if not page.is_file():
                    return self._json({"error": "open.html is not installed"}, HTTPStatus.NOT_FOUND)
                return self._bytes(page.read_bytes(), "text/html; charset=utf-8")
            if path in ("/renders", "/renders.html"):
                page = REPO / "web" / "renders.html"
                if not page.is_file():
                    return self._json({"error": "renders.html is not installed"}, HTTPStatus.NOT_FOUND)
                return self._bytes(page.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/reviews":
                return self._json(store.review_page(review_shadow_ids()))
            if path == "/api/review-reasons":
                return self._json({"reasons": store.review_reasons()})
            bundle_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/bundle\.zip", path)
            if bundle_match:
                try:
                    body = store.bundle_bytes(bundle_match.group(1))
                except (OSError, ValueError):
                    return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
                self.send_response(HTTPStatus.OK)
                self._headers("application/zip")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="dustbake-{bundle_match.group(1)}.zip"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return None
            gmatch = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/grade", path)
            if gmatch:
                run_dir = store.root / gmatch.group(1)
                if not (run_dir / "status.json").is_file():
                    return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
                gpath = run_dir / "out" / "grade.json"
                if not gpath.is_file():
                    return self._json({"error": "not graded", "job": gmatch.group(1),
                                       "grade_url": "/api/jobs/%s/grade" % gmatch.group(1)},
                                      HTTPStatus.NOT_FOUND)
                try:
                    return self._json(json.loads(gpath.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError) as exc:
                    return self._json({"error": "grade record unreadable: %s" % exc},
                                      HTTPStatus.INTERNAL_SERVER_ERROR)
            fmatch = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/failure", path)
            if fmatch:
                run_dir = store.root / fmatch.group(1)
                if not (run_dir / "status.json").is_file():
                    return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
                try:
                    return self._json(failure_classifier.classify(run_dir))
                except Exception as exc:
                    return self._json({"error": "classify failed: %s: %s" % (type(exc).__name__, exc)},
                                      HTTPStatus.INTERNAL_SERVER_ERROR)
            match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})(?:/(files)(?:/([^/]+))?|/(log))?", path)
            if match:
                job_id, files_route, name, log_route = match.groups()
                try:
                    if files_route and name:
                        file_path = store.file_path(job_id, name)
                        if file_path is None:
                            return self._json({"error": "file not found"}, HTTPStatus.NOT_FOUND)
                        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                        body = file_path.read_bytes()
                        self.send_response(HTTPStatus.OK)
                        self._headers(content_type)
                        if name.endswith(".glb"):
                            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        if self.command != "HEAD":
                            self.wfile.write(body)
                        return None
                    if files_route:
                        return self._json({"files": store.files(job_id)})
                    if log_route:
                        log_path = store.log_path(job_id)
                        if log_path is None:
                            return self._json({"error": "log not found"}, HTTPStatus.NOT_FOUND)
                        return self._bytes(log_path.read_bytes(), "text/plain; charset=utf-8")
                    return self._json(store.get(job_id))
                except (OSError, ValueError):
                    return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def _grade(self) -> None:
            """POST /grade {"job": "<run id>"} -> one record (ticket #1161).

            The record is built in web/grading.py: facts (asset_facts, dova's leg),
            sees (the shared JoyCaption faculty on loopback), alignment (CLIP on
            CPU) and the maker's sentence. No verdict field; a refusal names its
            cause (422).
            """
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            job_id = str(value.get("job", "")).strip()
            if not SAFE_JOB_ID.fullmatch(job_id):
                return self._json({"error": "POST /grade takes {\"job\": \"<run id>\"}"}, HTTPStatus.BAD_REQUEST)
            run_dir = store.root / job_id
            if not (run_dir / "status.json").is_file():
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            try:
                record = grading.persist(run_dir, grading.grade(run_dir))
            except asset_facts.NoAtlas as exc:
                return self._json({"error": "refused by name: %s" % exc}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except grading.GradeRefused as exc:
                return self._json({"error": str(exc)}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except Exception as exc:
                return self._json({"error": "grade failed: %s: %s" % (type(exc).__name__, exc)},
                                  HTTPStatus.INTERNAL_SERVER_ERROR)
            return self._json(record)

        def _version(self, job_id: str) -> None:
            """POST /api/jobs/<id>/version {overrides...} -> 201.

            Create the next version (V2, V3, ...) of this request from its latest version:
            same source and parameters unless overridden (description, views, atlas,
            views_forced, control, seed_requested, moss_prefix, moss_neg, moss_enrich,
            filename+data_b64 for a new source). {} reruns the request unchanged."""
            had_auth = bool((self.headers.get("Authorization") or "").strip())
            reader = self._reader()
            if had_auth and reader is None:
                return self._json({"error": "invalid reader token (Authorization: Bearer)"},
                                  HTTPStatus.UNAUTHORIZED)
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            allowed = {"description", "views", "atlas", "views_forced", "control",
                       "seed_requested", "moss_prefix", "moss_neg", "moss_enrich",
                       "filename", "data_b64"}
            overrides = {k: v for k, v in value.items() if k in allowed}
            try:
                stored = store.create_version(job_id, overrides, requested_by=reader)
            except LookupError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except (ValueError, binascii.Error, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return self._json(stored, HTTPStatus.CREATED)

        def _flag(self, job_id: str) -> None:
            """POST /api/jobs/<id>/flag {"whats_wrong": "...", "by": "..."} -> 201 (ticket #1173).

            The user's verdict, recorded with a time and a hand, beside the measured record and
            never in it: the job's status, exit_code, postflight and /grade record do not move.
            """
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            try:
                stored = store.add_flag(job_id, str(value.get("whats_wrong") or ""),
                                        str(value.get("by") or ""))
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except OSError:
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            return self._json(stored, HTTPStatus.CREATED)

        def _review(self, job_id: str) -> None:
            """POST /api/jobs/<id>/review {"rating": "accept"|"reject", "reason": ...,"corrections": ...,"by": ...} -> 201.

            Append-only review.json beside the record; never mutates status, postflight, grade
            or acceptance. A reject also writes the flag path (flag.json), which files/reopens
            the bead through ticketing.sweep; accept is the rating only, and any corrections
            text stays review notes (lifecycle acceptance stays reader-token).
            """
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            try:
                stored = store.add_review(job_id, str(value.get("rating") or ""),
                                          str(value.get("reason") or ""),
                                          str(value.get("corrections") or ""),
                                          str(value.get("by") or ""))
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except OSError:
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            return self._json(stored, HTTPStatus.CREATED)

        def _accept(self, job_id: str) -> None:
            """POST /api/jobs/<id>/accept {"evidence": "..."} -> 201 (lifecycle spec / #1176).

            The reader comes from `Authorization: Bearer <token>` (the operator's readers file),
            never from a body field. Only the requesting user or a delegate they explicitly added
            may accept; anyone else is refused by name and the derived state does not move.
            """
            reader = self._reader()
            if reader is None:
                return self._json({"error": "acceptance requires an authenticated reader: send "
                                            "Authorization: Bearer <token>; a name typed in the body is not a reader"},
                                  HTTPStatus.UNAUTHORIZED)
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            try:
                job = store._read(job_id)
            except (OSError, ValueError):
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            requester = store.requester_of(job_id, job)
            if not requester:
                return self._json({"error": "this job records no requester (requested_by is null); "
                                            "acceptance cannot be attributed - only the requester or a delegate may accept"},
                                  HTTPStatus.FORBIDDEN)
            delegates = store.delegates_for(job_id)
            if reader != requester and reader not in delegates:
                return self._json({"error": "reader %r is not the requester (%r) and is not a delegate for this job"
                                            % (reader, requester)}, HTTPStatus.FORBIDDEN)
            try:
                stored = store.add_acceptance(job_id, reader, str(value.get("evidence") or ""))
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except OSError:
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            return self._json(stored, HTTPStatus.CREATED)

        def _delegate(self, job_id: str) -> None:
            """POST /api/jobs/<id>/delegate {"delegate": "<reader>"} -> 201 (#1176).

            Only the authenticated requester may add a delegate; the delegate must be a reader
            in the readers file. The grant is append-only in <runs>/<id>/delegates.json.
            """
            reader = self._reader()
            if reader is None:
                return self._json({"error": "delegation requires an authenticated reader: send Authorization: Bearer <token>"},
                                  HTTPStatus.UNAUTHORIZED)
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            try:
                job = store._read(job_id)
            except (OSError, ValueError):
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            requester = store.requester_of(job_id, job)
            if reader != requester:
                return self._json({"error": "only the requester (%r) may add a delegate; reader %r is not it"
                                            % (requester, reader)}, HTTPStatus.FORBIDDEN)
            delegate = str(value.get("delegate") or "").strip()
            known = set(self._readers().values())
            if delegate not in known:
                return self._json({"error": "delegate %r is not a known reader (readers file: %s)"
                                            % (delegate, ", ".join(sorted(known)) or "none")},
                                  HTTPStatus.BAD_REQUEST)
            stored = store.add_delegate(job_id, delegate, reader)
            return self._json(stored, HTTPStatus.CREATED)

        def _supersede(self, job_id: str) -> None:
            """POST /api/jobs/<id>/supersede {"successor": "<job id>", "evidence": "..."} -> 201.

            Lifecycle standard (#1174, nime 2026-12-15): terminal non-success `superseded` with
            `superseded_by: <job id>` and `open: false`. The reader comes from the bearer token;
            only the requester or a delegate they added may perform it; the successor must
            already be `achieved` for the same intent (same source bytes). The original's
            artifact stays failed with its evidence and flag; it never becomes `achieved`.
            """
            reader = self._reader()
            if reader is None:
                return self._json({"error": "supersede requires an authenticated reader: send "
                                            "Authorization: Bearer <token>; a name typed in the body is not a reader"},
                                  HTTPStatus.UNAUTHORIZED)
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            try:
                job = store._read(job_id)
            except (OSError, ValueError):
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            requester = store.requester_of(job_id, job)
            if not requester:
                return self._json({"error": "this job records no requester (requested_by is null); "
                                            "supersession cannot be attributed - only the requester or a delegate may supersede"},
                                  HTTPStatus.FORBIDDEN)
            delegates = store.delegates_for(job_id)
            if reader != requester and reader not in delegates:
                return self._json({"error": "reader %r is not the requester (%r) and is not a delegate for this job"
                                            % (reader, requester)}, HTTPStatus.FORBIDDEN)
            try:
                stored = store.add_supersession(job_id, reader, str(value.get("successor") or ""),
                                                str(value.get("evidence") or ""))
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except OSError:
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            return self._json(stored, HTTPStatus.CREATED)

        def _claim(self, job_id: str) -> None:
            """POST /api/jobs/<id>/claim -> 201: an authenticated reader claims an unowned job (#1176).

            A claim records who the requester is (reader + time, append-only `claim.json`). It is
            NOT an acceptance and does not change the derived request state; once claimed, the
            normal delegate rules apply. An already-owned job refuses with 409 naming the owner.
            """
            reader = self._reader()
            if reader is None:
                return self._json({"error": "claim requires an authenticated reader: send Authorization: Bearer <token>"},
                                  HTTPStatus.UNAUTHORIZED)
            if (self.headers.get("X-Requested-With") or "") != "XMLHttpRequest":
                return self._json({"error": "POST requires X-Requested-With: XMLHttpRequest"}, HTTPStatus.BAD_REQUEST)
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= MAX_JSON:
                self.rfile.read(length)   # body is optional and unused for a claim; drain it
            try:
                stored = store.add_claim(job_id, reader)
            except ClaimTaken as exc:
                return self._json({"error": "this job already has a requester (%r); claim refused" % exc.owner},
                                  HTTPStatus.CONFLICT)
            except ValueError:
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            except OSError:
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            return self._json(stored, HTTPStatus.CREATED)

        def _delete_job(self, job_id: str) -> None:
            """Shared implementation for DELETE /api/jobs/<id> and POST .../withdraw."""
            try:
                result = store.delete(job_id)
            except JobActiveError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
            except ValueError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except FileNotFoundError:
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            except OSError as exc:
                return self._json({"error": "delete failed: %s" % exc}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return self._json(result, HTTPStatus.OK)

        def do_DELETE(self) -> None:
            if not self._host_ok() or not self._origin_ok():
                return self._json({"error": "origin not allowed"}, HTTPStatus.FORBIDDEN)
            path = unquote(urlsplit(self.path).path)
            match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})", path)
            if not match:
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return self._delete_job(match.group(1))

        def do_POST(self) -> None:
            if not self._host_ok() or not self._origin_ok():
                return self._json({"error": "origin not allowed"}, HTTPStatus.FORBIDDEN)
            path = urlsplit(self.path).path
            withdraw_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/withdraw", path)
            if withdraw_match:
                return self._delete_job(withdraw_match.group(1))
            if path == "/grade":
                return self._grade()
            flag_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/flag", path)
            if flag_match:
                return self._flag(flag_match.group(1))
            review_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/review", path)
            if review_match:
                return self._review(review_match.group(1))
            accept_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/accept", path)
            if accept_match:
                return self._accept(accept_match.group(1))
            supersede_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/supersede", path)
            if supersede_match:
                return self._supersede(supersede_match.group(1))
            delegate_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/delegate", path)
            if delegate_match:
                return self._delegate(delegate_match.group(1))
            claim_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/claim", path)
            if claim_match:
                return self._claim(claim_match.group(1))
            version_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/version", path)
            if version_match:
                return self._version(version_match.group(1))
            if path != "/api/jobs":
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            try:
                value = self._read_json()
                payload = base64.b64decode(value.get("data_b64", ""), validate=True)
                had_auth = bool((self.headers.get("Authorization") or "").strip())
                reader = self._reader()
                if had_auth and reader is None:
                    return self._json({"error": "invalid reader token (Authorization: Bearer)"},
                                      HTTPStatus.UNAUTHORIZED)
                version_ref = value.get("version_of")
                if version_ref is None:
                    version_ref = value.get("repair_of")
                extra = None
                if version_ref is not None:
                    if not isinstance(version_ref, str) or not version_ref.strip():
                        raise ValueError("version_of must be a job id (12 hex)")
                    tgt = store.version_target(version_ref.strip())
                    latest_job = tgt.get("latest_job") or {}
                    if latest_job.get("status") in ("queued", "running"):
                        raise ValueError("the request already has an active version (%s %s); wait for it to finish"
                                         % (tgt["latest"], latest_job.get("status")))
                    extra = {"repair_of": tgt["latest"], "repair_trigger": "manual"}
                job = store.create(str(value.get("filename", "")), str(value.get("description", "")),
                                   int(value.get("views", 16)), int(value.get("atlas", 2048)), payload,
                                   requested_by=reader, control=str(value.get("control") or ""),
                                   seed_requested=value.get("seed_requested"),
                                   moss_prefix=value.get("moss_prefix"),
                                   moss_neg=value.get("moss_neg"),
                                   moss_enrich=value.get("moss_enrich"),
                                   views_forced=value.get("views_forced"), extra=extra)
                return self._json(job, HTTPStatus.ACCEPTED)
            except LookupError as exc:
                return self._json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except (ValueError, binascii.Error, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18900)
    parser.add_argument("--mock", action="store_true", help="Use the no-model test executor")
    parser.add_argument("--runs", default=os.environ.get("DUSTBAKE_RUNS", str(REPO / "out" / "web")))
    args = parser.parse_args()
    store = JobStore(Path(args.runs), mock=args.mock or os.environ.get("DUSTBAKE_MOCK") == "1")
    # #1218: the failed-generation filing thread (beads through the house's bd serve).
    # No credential or DUSTBAKE_TICKETS=0 -> no thread, and /api/health names tickets.enabled.
    if ticketing.config() is not None:
        threading.Thread(target=ticketing.sweeper_loop, args=(store,), name="dustbake-tickets",
                         daemon=True).start()
    allowed = {part.strip().lower() for part in os.environ.get("DUSTBAKE_WEB_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if part.strip()}
    server = ThreadingHTTPServer((args.host, args.port), make_handler(store, allowed))
    print(f"Dustbake dashboard on http://{args.host}:{args.port}/ (mock={store.mock}, runs={args.runs})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
