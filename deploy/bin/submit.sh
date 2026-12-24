#!/bin/bash
# submit.sh FILE "DESCRIPTION" [views] [export-atlas] — POST one job to the Dustbake API (master bakes at 2048).
set -e
HOST=http://100.64.0.1:18900
file="$1"; desc="$2"; views="${3:-8}"; atlas="${4:-2048}"
tmp=$(mktemp)
python3 - "$file" "$desc" "$views" "$atlas" "$tmp" <<'PY'
import base64, json, os, sys
src, desc, views, atlas, out = sys.argv[1:6]
data = base64.b64encode(open(src, "rb").read()).decode()
with open(out, "w", encoding="utf-8") as handle:
    json.dump({"filename": os.path.basename(src), "description": desc,
               "views": int(views), "atlas": int(atlas), "data_b64": data}, handle)
PY
curl -s -X POST -H "Content-Type: application/json" -H "X-Requested-With: XMLHttpRequest" \
     -d @"$tmp" "$HOST/api/jobs"
rm -f "$tmp"
