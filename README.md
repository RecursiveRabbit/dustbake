# dustbake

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
