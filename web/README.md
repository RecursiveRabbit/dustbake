# Dustbake executive dashboard

`web/dustbake_dashboard.py` is a stdlib-only web interface and JSON API for the working
Blender pipeline. It is a **dashboard for a project**, not a second pipeline: one worker
calls the existing `dustbake run` command with a fixed argument list and returns the
resulting atlas, GLB, depth sheet, spin and run log.

## What it provides

- A mobile-friendly page to upload a `.glb` or `.sculta`, describe the material, choose
  views/atlas, watch queued/running/succeeded/failed jobs, and download outputs.
- **Server-rendered work surface (th-qdm):** `GET /` (and `/review`, `/index.html`) is built in
  Python from the store snapshot (`web/render.py`) and served with gzip + `ETag: "<revision>"`;
  `If-None-Match` returns `304`. `GET /fragment/jobs` (alias `/fragment/review`) is the rendered
  summary + cards with the same ETag/304 rule. Browsers open one `GET /api/events` SSE stream;
  the server pushes `event: revision` / `data: <rev>` only when the monotonic revision changes
  (store write or status-signature change), and the page swaps the fragment. No per-tab JSON
  polling or client-side card rendering. All `/api/*` JSON routes below are unchanged for
  automation.
- `GET /api/health` — repo head, binary presence, mock mode, worker liveness, job counts.
- `GET /api/info` — project metadata and the endpoint inventory.
- `GET /api/jobs` — newest-first job records.
- `POST /api/jobs` — accepts JSON `{filename, description, views, atlas, data_b64}` and
  returns `202` plus a job id. Models are limited to 32 MiB and filenames to a safe form.
  Optional fields: `control`, `seed_requested`, `moss_prefix`, `moss_neg`, `moss_enrich`
  (`off`/`clause`/`parts`/`neutral_pos`/`camera`), and **`views_forced`** — a list of
  `AZ/EL` degree strings (e.g. `["0/90"]`) or shorthands `top` (0/90), `bottom` (0/-90),
  `front` (0/0), `back` (180/0); AZ is normalised to [0,360), EL must be in [-90,90], max 16
  (deduped). Each forced shot is locked into the view planner and pinned to the **hero**
  ladder rung; the planner fills the remaining panels and never drops a forced shot.
  Low-priority input geometry (`dustbake_lowprio*` material or `lowprio*` node/mesh name)
  is weighted 0.1 in the planner and carries no coverage floor; see **Accepted inputs**.
  Optional **`version_of`** (alias `repair_of`) names an existing job id: the new job
  becomes the next version (V2, V3 …) of that job's request instead of a separate job —
  see **Job versions**.
- `POST /api/jobs/<id>/version` — accepts JSON overrides (may be `{}`) and returns `201`:
  creates the **next version** (V2, V3 …) of that job's request from its latest version.
  The source bytes and all parameters (description, views, atlas, views_forced, control,
  seed_requested, moss_prefix, moss_neg, moss_enrich) are cloned unless overridden; pass
  `filename` + `data_b64` to attach a new source. A pinned seed stays pinned; an unpinned
  request re-rolls unless `seed_requested` is passed. Refused (`400`) while the request has
  a queued/running version; unknown id `404`.
- `GET /api/jobs/<id>`, `/files`, `/files/<name>`, and `/log` — status and safe output reads.
- `POST /api/jobs/<id>/flag` — accepts JSON `{whats_wrong, by?}` and returns `201`: the user's
  verdict on a generation, stored **beside** the record in `<runs>/<id>/flag.json` (append-only,
  with its own time and hand). A flag never changes `status`, `exit_code`, `postflight` or the
  `/grade` record, and deletes nothing. `GET /api/jobs` carries the last flag as `job.flag`.
- `GET /api/flags` — every flag across all jobs, newest first (ticket #1173: one request for the survey).
- `POST /api/jobs/<id>/accept` — accepts JSON `{evidence}` with `Authorization: Bearer <reader token>`
  and returns `201`: the authenticated reader's acceptance act (records `reader`, `evidence`, the
  artifact's sha256, `at`). Only this act makes a request `achieved`, and only the requesting
  user or a delegate they added can perform it (#1176).
- `POST /api/jobs/<id>/claim` — with `Authorization: Bearer <token>`, an authenticated reader
  claims an unowned job (`requested_by: null`): records reader/time in `<runs>/<id>/claim.json`
  (append-only). A claim is **not** an acceptance and does not change the derived request
  state; an already-owned job answers 409 naming the owner. After a claim the normal delegate
  rules apply (only the requester may delegate; a delegate may accept).
- `POST /api/jobs/<id>/delegate` — accepts JSON `{delegate}` with the requester's token: adds a
  named reader as an authorized delegate for that job (append-only `<runs>/<id>/delegates.json`).
- `GET /api/open` — every request whose derived `request.open` is true (state, reason, owner,
  next_action, updated_at); `GET /open` is the Open work page.
- `GET /renders` — the page of successful generations shown as renders (thumb_*.jpg / view_*.png / spin.gif).

## Job versions (V2, V3 …)

A restart of a rejected/failed job is a **new version of the same request**, not a new job.
Every job row carries `version` (1-based), `versions_total`, `version_root` (the V1 id),
`version_ids` (oldest → newest) and `previous`; the derived `request` carries `versions`,
`latest_version` and `version_root`. The lineage is the existing `repair_of` pointer
(root + successors), so tickets, requester inheritance and acceptance are unchanged: one
request, one acceptance, one ticket across all its versions.

Two ways to create the next version (Vela's restart path):

```sh
# 1) one call: clone the latest version of job <id>, override what changed
curl -s -X POST "$HOST/api/jobs/<id>/version" -H 'Content-Type: application/json' \
  -H 'X-Requested-With: XMLHttpRequest' -H 'Origin: '"$HOST" \
  -d '{"description":"a bulkhead lamp with a conical shade ...","views":16}'

# 2) re-post as usual, linked: POST /api/jobs with "version_of": "<any job id in the chain>"
curl -s -X POST "$HOST/api/jobs" -H 'Content-Type: application/json' \
  -H 'X-Requested-With: XMLHttpRequest' -H 'Origin: '"$HOST" \
  -d "{\"filename\":\"pod.glb\",\"description\":\"...\",\"views\":16,\"atlas\":2048,\"version_of\":\"<id>\",\"data_b64\":\"$b64\"}"
```

The work surface groups a request's versions under the newest one: it shows a **V2 of N**
badge, a version strip linking every version (`V1 · V2 · …`), and a collapsible
**Earlier versions** section with each earlier version's full card (its views, review and
status). A single-version job looks exactly as before. Passing a non-latest id always
attaches to the latest version, so chains stay linear.

## Request state (lifecycle standard, #1174, 2026-12-14; clause 3 amended 2026-12-15)

`status` is the pipeline record (queued / running / succeeded / failed) and no user act rewrites
it. Each job view carries a **derived** `request`: `state` (received / running /
`generated_unverified` / failed / achieved), `open`, `reason`, `owner`, `next_action`,
`updated_at`, `acceptance`. A generated artifact stays `generated_unverified` (OPEN) until a
authorized reader calls `POST /api/jobs/<id>/accept` — then it is `achieved`, closed. A user flag
moves the request back to `failed` OPEN while keeping the measurements and any earlier
acceptance (`accept.json`, `flag.json`). No timeout closes a request.

### Failed-generation tickets (clause 3 as amended, Evans 2026-12-15; #1174/#1218)

**One ticket per failed generation, assigned to @lark, tagging @kevu** (a repeat failure or a
new attempt appends to the same row; it is not per retry). The Dustbake job stays the open
request until the requesting reader accepts it; the engineering ticket is a defect carrier, not
a second completion state. This supersedes the earlier "no shadow ticket" clause.

The ticket body is assembled from the job's own record, not from a paraphrase (each failed
row in `GET /api/jobs` carries `job.failure` with `class`, `sentence`, `source` and
`repairable`, so the beat can read the whole failed list in one request):

- job id, filename and the user's intent (`description`): `GET /api/jobs/<id>`;
- the failure sentence: `status.json.error`, now **always populated** on a failed run
  (`_record_failure_sentence` stores the classifier's sentence when a non-zero exit left
  `error: null`); `GET /api/jobs/<id>/failure` returns `class`, `sentence`, `source` and
  `repairable` without a verdict field (#1175);
- postflight numbers: `job.postflight`;
- classifier class (#1175): `/failure`;
- grader record if present (#1161): `GET /api/jobs/<id>/grade`;
- run-log pointer: `GET /api/jobs/<id>/log`; job link: `/api/jobs/<id>` (and the dashboard row).

Filing itself is the service's side (#1218, dova). Lark's side is the engineering work on each
ticket assigned to it: read the record, fix the cause, verify, and leave the request open until
the requester accepts.

## Acceptance identity (#1176)

An acceptance names a reader only through a token: `Authorization: Bearer <token>` against the
operator's 0600 readers file (`DUSTBAKE_READERS`, default `/home/sexton/dustbake-api/readers.json`,
`{"readers": {"<name>": {"token": "…"}}}`). A name typed in a request body is ignored.

- `POST /api/jobs` with a Bearer token records `requested_by` = the authenticated reader; without a
  token the job is anonymous (`requested_by: null`) and cannot be accepted (it can still be flagged).
- Only the requester (token) may `POST /api/jobs/<id>/delegate`; the delegate must be a reader in
  the readers file.
- `POST /api/jobs/<id>/accept` needs a valid token (401 otherwise), and a reader who is the
  requester or a delegate (403 by name otherwise). `achieved` comes only from such an acceptance.

**Token containment:** a bearer token is read only from the `Authorization` header and is never
written to job records (`status.json`, `run.json`, `flag.json`, `accept.json`, `claim.json`),
bundles, logs, URLs or browser storage. The UI's token inputs are password-shaped and are not
persisted (`localStorage`/`sessionStorage` unused).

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

## This deployment (dova, 2026-12-13)

The service runs on z620 as `dustbake-api.service` (systemd, `User=sexton`), bound to the
house tailnet only: **`http://100.64.0.1:18900/`**. `DUSTBAKE_WEB_ALLOWED_HOSTS` is an
explicit list (`100.64.0.1,localhost,127.0.0.1,hopperworkstation,z620.tailnet.mesh`); the
unit binds the tailnet address, so there is no public door and no LAN exposure.

### Accepted inputs

| format | what happens |
|---|---|
| `.glb` | passed straight to `dustbake run` (the interchange path) |
| `.sculta` | compiled first with the real local CLI: `sculta eval --scene --out model.glb <file>` (the `@sculta/cli` npm package is not published — npm 404 — the Rust CLI at `tools/sculta` v0.4.6 is the engine) |
| `.blend` | converted first with a real headless Blender import/export: `bpy.ops.wm.open_mainfile` → `export_scene.gltf` (`web/blend_to_glb.py`, bpy 4.5.9 LTS) |

Every job keeps the file exactly as submitted under `source/`, and the conversion, when there
is one, is written into `out/run.log` before the pipeline starts.

**Low-priority faces/parts (th-01o).** A `.glb` can mark geometry the camera should not
chase — an underside, back panel or interior face — with a naming convention in the input
glTF: a **material** whose name starts with `dustbake_lowprio` (e.g. `dustbake_lowprio`,
`dustbake_lowprio_underside`), or a **node or mesh** name starting with `lowprio` or
`dustbake_lowprio` (case-insensitive, `-` and `_` equivalent). Tagged geometry keeps its
physical surface weight so the q/density term is honest, but its sample and group objective
weights are multiplied by `LOW_PRIORITY_WEIGHT = 0.1` and its coplanar groups get **no
coverage floor**. Directions that see only low-priority geometry (>=90% of visible weight,
`LOW_PRIORITY_DIR_SHARE`) are held at the smallest ladder rung (256 px) and skipped by
upgrade/plateau-fill: it still receives colour coverage on a small tile, but it cannot win
the hero rung or force a floor. `views_forced` can still pin a tagged side to the hero if
a specific shot is wanted.

### Generator preflight

The generator that actually runs today is **MOSS through ComfyUI**, and only TheMachine's
ComfyUI has the MOSS nodes: **`COMFY_HOST=http://10.0.0.72:8188`**. (z620's own 8188 refuses
`TextEncodeMOSSImageEdit`.) `POST /api/jobs` is refused, naming the missing node, if the
generator is unreachable or the required nodes are absent; `GET /api/health` carries the same
check under `generator`. A missing generator is a refusal to start, never a job that fails
minutes later.

The Qwen-Image 2.1 path in `generators/` is wired but not installed (Taiga #1094). If it is
enabled, its **research/non-commercial licence** boundary applies and must be stated on any
result produced with it. The MOSS path in use carries its own model terms (the MOSS base and
the feverdream LoRA are the installed weights); those terms travel with the model and are the
operator's to state per product.

### The bundle

`GET /api/jobs/<id>/bundle.zip` returns one archive: `out/` (final `model_textured.glb`,
`atlas.png`, `depth.png`, `moss.png`, `cams.json`, `run.json`, per-view stills, `spin.gif`,
atlas diagnostics, `run.log`), `status.json`, and `source/` as submitted. Individual files
remain available under `/api/jobs/<id>/files`.

### Contract, errors, limits

- One worker; a job is `queued → running → succeeded|failed`. `views` ∈ {4,8,16};
  `atlas` ∈ {512,1024,2048}; model ≤ 32 MiB; description 1–1000 chars; JSON body, `X-Requested-With: XMLHttpRequest`.
- Real runs have a 30-minute ceiling and their own process group.
- **Restart behaviour:** jobs live on disk. On restart, `queued` jobs are re-queued; a job that
  was `running` is marked `failed` with `interrupted by a service restart; the run directory is
  kept` (its process group is terminated first). Job records and outputs survive.

### Examples

```sh
HOST=http://100.64.0.1:18900

# Sculta
b64=$(base64 -w0 knob.sculta)
curl -s -X POST "$HOST/api/jobs" -H 'Content-Type: application/json' \
  -H 'X-Requested-With: XMLHttpRequest' \
  -d "{\"filename\":\"knob.sculta\",\"description\":\"a machined brass control knob\",\"views\":8,\"atlas\":512,\"data_b64\":\"$b64\"}"

# Forced hero shot (top-down, shorthand or AZ/EL)
curl -s -X POST "$HOST/api/jobs" -H 'Content-Type: application/json' \
  -H 'X-Requested-With: XMLHttpRequest' \
  -d "{\"filename\":\"knob.sculta\",\"description\":\"a machined brass control knob\",\"views\":8,\"atlas\":512,\"views_forced\":[\"top\"],\"data_b64\":\"$b64\"}"

# Blend
b64=$(base64 -w0 ship_box.blend)
curl -s -X POST "$HOST/api/jobs" -H 'Content-Type: application/json' \
  -H 'X-Requested-With: XMLHttpRequest' \
  -d "{\"filename\":\"ship_box.blend\",\"description\":\"a battered cargo hauler, warm ochre panels\",\"views\":8,\"atlas\":512,\"data_b64\":\"$b64\"}"

# Poll, then take the bundle and one file
curl -s "$HOST/api/jobs/<id>"
curl -s -o bundle.zip "$HOST/api/jobs/<id>/bundle.zip"
curl -s -o final.glb  "$HOST/api/jobs/<id>/files/model_textured.glb"
```
