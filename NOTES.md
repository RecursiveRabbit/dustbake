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
