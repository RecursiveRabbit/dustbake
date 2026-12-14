#!/usr/bin/env bash
# run-asset.sh <model.glb> <outdir> "<description>" [views] [atlas]
# One command from model to textured asset. Checks the toolchain first and fails loudly.
set -euo pipefail
MODEL="${1:?usage: run-asset.sh <model.glb> <outdir> \"<description>\" [views] [atlas]}"
OUT="${2:?missing output directory}"
DESC="${3:?missing description}"
VIEWS="${4:-16}"
ATLAS="${5:-1024}"
COMFY="${COMFY_HOST:-http://10.0.0.72:8188}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BIN="$ROOT/dustbake/target/release/dustbake"

[ -x "$BIN" ] || { echo "no binary: cd dustbake && cargo build --release"; exit 1; }
"$BIN" selftest >/tmp/selftest.$$ 2>&1 || { echo "selftest FAILED — do not trust the build"; cat /tmp/selftest.$$; exit 1; }
code=$(curl -s -o /dev/null -w '%{http_code}' "$COMFY/" || true)
[ "$code" = "200" ] || { echo "MOSS host $COMFY returned $code — is ComfyUI up?"; exit 1; }

echo "model:       $MODEL"
echo "output:      $OUT"
echo "views/atlas: $VIEWS / $ATLAS"
DUSTBAKE_ELEV=-90,90 "$BIN" run "$MODEL" "$OUT" --desc "$DESC" --views "$VIEWS" --atlas "$ATLAS" --comfy "$COMFY"

echo
echo "done. Look at:"
for f in depth.png moss.png atlas.png atlas_observability.png model_textured.glb view_045.png spin.gif; do
  [ -e "$OUT/$f" ] && echo "  $OUT/$f"
done
echo
echo "Now open view_045.png and atlas_observability.png, side by side. Dark areas are guesses."
