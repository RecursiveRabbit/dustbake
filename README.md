# dustbake

<img src="docs/img/chair-spin.gif" width="360" alt="A chair baked by this pipeline, spinning">

A chair from `blender/`, baked and spun: sixteen labelled depth views, one image model, and the
pixels projected back onto the mesh's own UVs.

See **PIPELINE.md** for the formal process, invariants and tests.

**Generator:** the MOSS path is being replaced by Qwen-Image 2.1 +
Fun-ControlNet-Union. The graph, layered plan runner and bake hand-off live in
`generators/`; the model install is Taiga #1094. `generators/README.md` has the
plan format and the bench gates. The legacy single-sheet `bake` path is unchanged.


Two things live here:

- **`src/`** — the Rust pipeline being built: `.sculta` + one sentence -> depth views ->
  MOSS -> baked albedo atlas -> GLB. Fast (views 0.4 s, bake ~4 s) and **not yet
  trustworthy**: texture correspondence is broken (see `NOTES.md`).
- **`blender/` + `docs/PROCESS-blender.md`** — the Blender pipeline that **does** work
  today and produced the hauler and chair assets: 16 golden-angle depth views, MOSS
  texture, per-texel median bake, PS1 dither. Every invariant in the doc was paid for
  with a debugging cycle.

Read `NOTES.md` first for what is measured and what is known-broken.

## The one rule
Bake, render and export must share one unwrap. Three of tonight's failures were that.

---

## Current state (2026-12-11)

Two defects dominated this project and both are fixed; the evidence for each is a
test that fails loudly if it regresses.

1. **Atlas export had V inverted** (`at[(atlas-1-y)*atlas+x]`). Fixed in `3f62559`.
   Caught by the **marker cube**: six UV cells, stripes 1-6 for identity and a
   corner square for orientation. Control vs rebuilt must read 1..6 with the
   corner in the same place. Before the fix it read 4,5,6,1,2,3.
2. **Camera elevations were wrong**: `bake` used `golden(n, 0, elev)` while sheets
   are generated over the full range. Now `--elev lo,hi` / `DUSTBAKE_ELEV`, and
   `views` and `bake` share one `angle_list()` so labels, cameras and sampling
   cannot disagree (they did: labels said +7 for a view rendered at -70).

### The one-pass command

    dustbake run model.glb out/ --desc "a worn office chair" --views 16 --atlas 1024

Runs: model -> 16 labelled depth views + `cams.json` -> MOSS (ComfyUI) -> bake.
The camera manifest is written by `views` and consumed by `bake`, so the framing
that made the sheet is the framing used to sample it. A `.sculta` argument
compiles through `npx @sculta/cli render --scene -o` first; a `.glb` argument is
copied instead. `OUT` is positional — there is no `--out` flag.

Environment knobs used by both stages: `DUSTBAKE_ELEV=lo,hi`, `DUSTBAKE_PAD`
(ortho padding, 1.08 default), `DUSTBAKE_MANIFEST` (calibrated cameras),
`DUSTBAKE_SAMPLES`/`DUSTBAKE_CAMS` (diagnostics), `DUSTBAKE_OLDELEV` and
`DUSTBAKE_FLIPEXPORT` (reproduce the pre-fix behaviour for the artistic ablation).

### Fitted cameras across scales (issue #1 / failure class A)

Every camera made by `views`/`run` is fitted to the object's own robust bbox:
the bbox corners are projected into each camera's right/up axes and the ortho
span is set so the object fills the frame with a declared margin
(`DUSTBAKE_PAD`, default 1.20). There is no absolute distance or clip plane in
the fit; `finish.py` derives camera distance and `clip_start`/`clip_end` from
the same bbox, so a 0.1 m mug and a 10^6 m planet take the same path.

The default per-camera aspect policy is `side 2:1, front/back 1:1, near-cubic
1:1`. It is applied to per-view evidence under `depth_views/` (and to the
finish stills); the contact sheet stays a uniform square grid so the MOSS/bake
panel contract is unchanged. `run.json` records `fit` (bbox, raw_bbox, margin,
policy, camera transforms), `evidence` (each fitted evidence view), and
`finish` (bbox, fit and clip for the four stills), so the framing is auditable
rather than implicit. Knobs: `DUSTBAKE_PAD` (margin), `DUSTBAKE_ASPECT_POLICY=off`
(force square evidence), `FINISH_MARGIN`, `FINISH_ASPECT_POLICY=off`.

`cargo test --release` covers scale invariance from 0.1 m to 10^6 m, the
10–90 % frame-fill band, the aspect policy, rectangular depth renders, and an
object far from the origin.

### Tests

    dustbake selftest                      # quadrants + noise correspondence
    dustbake views ... --labels            # sheet; DUSTBAKE_CAMS writes the manifest
    dustbake bake ...                      # prints conserved telemetry + coverage
    dustbake check ...                     # per-view IoU/corr against a sheet

`check` compares at the baker's scale and does not apply the sheet framing, so
its IoU is not a correspondence measure for production sheets; use the marker
cube for that.

### Measurement lessons that cost the most time

- A metric that cannot reach 1.0 is not measuring what you think (IoU counted the
  intersection twice in the union: a perfect match scored 0.5).
- Lit renders make correlation measure the lamp: an unlit emission pass gave 0.135
  where the lit pass gave 0.93.
- Masks that include label text or backdrop invert every conclusion. Two rounds of
  "correspondence is broken" were masks full of panel labels.

## Deploy and GitHub mirror

`master` is live at all times: `lark/dustbake` on Forgejo is canonical, and the
`dustbake-deploy.timer` (z620, every minute) fast-forwards the run root to
`origin/master`, runs the QR regression gate on a staged binary when `src/` or
`Cargo.toml` changed, installs that binary, restarts `dustbake-api` when needed,
and verifies `GET /api/health .repo_head` names the new HEAD. The same script
force-pushes nothing: it fast-forwards `master` to the GitHub mirror
`https://github.com/RecursiveRabbit/dustbake` and retries on the next tick if a push
was missed. `DEPLOY_FORCE=yes` is the timer default so a merge lands even while a job
is in flight — a running job is requeued and restarted on boot (#1286).

A `src/` or `Cargo.toml` merge needs the QR gate's candidate binary for that commit
staged before the gate can test it; since #1351 the deploy tick stages it itself
(`deploy/build-candidate.sh <full-40-char-sha>` under `stage.lock`) before asking the
gate. A hand can also stage with `deploy/build-candidate.sh <sha>` or
`qr_regression.py stage <sha>`. Web- and docs-only merges deploy without a candidate.
After every merge verify three equal heads: Forgejo master, GitHub master
(`git ls-remote https://github.com/RecursiveRabbit/dustbake.git refs/heads/master`),
and live `/api/health .repo_head` (#1351).

## License

Hippocratic License 3.0 — see `LICENSE`. This is house work: the licence says plainly
what the software may and may not be used for, and that condition travels with every copy.

## Tracking

Open correspondence work (boundary sampling, UV poles, unknown-region fallback) is issue #4 on the Forgejo repo. The API token now carries issue scopes, so issues can be read and filed from this pod.
