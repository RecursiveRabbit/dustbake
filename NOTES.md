> **SUPERSEDED 2026-12-11.** The colour-correspondence failures recorded below were fixed: atlas
> row flip `3f62559`, elevation range `f0e6389`. Read `README.md` and `PIPELINE.md` for the
> current pipeline. This file is the first-push record.

# dustbake — state at first push (2026-12-10)

Sculta source + one sentence -> depth views -> MOSS -> baked atlas -> GLB.

## Working, measured
- `views`: 9 orthographic depth tiles (ring + top-down), labelled, 0.4 s.
- `bake`: per-texel projection, z-buffered, median/min/best vote. 352 k texels, ~4 s.
- `check`: renders the textured mesh from the same cameras and reports per-view
  silhouette IoU, luminance correlation, mean abs diff; writes report + compare.png;
  exits non-zero when it fails.
- UV packing: sculta unwraps each part into its own 0..1 chart; `pack_uvs()` gives each
  part a slot, otherwise every part overlaps (2.83 M texels in a 1.05 M atlas).

## Known broken
- **Correspondence.** A random-colour sheet bakes and renders back at correlation 0.166
  (should be ~1.0). Not the vote (all modes identical), not registration (identity the
  same), not a V flip, not a mirror. Points at `texels()`: the UV -> 3D table.
- `export` does not embed the atlas yet.
- `run` orchestrates nothing yet (spawns sculta, then stops).

## Lesson
Gradients and mean values survive a broken warp. Only per-pixel unique colour exposes it.
The four-assertion unit test (`dustbake selftest`) is the right first test; its current
expectations assume UV u maps to sheet x, which the top-down camera mirrors.

## 2026-12-10 (second pass, after a code review)
Fixed and measured:
- `check.rs`: union counted intersection pixels twice, so a perfect match scored 0.5 and the
  0.90 gate was unreachable. IoU on the noise test went 0.468 -> **0.881**.
- `bake.rs`: painted state is now a mask, not "colour == black" (black materials survive).
- `bake.rs`: depth test uses the depth-frame uv; registration only remaps the sheet lookup.

Still open: correspondence. On a random-colour sheet the render correlates 0.17 with the
sheet while IoU is 0.88 — the shape lands, the colours inside it do not. Circle-shaped tests
cannot see a mirror, which is why IoU stayed healthy while correlation died.

Next suspects, in order: the UV<->vertex pairing in `texels()`, then the sampler's v
convention (load flip and render flip currently cancel, which hides which one is wrong).
