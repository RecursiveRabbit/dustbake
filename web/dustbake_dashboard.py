#!/usr/bin/env python3
"""Dustbake's executive dashboard and small JSON API.

Stdlib only. Runs one pipeline job at a time, persists every status transition,
and never interpolates user input into a shell command.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import mimetypes
import os
import queue
import re
import signal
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

REPO = Path(os.environ.get("DUSTBAKE_REPO", Path(__file__).resolve().parents[1])).resolve()
DUSTBAKE_BIN = os.environ.get("DUSTBAKE_BIN", str(REPO / "target" / "release" / "dustbake"))
COMFY_HOST = os.environ.get("COMFY_HOST", "")
MAX_JSON = 70 * 1024 * 1024
MAX_MODEL = 32 * 1024 * 1024
ALLOWED_SUFFIXES = {".glb", ".sculta"}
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
    "run.log", "status.json", "cams.json", "groups.json", "model_uv.glb",
    "hero_paint.png", "three_quarter_paint.png", "fill_paint.png", "bench.json",
    # Diagnostics the pipeline already writes beside every bake, and the evidence surface #1142
    # consumes. Listed rather than globbed so a new output is a deliberate act.
    "atlas_counts.png", "atlas_coverage.png", "atlas_fallback.png", "atlas_observability.png",
    "model.glb", "run.json", "contact_sheet.png", "metrics.json", "validator.json",
}
# Per-camera renders are named for their bearing, so they cannot be a literal list. Three digits
# and a fixed prefix/suffix: an output name cannot escape the job's own out/ directory through this.
OUTPUT_PATTERNS = (re.compile(r"^view_\d{3}\.png$"),)


def is_output_name(name: str) -> bool:
    return name in OUTPUT_NAMES or any(pattern.fullmatch(name) for pattern in OUTPUT_PATTERNS)
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PzWvWQAAAABJRU5ErkJggg=="
)


def now() -> str:
    return datetime.now(ZoneInfo("America/Detroit")).isoformat(timespec="seconds")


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

    def create(self, filename: str, description: str, views: int, atlas: int, payload: bytes) -> dict:
        if not SAFE_INPUT_NAME.fullmatch(filename or ""):
            raise ValueError("Use a simple filename with letters, digits, dot, underscore or dash")
        suffix = Path(filename).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise ValueError("Only .glb or .sculta models are accepted")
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

    def list(self) -> list[dict]:
        jobs = []
        for path in self.root.glob("*/status.json"):
            try:
                with path.open(encoding="utf-8") as handle:
                    jobs.append(json.load(handle))
            except (OSError, json.JSONDecodeError):
                continue
        return sorted(jobs, key=lambda job: job["created_at"], reverse=True)

    def get(self, job_id: str) -> dict:
        return self._read(job_id)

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
        command = [
            DUSTBAKE_BIN, "run", str(source), "--desc", job["description"],
            "--out", str(out), "--views", str(job["views"]), "--atlas", str(job["atlas"]),
        ]
        if COMFY_HOST:
            command += ["--comfy", COMFY_HOST]
        with (out / "run.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, start_new_session=True,
            )
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                return process.wait(timeout=1800)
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
            self.wfile.write(body)

        def _bytes(self, value: bytes, content_type: str, status=HTTPStatus.OK) -> None:
            self.send_response(status)
            self._headers(content_type)
            self.send_header("Content-Length", str(len(value)))
            self.end_headers()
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
            origin = self.headers.get("Origin")
            if not origin:
                return True
            return any(origin.lower() in (f"http://{host}", f"https://{host}") for host in allowed_hosts)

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
                return self._json({
                    "service": "dustbake-dashboard", "time": now(), "mock": store.mock,
                    "repo": str(REPO), "repo_head": repo_head(), "binary_present": os.path.isfile(DUSTBAKE_BIN),
                    "jobs": counts, "worker_alive": store._worker.is_alive(),
                })
            if path == "/api/info":
                return self._json({
                    "project": "Dustbake", "repository": "https://github.com/RecursiveRabbit/dustbake",
                    "pipeline": ["model", "depth views + camera manifest", "texture generator", "median bake", "GLB + atlas"],
                    "generators": {"established": "MOSS", "candidate": "Qwen-Image 2.1 + Fun-ControlNet-Union"},
                    "docs": ["README.md", "PIPELINE.md", "NOTES.md", "generators/README.md"],
                    "api": ["GET /api/health", "GET /api/info", "GET /api/jobs", "POST /api/jobs",
                            "GET /api/jobs/<id>", "GET /api/jobs/<id>/files", "GET /api/jobs/<id>/files/<name>",
                            "GET /api/jobs/<id>/log"],
                })
            if path == "/api/jobs":
                return self._json({"jobs": store.list()})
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

        def do_POST(self) -> None:
            if not self._host_ok() or not self._origin_ok():
                return self._json({"error": "origin not allowed"}, HTTPStatus.FORBIDDEN)
            if urlsplit(self.path).path != "/api/jobs":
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
