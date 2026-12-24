#!/bin/sh
# build-candidate.sh <commit> — build and stage the QR-gate candidate binary for a commit
# whose src/ or Cargo.toml changed (#1271).
#
# The QR gate (qr_regression.py candidate, called by deploy/deploy.sh before the merge)
# needs, for a src-change commit, a candidate binary BEFORE the gate check:
#     /home/sexton/qr-regression/candidate/dustbake
#     /home/sexton/qr-regression/candidate/candidate.json   {commit, binary_sha256, mtime}
# The z620 host has no cargo. This script builds the candidate for one commit:
#   git archive <commit> -> /mnt/storage/lark-bulk/cand-build-<12> -> cargo build --release
#   in a build container that has a linker (node:20-bookworm) using the Rust toolchain from
#   the lark pod's home volume (.cargo/.rustup) -> stages candidate/dustbake + candidate.json.
# Then the deploy timer runs the gate on that candidate; on PASS deploy.sh merges and
# installs the very same binary as runner/dustbake (candidate commit + sha256 re-checked).
#
#   deploy/build-candidate.sh <commit>
set -eu
COMMIT=${1:?usage: build-candidate.sh <commit>}
RUN=${RUN:-/home/sexton/dustbake-api/run}
# #1287 (2026-12-22, dova): a SHORT hash here left candidate.json naming the short form while
# the gate compares the full 40-char sha — the gate then reported BLOCKED "no candidate
# binary" for a binary that was sitting right there (measured 18:23:54 on 8c399e68).
# Normalise to the full commit sha; again after the fetch below, in case it was not local yet.
COMMIT=$(git -C "$RUN" rev-parse --verify --quiet "${COMMIT}^{commit}" 2>/dev/null || echo "$COMMIT")
Q=/home/sexton/qr-regression
LH=/home/sexton/.local/share/containers/storage/volumes/lark-home/_data
WORK=/mnt/storage/lark-bulk/cand-build-$(echo "$COMMIT" | cut -c1-12)
BUILD_IMAGE=${BUILD_IMAGE:-docker.io/library/node:20-bookworm}

if [ -f "$Q/candidate/candidate.json" ]; then
  HAVE=$(python3 -c 'import json;print(json.load(open("'"$Q"'/candidate/candidate.json")).get("commit",""))')
  if [ "$HAVE" != "$COMMIT" ]; then
    echo "refusing: $Q/candidate already holds a candidate for $HAVE; clear it first" >&2
    exit 2
  fi
fi

git -C "$RUN" cat-file -e "$COMMIT^{commit}" 2>/dev/null || git -C "$RUN" fetch -q origin "$COMMIT"
COMMIT=$(git -C "$RUN" rev-parse --verify "${COMMIT}^{commit}")   # #1287: full sha, or stop here
WORK=/mnt/storage/lark-bulk/cand-build-$(echo "$COMMIT" | cut -c1-12)
rm -rf "$WORK"
mkdir -p "$WORK"
git -C "$RUN" archive "$COMMIT" | tar -x -C "$WORK"
echo "build: $COMMIT in $BUILD_IMAGE, $(du -sh "$WORK" | cut -f1) of source, cargo from $LH"
podman run --rm \
  -v "$WORK:/src" -v "$LH/.cargo:/root/.cargo" -v "$LH/.rustup:/root/.rustup" -w /src \
  -e PATH=/root/.cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  "$BUILD_IMAGE" bash -c 'set -o pipefail; cargo build --release 2>&1 | tail -3'
mkdir -p "$Q/candidate"
cp -f "$WORK/target/release/dustbake" "$Q/candidate/dustbake"
chmod 755 "$Q/candidate/dustbake"
python3 - "$COMMIT" "$Q/candidate" <<'PY'
import hashlib, json, os, sys
from datetime import datetime, timezone, timedelta
commit, cand = sys.argv[1], sys.argv[2]
b = os.path.join(cand, "dustbake")
h = hashlib.sha256(open(b, "rb").read()).hexdigest()
st = os.stat(b)
info = {"commit": commit, "binary_sha256": h,
        "mtime": datetime.fromtimestamp(st.st_mtime, timezone(timedelta(hours=-5))).isoformat(timespec="seconds")}
open(os.path.join(cand, "candidate.json"), "w").write(json.dumps(info, indent=2) + "\n")
print("staged", commit[:8], h[:16], st.st_size)
PY
echo "next: the deploy timer (or deploy.sh) runs the QR gate on $COMMIT; on PASS it installs this binary"
