# Deploying the Dustbake API (`dustbake-api.service`)

The service is the workbench and the JSON API: upload geometry + a prompt, run the real
`dustbake` pipeline, get a bundle back. It runs on **z620** as `sexton`, bound to the house
tailnet only — **`100.64.0.1:18900`** — with a fixed Host allow-list. There is no public door.

## What runs, and from where

```
/home/sexton/dustbake-api/
  run/          the git checkout, and the CLI's working directory (DUSTBAKE_REPO)
                web/           the API, the two pages, the viewer, postflight, blend_to_glb
                pipeline/      prep.py, finish.py          (identical to blender/ in this repo)
                tools/         moss_one, comfy, moss_depth, build_layers, make_gif
  runner/dustbake   the release binary (cargo build --release, from this repo)
  bin/bx            shim: `bx -c CODE` → the same bpy 4.5.9 LTS, headless
  bin/sculta        the local Rust sculta CLI (the npm @sculta/cli is not published)
  bin/submit.sh     the curl submitter
  var/runs/<id>/    jobs: source/, out/, status.json
```

`DUSTBAKE_REPO` must contain `pipeline/` and `tools/` because the CLI shells out to
`bx -c … pipeline/prep.py` and `python3 tools/moss_one.py` with that working directory.

**Provenance of the run-root tools (measured 2026-12-14):** `prep.py`, `finish.py`, `moss_one.py`
and `make_gif.py` are byte-identical to `blender/` in this repo. `tools/comfy.py` differs from the
repo's `blender/tools/comfy.py`, and `tools/build_layers.py` is not in the repo at all — both are
carried in `deploy/runroot/tools/` with their sha256s so the deployment is reproducible. Their
canonical home is Lark's lane; this directory is a snapshot, not a second source.

## Environment (in the unit, not in a file the service edits)

```
DUSTBAKE_REPO=/home/sexton/dustbake-api/run
DUSTBAKE_BIN=/home/sexton/dustbake-api/runner/dustbake
DUSTBAKE_RUNS=/home/sexton/dustbake-api/var/runs
COMFY_HOST=http://10.0.0.72:8188        # TheMachine's ComfyUI; z620's own has no MOSS nodes
DUSTBAKE_WEB_ALLOWED_HOSTS=100.64.0.1,localhost,127.0.0.1,hopperworkstation,z620.tailnet.mesh
PATH=/home/sexton/dustbake-api/bin:/usr/local/bin:/usr/bin:/bin
```

`DUSTBAKE_BPY` and `DUSTBAKE_SCULTA` exist as overrides for the two converters; the defaults are
the venv and the local CLI above.

## Install and restart

```
sudo install -m 0644 deploy/dustbake-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dustbake-api
```

**Restart rules that came from measurements, not caution:**
- Restart only at **zero Berth leases** (`BERTH_SOCKET=/run/berth/berth.sock berth status`), and
  compare a lease's **age** with the daemon's uptime afterwards: younger than the restart means it
  was granted after (nothing stranded); older means it was stranded.
- A restart **re-queues** jobs: a `queued` job stays queued, and a `running` job is
  re-queued by `JobStore._resume` (status `queued`, note "resumed after a service restart;
  the run is restarted") — the requester asked for a textured object, so a restart delays a
  generation instead of cancelling it. (The old text here said a running job was marked
  `failed — interrupted by a service restart`; that was true before `_resume`.)
- Page changes need **no restart**: `web/index.html` and `web/static/*` are read per request.

## The one check that says whether the deployed software is current

```
GET http://100.64.0.1:18900/api/health
```

`repo_head` is the running commit. If the served file's sha differs from that commit's file, the
deployment and the repo have drifted — commit or redeploy, do not leave it.

## The canonical source, and how a change reaches the workbench (2026-12-14, #1170)

Since 2026-12-14 the canonical repository is the private Forgejo repo **`lark/dustbake`**
(`http://100.64.0.1:3005/lark/dustbake`). Lark owns it; dova is a read+write collaborator.
GitHub `RecursiveRabbit/dustbake` is a **secondary publication mirror** and is not the
serving source.

The run root pulls `origin` from `lark/dustbake` over SSH with a read-only deploy key
(`/home/sexton/.ssh/dustbake-deploy_ed25519`, host alias `forgejo-dustbake` in
`~/.ssh/config`, registered on the repo as `z620 run-root deploy key (#1170)`):

```
origin  ssh://git@forgejo-dustbake/lark/dustbake.git
github  ssh://git@github-dustbake/RecursiveRabbit/dustbake.git    (mirror; pushed by deploy.sh, #1351)
```

The GitHub push uses sexton's own deploy key: `/home/sexton/.ssh/dustbake-github_ed25519`,
host alias `github-dustbake` in `~/.ssh/config`, registered on GitHub as a read-write
deploy key on `RecursiveRabbit/dustbake` (`z620 dustbake mirror (sexton, #1351)`).

### The deploy path

```
/home/sexton/dustbake-api/run/deploy/deploy.sh            # deploy now
/home/sexton/dustbake-api/run/deploy/deploy.sh --status   # heads, jobs, health — changes nothing
```

What it does, in order: `git fetch origin master`; if `origin/master` is already HEAD it
says "up to date" and still runs `mirror_github` (see below). Otherwise it runs the QR
gate on the candidate (§ below; gate on → required to pass), then `git merge --ff-only
origin/master` (never a force-merge; a diverged branch is refused). A job in flight no
longer holds the merge: since #1351 the deploy unit sets `DEPLOY_FORCE=yes` (Evans
2026-12-26: "I want to be hosting Master live at all times"), and a restart does not lose
the job — `JobStore._resume` requeues a running job (`status` running → queued, note
"resumed after a service restart; the run is restarted") and the intake batchfile retries.
`DEPLOY_FORCE=no deploy.sh` still holds for a zero-job slot if a hand wants one. If any
`web/*.py` changed it runs `sudo -n systemctl restart dustbake-api`; `web/index.html`
and `web/static/*` are read per request and need no restart, and `pipeline/`/`tools/` run
per job as subprocesses. Finally it curls `/api/health` and exits 0 only when `repo_head`
equals the new HEAD, then pushes HEAD to GitHub (§ The GitHub mirror, below).

A systemd timer (`dustbake-deploy.timer`, every minute, `deploy/dustbake-deploy.service`
+ `.timer` installed under `/etc/systemd/system/`) runs the same script, so a commit pushed
to `lark/dustbake` master reaches the workbench within about a minute — with a job in
flight too (#1351) — and is pushed to GitHub in the same tick. That is the whole path from
a commit to the served bytes: **push to `lark/dustbake` master → the timer pulls →
`/api/health` `repo_head` names the commit → `git push github HEAD:master`.**

## The GitHub mirror (#1351, 2026-12-26)

`RecursiveRabbit/dustbake` on GitHub is the public mirror of `lark/dustbake`. Since #1351
(Evans: "When you merge to master I want it deployed and pushed to GitHub") `deploy.sh`
pushes the deployed HEAD to GitHub on every master advance: after `/api/health` has named
the new HEAD, `git push github HEAD:master` — fast-forward only (git refuses a non-ff, so
GitHub is never force-pushed) — and again on the "up to date" path whenever
`refs/remotes/github/master` does not carry HEAD, so a failed push heals on the next tick.
A failed push exits 5 after the deploy is already live (the mirror stays behind; the next
minute's tick retries). The witness is
`git -C /home/sexton/dustbake-api/run rev-parse github/master` (== HEAD after a push).

After any deploy, the checks are the ones above: `GET /api/health` (`repo_head`), `GET /`
(the page), `POST /grade {"job":"<run id>"}` (the seven-key record), and
`git -C /home/sexton/dustbake-api/run log --oneline -1`.

### In Lark's pod

Her clone is `~/workspace/dustbake` (origin `http://100.64.0.1:3005/lark/dustbake.git`, over
HTTP as `lark`). Pull before editing: `git -C ~/workspace/dustbake pull --ff-only`.
The web login is the Forgejo account `lark`; the API token stays at
`/run/secrets/lark-forgejo`. An ordinary change is: edit -> commit -> `git push origin master`
-> within a minute `deploy.sh` (timer) pulls it and `/api/health` names the commit.

## The QR gate and a src-change candidate (#1160, #1271)

`deploy.sh` runs the QR regression gate before merging a new `origin/master`: with
`/home/sexton/qr-regression/state.json` `gate: on`, `qr_regression.py candidate --commit NEW --old OLD`
tests the candidate in Lark's canonical harness (in her pod). FAIL or BLOCKED -> no merge, exit 4,
one report on bead `th-1er`. A BLOCKED candidate for a src change is sticky in state.json
`candidate_blocked`: stage the candidate (`deploy/build-candidate.sh <full sha>`, or
`qr_regression.py stage <sha>` which also clears the block) and the next tick deploys.

A commit that changes `src/` or `Cargo.toml` needs a candidate binary staged for exactly that
commit BEFORE the gate can test it: `/home/sexton/qr-regression/candidate/dustbake` plus
`candidate.json {commit, binary_sha256, mtime}`. z620 has no cargo, so it is built with
`deploy/build-candidate.sh <commit>` (a `node:20-bookworm` container with the lark pod's Rust
toolchain from its home volume, writes candidate/). Then on PASS the merge proceeds and, because
cargo is not on PATH, `deploy.sh` installs that same candidate binary as `runner/dustbake` (commit
and sha256 re-checked against candidate.json) — before #1271 this branch only warned and deployed
the old binary.

**Since #1351 (2026-12-26) deploy.sh stages it itself, before the gate (§ the QR gate above):**
when `src/` or `Cargo.toml` changed and no verified candidate for NEW is staged, it takes
`qr_regression.py`'s `stage.lock`, rotates an older candidate aside to `candidate.prev-<sha8>`
(never deletes one), runs `deploy/build-candidate.sh <NEW>` and verifies candidate.json against
the disk. A failed build exits 6 **without calling the gate** — no sticky `candidate_blocked` —
and the next tick retries. `qr_regression.py stage <sha>` remains the hand's one-shot (it
also stops the timer while it builds).
