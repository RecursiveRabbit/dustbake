#!/usr/bin/env python3
"""Dustbake's executive dashboard and small JSON API.

Stdlib only. Runs one pipeline job at a time, persists every status transition,
and never interpolates user input into a shell command.
"""
from __future__ import annotations

import argparse
import base64
import io
import zipfile
import binascii
import json
import mimetypes
import os
import queue
import re
import signal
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
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

import asset_facts
import failure_classifier
import grading
import repairs

REPO = Path(os.environ.get("DUSTBAKE_REPO", Path(__file__).resolve().parents[1])).resolve()
DUSTBAKE_BIN = os.environ.get("DUSTBAKE_BIN", str(REPO / "target" / "release" / "dustbake"))
COMFY_HOST = os.environ.get("COMFY_HOST", "")
# The generator is MOSS through ComfyUI; these nodes must exist BEFORE a job is accepted.
MOSS_REQUIRED_NODES = ("TextEncodeMOSSImageEdit",)
MOSS_PREFLIGHT_TTL = 60.0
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
OUTPUT_NAMES = {
    "atlas.png", "depth.png", "moss.png", "model_textured.glb", "spin.gif",
    "run.log", "status.json", "cams.json", "groups.json", "model_uv.glb", "model.glb",
    "hero_paint.png", "three_quarter_paint.png", "fill_paint.png", "bench.json",
    "run.json", "layers.ora",
    # Diagnostics the pipeline already writes beside every bake, and the evidence surface #1142
    # consumes. Listed rather than globbed so a new output is a deliberate act.
    "atlas_counts.png", "atlas_coverage.png", "atlas_fallback.png", "atlas_observability.png",
    "contact_sheet.png", "metrics.json", "validator.json",
}
# Per-camera renders are named for their bearing, so they cannot be a literal list. Three digits
# and a fixed prefix/suffix: an output name cannot escape the job's own out/ directory through this.
OUTPUT_PATTERNS = (re.compile(r"^view_\d{3}\.png$"), re.compile(r"^thumb_\d{3}\.jpg$"))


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


_preflight = {"at": 0.0, "ok": False, "detail": "not checked yet"}


def moss_preflight(force: bool = False) -> tuple[bool, str]:
    """The generator's required nodes must be present before a job is accepted.

    A missing node is a refusal to start, never a queued job that fails minutes later.
    """
    if not COMFY_HOST:
        return False, "COMFY_HOST is not set: no generator is configured"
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


class JobStore:
    def __init__(self, root: Path, mock: bool = False):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.mock = mock
        self._queue: queue.Queue[str] = queue.Queue()
        self._worker = threading.Thread(target=self._drain, name="dustbake-worker", daemon=True)
        self._worker.start()
        self._resume()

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
                pid = job.get("pid")
                if isinstance(pid, int) and pid > 0:
                    try:
                        os.killpg(pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                job.update(status="failed",
                           error="interrupted by a service restart; the run directory is kept",
                           finished_at=now())
                atomic_json(path, job)

    def create(self, filename: str, description: str, views: int, atlas: int, payload: bytes, extra: dict | None = None) -> dict:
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
        if views not in (4, 8, 16):
            raise ValueError("Views must be 4, 8 or 16")
        if atlas not in (512, 1024, 2048):
            raise ValueError("Atlas must be 512, 1024 or 2048")
        if not self.mock:
            ok, detail = moss_preflight()
            if not ok:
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
            "views": views,
            "atlas": atlas,
            "status": "queued",
            "created_at": now(),
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "error": None,
            "files": [],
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

    def _update(self, job_id: str, **changes) -> dict:
        job = self._read(job_id)
        job.update(changes)
        self._write(job_id, job)
        return job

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
        entry = {"at": now(), "by": who, "whats_wrong": text}
        flags = flags + [entry]
        atomic_json(self.flag_path(job_id), {"job": job_id, "flags": flags})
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
            for entry in record.get("flags") or []:
                rows.append({"job": job_id, "filename": job.get("filename"),
                             "status": job.get("status"), "at": entry.get("at"),
                             "by": entry.get("by"), "whats_wrong": entry.get("whats_wrong")})
        return sorted(rows, key=lambda row: row.get("at") or "", reverse=True)

    def _decorate(self, job: dict) -> dict:
        """Attach the last flag to a job view. It is a separate field, never merged in."""
        record = self.read_flag(job.get("id", ""))
        flags = (record or {}).get("flags") or []
        job["flag"] = dict(flags[-1], count=len(flags)) if flags else None
        return job

    def list(self) -> list[dict]:
        jobs = []
        for path in self.root.glob("*/status.json"):
            try:
                with path.open(encoding="utf-8") as handle:
                    jobs.append(self._decorate(json.load(handle)))
            except (OSError, json.JSONDecodeError):
                continue
        return sorted(jobs, key=lambda job: job["created_at"], reverse=True)

    def get(self, job_id: str) -> dict:
        return self._decorate(self._read(job_id))

    def files(self, job_id: str) -> list[str]:
        self._read(job_id)
        out = self.root / job_id / "out"
        return sorted(path.name for path in out.iterdir() if path.is_file() and is_output_name(path.name))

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
                self._update(job_id, status="succeeded" if code == 0 else "failed", exit_code=code,
                             finished_at=now(), files=self.files(job_id))
            except Exception as exc:  # the error belongs on the job, never on the service
                self._update(job_id, status="failed", error=f"{type(exc).__name__}: {exc}",
                             finished_at=now(), files=self.files(job_id))
            finally:
                self._queue.task_done()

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
            # The core run path defaults MOSS to 2048x2048 even when the depth sheet is
            # rectangular (#1148). Pass its resolution-input file explicitly until the core
            # derives it itself: views uses four 512px columns and ceil(views/4) rows.
            moss_rows = (int(job["views"]) + 3) // 4
            moss_resolution = job_dir / "moss_resolution.txt"
            moss_resolution.write_text(f"2048x{moss_rows * 512}", encoding="utf-8")
            log.write("moss: explicit sheet resolution %s (depth grid 4x%d tiles)\n"
                      % (moss_resolution.read_text(), moss_rows))
            # `dustbake run` takes OUT as a positional: run <model> --desc <d> <out>.
            # The repo README says --out and the binary refuses it (measured 2026-12-13).
            command = [
                DUSTBAKE_BIN, "run", str(model), "--desc", job["description"],
                str(out), "--views", str(job["views"]), "--atlas", str(job["atlas"]),
                "--graph", str(moss_resolution),
            ]
            if COMFY_HOST:
                command += ["--comfy", COMFY_HOST]
            process = subprocess.Popen(
                command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, start_new_session=True,
            )
            self._update(job["id"], pid=process.pid)
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                code = process.wait(timeout=1800)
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
                raise


def repo_head() -> str:
    try:
        return subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "--short=8", "HEAD"],
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return "unknown"


def make_handler(store: JobStore, allowed_hosts: set[str]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DustbakeDashboard/0.1"

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _headers(self, content_type="application/json; charset=utf-8") -> None:
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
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
            body = json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n"
            self.send_response(status)
            self._headers()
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
            if path in ("/", "/index.html"):
                page = REPO / "web" / "index.html"
                return self._bytes(page.read_bytes(), "text/html; charset=utf-8")
            if path in ("/viewer", "/viewer.html"):
                page = REPO / "web" / "viewer.html"
                if not page.is_file():
                    return self._json({"error": "viewer.html is not installed"}, HTTPStatus.NOT_FOUND)
                return self._bytes(page.read_bytes(), "text/html; charset=utf-8")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/health":
                jobs = store.list()
                counts = {state: sum(job["status"] == state for job in jobs)
                          for state in ("queued", "running", "succeeded", "failed")}
                gen_ok, gen_detail = (True, "mock") if store.mock else moss_preflight()
                return self._json({
                    "service": "dustbake-dashboard", "time": now(), "mock": store.mock,
                    "repo": str(REPO), "repo_head": repo_head(), "binary_present": os.path.isfile(DUSTBAKE_BIN),
                    "generator": {"host": COMFY_HOST, "moss_nodes_ok": gen_ok, "detail": gen_detail},
                    "jobs": counts, "worker_alive": store._worker.is_alive(),
                })
            if path == "/api/info":
                return self._json({
                    "project": "Dustbake",
                    "repository": "http://100.64.0.1:3005/lark/dustbake",
                    "repository_mirror": "https://github.com/RecursiveRabbit/dustbake",
                    "pipeline": ["model", "depth views + camera manifest", "texture generator", "median bake", "GLB + atlas"],
                    "generators": {"established": "MOSS", "candidate": "Qwen-Image 2.1 + Fun-ControlNet-Union"},
                    "docs": ["README.md", "PIPELINE.md", "NOTES.md", "generators/README.md"],
                    "api": ["GET /api/health", "GET /api/info", "GET /api/jobs", "POST /api/jobs",
                            "POST /grade {\"job\": \"<run id>\"}",
                            "POST /api/jobs/<id>/flag {\"whats_wrong\": \"...\", \"by\": \"...\"}",
                            "GET /api/flags", "GET /renders",
                            "GET /api/jobs/<id>/failure", "POST /repair {\"job\": \"<run id>\"}",
                            "GET /api/jobs/<id>", "GET /api/jobs/<id>/files", "GET /api/jobs/<id>/files/<name>",
                            "GET /api/jobs/<id>/log"],
                })
            if path == "/api/jobs":
                return self._json({"jobs": store.list()})
            if path == "/api/flags":
                return self._json({"flags": store.flags()})
            if path in ("/renders", "/renders.html"):
                page = REPO / "web" / "renders.html"
                if not page.is_file():
                    return self._json({"error": "renders.html is not installed"}, HTTPStatus.NOT_FOUND)
                return self._bytes(page.read_bytes(), "text/html; charset=utf-8")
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

        def _repair(self) -> None:
            """POST /repair {"job": "<run id>"} -> what was attempted (ticket #1175).

            A repair is a NEW run with a pointer (repair_of) to the run it tried
            to fix; the original record is never rewritten.  A class with no
            mechanical repair answers 200 with attempted:false and a reason.
            """
            try:
                value = self._read_json()
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            job_id = str(value.get("job", "")).strip()
            if not SAFE_JOB_ID.fullmatch(job_id):
                return self._json({"error": "POST /repair takes {\"job\": \"<run id>\"}"}, HTTPStatus.BAD_REQUEST)
            run_dir = store.root / job_id
            if not (run_dir / "status.json").is_file():
                return self._json({"error": "job not found"}, HTTPStatus.NOT_FOUND)
            try:
                return self._json(repairs.attempt(store, job_id))
            except Exception as exc:
                return self._json({"error": "repair failed: %s: %s" % (type(exc).__name__, exc)},
                                  HTTPStatus.INTERNAL_SERVER_ERROR)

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
                record = grading.grade(run_dir)
            except asset_facts.NoAtlas as exc:
                return self._json({"error": "refused by name: %s" % exc}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except grading.GradeRefused as exc:
                return self._json({"error": str(exc)}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except Exception as exc:
                return self._json({"error": "grade failed: %s: %s" % (type(exc).__name__, exc)},
                                  HTTPStatus.INTERNAL_SERVER_ERROR)
            return self._json(record)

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

        def do_POST(self) -> None:
            if not self._host_ok() or not self._origin_ok():
                return self._json({"error": "origin not allowed"}, HTTPStatus.FORBIDDEN)
            path = urlsplit(self.path).path
            if path == "/grade":
                return self._grade()
            if path == "/repair":
                return self._repair()
            flag_match = re.fullmatch(r"/api/jobs/([0-9a-f]{12})/flag", path)
            if flag_match:
                return self._flag(flag_match.group(1))
            if path != "/api/jobs":
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            try:
                value = self._read_json()
                payload = base64.b64decode(value.get("data_b64", ""), validate=True)
                job = store.create(str(value.get("filename", "")), str(value.get("description", "")),
                                   int(value.get("views", 16)), int(value.get("atlas", 1024)), payload)
                return self._json(job, HTTPStatus.ACCEPTED)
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
