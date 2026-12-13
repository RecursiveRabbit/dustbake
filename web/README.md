# Dustbake executive dashboard

`web/dustbake_dashboard.py` is a stdlib-only web interface and JSON API for the working
Blender pipeline. It is a **dashboard for a project**, not a second pipeline: one worker
calls the existing `dustbake run` command with a fixed argument list and returns the
resulting atlas, GLB, depth sheet, spin and run log.

## What it provides

- A mobile-friendly page to upload a `.glb` or `.sculta`, describe the material, choose
  views/atlas, watch queued/running/succeeded/failed jobs, and download outputs.
- `GET /api/health` — repo head, binary presence, mock mode, worker liveness, job counts.
- `GET /api/info` — project metadata and the endpoint inventory.
- `GET /api/jobs` — newest-first job records.
- `POST /api/jobs` — accepts JSON `{filename, description, views, atlas, data_b64}` and
  returns `202` plus a job id. Models are limited to 32 MiB and filenames to a safe form.
- `GET /api/jobs/<id>`, `/files`, `/files/<name>`, and `/log` — status and safe output reads.

One job runs at a time. Every status transition is written atomically to
`<runs>/<id>/status.json`. A real run has a 30-minute timeout and its own process group.
There is no shell interpolation, arbitrary working directory, arbitrary command, arbitrary
output filename, or arbitrary origin. Host and Origin allowlists are configured through
`DUSTBAKE_WEB_ALLOWED_HOSTS`.

## Run it

```sh
export DUSTBAKE_REPO=/path/to/dustbake
export DUSTBAKE_BIN=/path/to/dustbake/target/release/dustbake
export DUSTBAKE_RUNS=/var/lib/dustbake-web/runs
export DUSTBAKE_WEB_ALLOWED_HOSTS=dustbake.example.internal,localhost,127.0.0.1
# Optional: passed through to the pipeline's --comfy argument
export COMFY_HOST=http://10.0.0.72:8188
python3 web/dustbake_dashboard.py --host 127.0.0.1 --port 18900
```

For a no-model acceptance run, add `--mock` or `DUSTBAKE_MOCK=1`. The mock executor writes
placeholder outputs and never calls a model; it is for service/API tests only and is clearly
labelled in `/api/health`.

## Tests

```sh
python3 -m unittest discover -s web -p 'test_*.py' -v
```

The suite covers mock execution, safe downloads, JSON POST/list/health, input and Origin
refusals, unknown jobs/files, and bad views/empty models.

## Deploy

`deploy/dustbake-web.service` is the systemd template used on z620. It reads the existing
compiled binary in Lark's persistent workspace, while job outputs go to Sexton's own runs
directory, not to Lark's workspace. Caddy should expose the service only through the named,
authenticated door; the service itself stays on loopback.
