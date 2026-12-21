#!/bin/sh
# deploy.sh — the documented deploy path for the Dustbake service (ticket #1170).
#
# The canonical repository is the private Forgejo repo lark/dustbake. This script pulls
# origin/master into the sexton-owned run root, fast-forward only (it never force-merges
# and refuses a diverged branch), restarts `dustbake-api` only when a python module under
# web/ changed, and only when no job is running or queued (a restart re-queues queued jobs
# and fails a running one). It exits 0 only when GET /api/health names the new HEAD.
#
#   deploy.sh            deploy if there is anything to deploy
#   deploy.sh --status   print heads, jobs, the service health; change nothing
set -eu

RUN=/home/sexton/dustbake-api/run
RUNS=/home/sexton/dustbake-api/var/runs
HEALTH=http://100.64.0.1:18900/api/health

cd "$RUN"
[ "$(git rev-parse --abbrev-ref HEAD)" = "master" ] || { echo "refusing: run root is not on master"; exit 2; }

jobs_state() {
  python3 - "$RUNS" <<'PY'
import glob, json, sys
runs = sys.argv[1]
st = []
for f in glob.glob(runs + "/*/status.json"):
    try:
        st.append(json.load(open(f)).get("status"))
    except Exception:
        pass
print("%d %d" % (sum(1 for s in st if s == "running"), sum(1 for s in st if s == "queued")))
PY
}

health_repo_head() {
  curl -s --max-time 3 "$HEALTH" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("repo_head") or "")
except Exception: print("")'
}

if [ "${1:-}" = "--status" ]; then
  echo "HEAD       $(git rev-parse --short=8 HEAD) $(git log -1 --format=%s)"
  echo "origin     $(git rev-parse --short=8 origin/master 2>/dev/null || echo '(unfetched)') $(git remote get-url origin)"
  echo "jobs       running/queued: $(jobs_state)"
  echo "health     $(curl -s --max-time 3 "$HEALTH" | head -c 400)"
  exit 0
fi

git fetch -q origin master
OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse origin/master)
if [ "$OLD" = "$NEW" ]; then
  echo "up to date $(git rev-parse --short=8 HEAD)"
  exit 0
fi

STATE=$(jobs_state)
if [ "$STATE" != "0 0" ]; then
  echo "deferred: a job is in flight (running queued = $STATE); origin/master $(git rev-parse --short=8 "$NEW") not merged"
  exit 2
fi

# #1160 QR regression gate (bead th-1er). DAILY REPORTING ONLY until a real passing baseline
# exists: /home/sexton/qr-regression/state.json says gate=off until qr_regression.py
# enable-gate is run on a genuine pass. When the gate is ON, the candidate commit must pass
# the deterministic QR fixture BEFORE it is merged/deployed: a failed candidate does NOT
# deploy, and qr_regression.py appends its identity + evidence to th-1er and asks Lark's
# dedicated session exactly "What about this deployment broke the test?" (diagnosis only).
QRG=/home/sexton/qr-regression
if [ -f "$QRG/qr_regression.py" ] && python3 "$QRG/qr_regression.py" gate-status >/dev/null 2>&1; then
  echo "qr gate: on — testing candidate $(git rev-parse --short=8 "$NEW") before merge"
  if python3 "$QRG/qr_regression.py" candidate --commit "$NEW" --old "$OLD"; then
    echo "qr gate: candidate passes"
  else
    echo "qr gate: candidate $(git rev-parse --short=8 "$NEW") FAILED the QR regression — NOT deploying"
    exit 4
  fi
fi

git merge --ff-only -q origin/master

# The run root executes pipeline/*.py; the repo keeps those same scripts under blender/.
# They were "identical" by convention only, and a fix sat undeployed until an agent
# spotted the stale copy (the clip_start/clip_end fix, 2026-12-14). Copy them every deploy.
# moss_one.py imports moss_depth; that helper also sat at the Dec-13 snapshot and broke
# graph(..., neg=...) on the 16-job prompt A/B, 2026-12-20 #1233. Copy moss_depth.py too.
# (tools/comfy.py is deliberately the deploy/runroot/tools snapshot, not blender/tools/comfy.py.)
if [ -d "$RUN/blender" ] && [ -d "$RUN/pipeline" ]; then
  for f in "$RUN"/blender/prep.py "$RUN"/blender/finish.py; do
    [ -f "$f" ] && cp -f "$f" "$RUN/pipeline/$(basename "$f")" || true
  done
  for f in "$RUN"/blender/build_layers.py "$RUN"/blender/moss_one.py "$RUN"/blender/make_gif.py \
           "$RUN"/blender/tools/moss_depth.py; do
    [ -f "$f" ] && cp -f "$f" "$RUN/tools/$(basename "$f")" || true
  done
fi
# The service runs runner/dustbake, which nothing rebuilt: Rust fixes (run --bin, retry
# loop, select) sat in git while the deployed binary stayed old. Rebuild when src moves.
BIN_CHANGED=$(git diff --name-only "$OLD" "$NEW" -- src Cargo.toml | head -1)
if [ -n "$BIN_CHANGED" ]; then
  if command -v cargo >/dev/null 2>&1; then
    echo "building: $BIN_CHANGED changed"
    ( cd "$RUN" && cargo build --release -q ) && cp -f "$RUN/target/release/dustbake" "$RUN/../runner/dustbake" && RESTARTED=yes
  elif python3 -c 'import hashlib,json,os,sys
cand,new=sys.argv[1],sys.argv[2]
try:
    info=json.load(open(os.path.join(cand,"candidate.json")))
    b=os.path.join(cand,"dustbake")
    ok=info.get("commit")==new and os.path.isfile(b)
    if ok and info.get("binary_sha256"):
        ok=hashlib.sha256(open(b,"rb").read()).hexdigest()==info["binary_sha256"]
    sys.exit(0 if ok else 1)
except Exception:
    sys.exit(1)' "$QRG/candidate" "$NEW"
  then
    # 2026-12-20 (#1271): cargo is not on the z620 host PATH, so a src-change commit could
    # pass the QR gate and then deploy WITHOUT its new binary. The gate already tested the
    # staged candidate for exactly this commit (QRG/candidate/{dustbake,candidate.json});
    # install that binary (commit + sha256 checked above).
    NEW8=$(echo "$NEW" | cut -c1-8)
    echo "candidate: $BIN_CHANGED changed; cargo not on PATH - installing the gate-tested candidate binary for $NEW8"
    cp -f "$QRG/candidate/dustbake" "$RUN/../runner/dustbake"
    chmod 755 "$RUN/../runner/dustbake"
    echo "candidate: installed runner/dustbake $(sha256sum "$RUN/../runner/dustbake" | cut -c1-16)"
    RESTARTED=yes
  else
    # 2026-12-15 (#1222): this branch used to be silent. src moved (92ca9c2 sheet_resolution,
    # 9240831 fitted cameras) and the runner binary stayed the 12-13 build, so every views<16
    # generation failed class B with no word from the deploy. Say it loudly instead.
    echo "WARNING: src changed ($BIN_CHANGED) but cargo is NOT on PATH - runner/dustbake was NOT rebuilt."
    echo "         /api/health .binary.sha256 names the binary actually running; build in Lark's pod"
    echo "         (workspace/dustbake target/release/dustbake) and install it before trusting a bake." >&2
  fi
fi
CHANGED=$(git diff --name-only "$OLD" "$NEW" -- 'web/*.py' | head -1)

if [ -n "$CHANGED" ] || [ "${RESTARTED:-no}" = "yes" ]; then
  sudo -n systemctl restart dustbake-api
  RESTARTED=yes
else
  RESTARTED=no
fi

i=0
RH=""
while [ "$i" -lt 20 ]; do
  sleep 1
  RH=$(health_repo_head)
  [ "$RH" = "$(git rev-parse --short=8 HEAD)" ] && break
  i=$((i + 1))
done

SHORT=$(git rev-parse --short=8 HEAD)
echo "deployed $(echo "$OLD" | cut -c1-8) -> $SHORT  ($(git log -1 --format=%s))"
echo "restart=$RESTARTED  web/*.py changed: ${CHANGED:-none}"
echo "health repo_head=$RH"
[ "$RH" = "$SHORT" ] || { echo "FAIL: /api/health repo_head does not name HEAD"; exit 3; }
exit 0
