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

    dustbake run model.glb --desc "a worn office chair" --out out/ --views 16 --atlas 1024

Runs: model -> 16 labelled depth views + `cams.json` -> MOSS (ComfyUI) -> bake.
The camera manifest is written by `views` and consumed by `bake`, so the framing
that made the sheet is the framing used to sample it. `--sculta file.sculta`
compiles through `npx @sculta/cli render --scene` first; a `.glb` argument is
copied instead.

Environment knobs used by both stages: `DUSTBAKE_ELEV=lo,hi`, `DUSTBAKE_PAD`
(ortho padding, 1.08 default), `DUSTBAKE_MANIFEST` (calibrated cameras),
`DUSTBAKE_SAMPLES`/`DUSTBAKE_CAMS` (diagnostics), `DUSTBAKE_OLDELEV` and
`DUSTBAKE_FLIPEXPORT` (reproduce the pre-fix behaviour for the artistic ablation).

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

## License

Hippocratic License 3.0 (core) — see `LICENSE`. This is house work: the licence says plainly
what the software may and may not be used for, and that condition travels with every copy.

## Tracking

Open correspondence work (boundary sampling, UV poles, unknown-region fallback) is issue #4 on the Forgejo repo. The API token now carries issue scopes, so issues can be read and filed from this pod.
