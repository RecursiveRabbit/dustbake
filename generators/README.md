# Qwen-Image 2.1 layered generator

This directory is the MOSS replacement path. It builds a ComfyUI API graph for
**Qwen-Image 2.1 + optional Fun-ControlNet-Union**, runs it per pass, and hands the
result to `dustbake bake-groups`.

Status: **wired and schema-checked, not yet run against the weights.** The install
ticket is Taiga **#1094** (project `the-house`). Until it lands, every graph here
validates against `/object_info` but the sampler has no Qwen-Image 2.1 UNET or
union patch to load.

## Files

| file | role |
|---|---|
| `qwen21.py` | graph builder + one-shot CLI; optional depth, 0–16 refs, latent choice |
| `run_plan.py` | capture → hero → 3/4 → fill orchestration, references and bake |
| `plans/chair_layered.json` | worked example: 1 MP hero, 4×(768²) 3/4, 16×(512²) fill |
| `bench.py` | per-pass pose, key and palette scores against the depth sheets |

## The graph

```
UNETLoader(qwen-image-2.1) ─┐
ModelPatchLoader(fun-union) ─┼─ QwenImageDiffsynthControlnet(model, patch, vae, depth, strength)
VAELoader(qwen_image_vae) ──┘              │
CLIPLoader(qwen3vl_4b, qwen_image) ─ TextEncodeQwenImage21(prompt, negative,
                                        resolution, images.image_1..16, vae)
                                        └─ positive, negative, latent
QwenImage21Cache(patched model) ─ KSampler(latent) ─ VAEDecode ─ SaveImage
```

- **Depth is optional.** Without `--depth` there is no `ModelPatchLoader`, no
  `QwenImageDiffsynthControlnet`; the model runs from text (and refs).
- **All 16 reference slots are optional.** They are wired as
  `images.image_1` … `images.image_16` on `TextEncodeQwenImage21`; zero references
  uses the node's empty autogrow form (`"images": []`).
- **The latent is used.** `TextEncodeQwenImage21` returns a third output, a
  `LATENT`. `--latent auto` (default) uses it when the target is square and
  `resolution == width`; otherwise it falls back to `EmptyLatentImage` for
  arbitrary aspect ratios. `--latent text` forces the encoder latent;
  `--latent empty` forces the empty one. The latent is the compressed tensor the
  sampler denoises — the text encoder can produce it already sized and seeded
  with the reference set, instead of starting from noise at a separate size.
- **ControlNet is configured** with `strength`, `start_percent`, `end_percent`.
  Default 0.75 / 0.0 / 1.0; the bench should sweep 0.5–0.85.

Model filenames are flags, not constants:

```
--unet qwen_image_2.1_fp8_scaled.safetensors
--clip qwen3vl_4b_fp8_scaled.safetensors
--vae  qwen_image_vae.safetensors
--patch qwen_image_2.1_fun_controlnet_union.safetensors
```

## One image

```bash
python3 generators/qwen21.py \
  --depth out/chair/hero_depth.png \
  --ref out/chair/style_board.png \
  --prompt "worn red leather, brass rivets, matte hand-painted finish" \
  --width 1024 --height 1024 \
  --out out/chair/hero_paint.png
```

`--print-graph` prints the API graph; `--validate` checks every class and required
input against the running server. Both work without the weights.

`run_plan.py --mock` copies each depth sheet to its paint path instead of calling
ComfyUI. It tests capture, references, file names and `bake-groups` end to end
without a model; it is not an art result.

## A layered plan

```bash
python3 generators/run_plan.py \
  --plan generators/plans/chair_layered.json \
  --out out/chair_layered \
  --capture --bake --atlas 2048
```

The plan is shared by capture and generation:

```json
{
  "model": "renders/final/chair_red/chair.glb",
  "prompt": "worn red leather, brass rivets...",
  "passes": [
    {"name": "hero", "cols": 1, "rows": 1, "tile": 1024,
     "views": [{"id": "hero", "az": 0, "el": 15}], "refs": []},
    {"name": "three_quarter", "cols": 2, "rows": 2, "tile": 768,
     "views": [{"id": "q045", "az": 45, "el": 20}, "..."], "refs": ["hero"]},
    {"name": "fill", "cols": 4, "rows": 4, "tile": 512,
     "views": ["...16 views..."], "refs": ["hero", "three_quarter"]}
  ]
}
```

- `tile` is pixels per view; the pass image is `cols*tile × rows*tile`.
  `0.25 MP` per view is `tile: 512`; `0.5 MP` is about `tile: 704–768`;
  `1 MP` is `tile: 1024`.
- `refs` are earlier pass names; `run_plan.py` resolves them to
  `<name>_paint.png`. The hero is the 3/4 pass's reference; hero + 3/4 are the
  fill pass's references.
- `views` carry `az`, `el`, optional `pad` (default 1.08) and optional absolute
  `scale`. They do **not** need the same distance, aspect or coverage. The
  camera is recorded in `groups.json`.
- `labels: true` (per pass or plan) sends `_depth_labels.png` as the control
  image. Default is the clean `_depth.png`: with an explicit ControlNet the old
  white label text is geometry the model can paint. Use labels only if the model
  needs them to disambiguate the grid.
- Per-pass overrides: `prompt`, `negative`, `seed`, `steps`, `cfg`,
  `control_strength`, `control`, `latent`, `label_strip`.

## The camera contract

`dustbake capture model.glb plan.json out/` writes, per pass:

- `<pass>_depth.png` — the control sheet (grid of normalised depth tiles)
- `<pass>_depth_labels.png` — the same with view ids stamped
- `groups.json` — per pass: `cols`, `rows`, `tile`, and every view's
  `pos/right/up/fwd/scale`

`dustbake bake-groups model.glb out/groups.json atlas.png` reads that manifest,
defaults each pass's paint to `<pass>_paint.png`, re-renders the depth buffers
from the recorded cameras, and votes across **all** views in **all** passes.
Different passes may have different sheet sizes, tile sizes and camera distances;
the baker only needs the UVs and the cameras.

The single-sheet `dustbake bake` path is unchanged and still byte-identical on the
container regression (2048², 16 views, median).

## Bench before retiring MOSS

Generate the three frozen sheets (`renders/final/chair_red`, `out/miner5`,
`out/container`) and score:

| gate | MOSS baseline |
|---|---|
| per-panel silhouette IoU vs depth | 0.937–0.975 on compliant sheets |
| border-key compliance | ~100% of panel border within tolerance |
| cross-panel palette spread | no worse than MOSS |
| grid/text artefacts | none; QR is expected to be redrawn |
| bake direct coverage | within 1–2 points of MOSS at the same atlas |
| time at 2048² | ≤ ~100 s (MOSS) |
| visual | operator sign-off |

Known unknowns, in order: the union patch's control-type selection (`ModelPatchLoader`
takes no type; `SetUnionControlNetType` only accepts `CONTROL_NET`), 2048² VRAM
and speed on a 24 GB card, and whether a union ControlNet trained on single-object
depth maps generalises to a 16-panel contact sheet. If the sheet pass fails, the
fallback is four row-strips of four panels with a shared reference; do not fall
back to per-panel generation without a shared reference, or the cells drift the
way SDXL did.


## First real run — chair, 2026-12-11

Models: `qwen_image_2.1_int8_convrot`, `qwen3vl_8b_int8_convrot`,
`qwen_image_2.1_vae_bf16`, `qwen_image_2.1_fun_controlnet_union_int8_convrot`.

Plan: hero 1024² pad 1.6; 3/4 4×768² with hero as reference; fill 16×512² with
hero + 3/4. Control strength 1.5 for all three (the hero was regenerated at 1.8
only in the sweep; the plan now uses 1.8 for the hero).

| pass | size | time | raw IoU | bbox IoU | key | border std |
|---|---|---|---|---|---|---|
| hero | 1024² | 22.5 s | 0.832 | 0.442 | dark green | 1.6 |
| three_quarter | 1536² | 144.4 s | 0.901 | 0.866 | white | 1.7 |
| fill | 2048² | 586.7 s | 0.855 | 0.815 | white | 1.6 |

Bake: 57.9% direct coverage at atlas 2048, 21 views, median vote.

What the run says:

- **The model works and the layered hand-off works.** Each pass keeps its own
  camera and the bake consumes all 21 views.
- **The hero at strength 1.5 widened the chair**: bbox IoU 0.44, raw 0.83. At 1.8
  the bbox matches (0.82) at 1024². The reference passes at 1.5 are the best of
  the sweep; the design stays coherent across panels.
- **The exact `#00B140` key is not stable once references are present**: the hero
  is dark green, the 3/4 and fill passes are white. Both are flat and uniform
  (border std ~1.6), and `auto_mask` keys the dominant border colour, so the bake
  is fine; the bench gate should be "uniform border", not "exact green".
- **2048² is the bottleneck**: ~10 minutes for the fill pass versus 22 s at 1024².
  If iteration speed matters, use `tile: 384` for the fill (1536², ~0.15 MP per
  view) or keep 2048² for the final bake. The first pass at 1 MP is cheap.
- `bench.py` reproduces these numbers and writes `bench.json`.

`--mock` still tests capture → refs → bake without the model. The legacy
single-sheet `bake` remains byte-identical on the container regression.
