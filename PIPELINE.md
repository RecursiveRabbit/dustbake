# Dustbake — the pipeline, formalised

Status: 2026-12-11. Verified end to end on sculta models and MOSS sheets.

## What it does

    model  ──▶ 16 labelled depth views + cams.json ──▶ MOSS (ComfyUI) ──▶ bake ──▶ atlas

One command:

    dustbake run model.glb out/ --desc "a worn red gaming chair" --views 16 --atlas 2048

A `.sculta` argument compiles first (`npx @sculta/cli render --scene -o`); a `.glb`
argument is copied. `OUT` is positional — there is no `--out` flag. Everything downstream reads the same manifest the renderer wrote.

### Master bake and export resolution (th-bn4)

The bake **master is always 2048×2048**: `texels`, projection, the coherent vote,
fill and fallback all run at 2048, sampling the MOSS sheet at its own resolution
without shrinking it first. `atlas.png` and the diagnostic maps (`_observability`,
`_counts`, `_coverage`, `_fallback`, `_smear`) are written at 2048.

`--atlas N` on `run` is the **export/embed resolution**, never a bake size. When
`N < 2048`, `bake --export-atlas N` writes `atlas_<N>.png` (e.g. `atlas_512.png`,
`atlas_1024.png`) beside the master using an sRGB-aware area (box) filter in linear
light — never a second bake. `model_textured.glb` embeds the 2048 master unless
`DUSTBAKE_TEXTURE_CAP=N` caps the embedded texture (the exported copy is written
even if you did not ask for it). `run.json` records `bake_atlas: 2048`,
`output_atlas: N` and `embed_atlas`; the job status carries `bake_atlas` and
`output_atlas`. Pixel-distance defaults in bake (blend edge width, fallback radius)
are expressed in 512-texel UV units and scale with the atlas, so a 2048 master
downsampled to 512 keeps the same edge blend as a direct 512 bake.

### Smear detection (th-yih, job 3cd45ca5d6b9)

Fill propagates one texel per wavefront step inside a coplanar face group, so a
texel's fill distance from the nearest observed texel on its own face is how far
the texture was smeared (0 = observed, `u16::MAX` = fallback). The bake runs a BFS
over `inside`/`group_of` from the direct texels and reports every face texel filled
more than `SMEAR_PX_512 = 4` 512-UV pixels away (16 texels at the 2048 master):

- log: `smear: [WARNING] N of M face texels (x.xx%) sit >16 px from any observation
  on their face; max D px; worst g<id> f.f% / Dpx, ...` (WARNING when >0.5%).
- `atlas_smear.png`: grayscale fill-distance map (black = observed, ramp 1..64 px,
  white = fallback) beside `atlas_smear.json` (`far`, `far_fraction`, `max_dist_px`,
  `worst`) — `run.json.smear` carries the same JSON. Both are listed in
  `web/dustbake_dashboard.py` `OUTPUT_NAMES`.
- On the rejected 13-view lamp job this flagged 27,590 texels (1.21%), max 80 px
  (g42 56.6% fill / 80 px, g30 72.2% / 58 px, g97 83.4% / 37 px): the faces above
  the shade had only partial owners and the rest was propagated across the face.

## Invariants

These were each discovered by breaking them. A change that violates one is a bug.

1. **One UV space.** The atlas is written in the mesh's UV space, unchanged. The baker
   must not repack or rescale UVs on load; a renderer that re-unwraps will apply the
   texture to a different layout. (`DUSTBAKE_PACK=1` exists only when exporting a GLB
   with repacked UVs.)
2. **V is not flipped on export.** Atlas row `y` is UV `v`, written directly. The
   earlier `at[(h-1-y)*w+x]` inverted V for every texel and scrambled every bake.
3. **Cameras travel with the sheet.** `views` writes `cams.json` (position, right, up,
   forward, ortho scale per panel); `bake` consumes it. Angles and framing are never
   re-derived from command-line arguments on the other side.
4. **Camera labels are generated from the camera list**, not a parallel default. The
   `run` sheet itself is rendered unlabeled; the camera AZ/EL labels travel as the
   caption of one `CreateBoundingBoxes` box per panel in the MOSS layout prompt
   (`MOSSImageLayoutPrompt`), computed from `cams.json` (`moss_one.build_camera_boxes`).
   A preview with labels is still one `views --labels` away; a MOSS sheet whose text
   disagrees with the cameras is worse than one without baked-in text.
4b. **Depth is normalised over the camera's full-mesh span, not the visible pixels.**
   Background is 0.0; normalising each view by its visible min/max maps the view's
   farthest *visible* surface to 0 too, indistinguishable from background. In the
   side-on chair views the recessed pedestal is the farthest visible surface, so the
   stand vanished from the depth sheet. `views::z_range` uses all mesh vertices; the
   near end is 1.0 and background stays 0 (test `depth_range_keeps_far_visible_surfaces_off_background`).

5. **Background is decided by a connected test**, not a colour threshold: dominant
   border colour per panel, flood-filled inward, eroded 2 px. A green object on a green
   field keeps its paint because paint is not reachable from the border.

   This looks optimisable and is not. A chromatic test against the measured border
   colour costs O(n) instead of a flood fill, and on a sample of five assets it rejects
   exactly the same samples. It is still wrong: green is a legal object colour — green
   buttons, green panels, painted trim — and proximity to the field colour cannot tell
   "field" from "painted green surface". The connected version costs ~0 wall clock at
   production size (fixed per view, while the sampler scales with texels), so there is
   nothing to win and a whole class of objects to lose.

6. **Everyone renders the mesh the baker used.** If `prep` re-unwraps, the depth
   views, the bake and every still must load that same prepared mesh. A renderer
   holding the original applies the atlas to a different UV layout, which presents as
   a texture with no relation to the model — while the atlas itself is correct. Show
   textures with `view_transform='Standard'`: AgX desaturates vivid albedo toward grey
   and reads as a bake fault.

7. **Face winding must point outward.** The planner and the bake derive facing from
   triangle winding (geometric normal); a mesh whose box walls are wound inward makes
   every outer face look back-facing: the planner sees ~1% of its samples, picks 3–5
   cameras and cert≈0.01, and the bake paints <1% of texels (everything else smear /
   fallback) — the 2026-12-25 waystation batch (14/20 command_tower parts, 50/53 dock
   parts, 4/5 freight_pod parts fully inverted; old assets 90% outward). Two layers
   repair it: `blender/prep.py` calls `bmesh.ops.recalc_face_normals` after welding,
   and Rust `geom::orient_outward` (run inside `geom::load_report`) welds each mesh's
   positions, flips any connected component whose area-weighted `(centroid − centre)·normal`
   sum is strongly negative (open sheets sum ≈0 and are left alone), and flips
   vertex normals with the winding. `run.json.orientation` records both loads:
   top-level `{components, flipped}` (and `source.{path,components,flipped}`) are the
   **source** `model.glb` repair count, while `mesh.{path,components,flipped}` is the
   post-prep `model_uv.glb` guard load (prep.py already recalculated, so normally 0).
   The run log prints both `source F/C` and `mesh load F/C`. Measured on
   command_tower: seen 3,195 → 109,499 samples, group targets 0/1 → 20/22, cert
   0.008 → 0.456; freight_tug 8,908 → 190,878, cert 0.028 → 0.534; freight_pod_01
   1,364 → 190,660, cert 0.003 → 0.573.

8. **Bounds vote per welded component, never per vertex (th-p9a).** `geom::robust_bounds`
   / `finish.py` cluster one AABB per welded connected component and trim only a
   far outlier cluster; overlapping/adjacent parts keep the raw union. A dense 1396-vertex
   "authority lettering" mesh on a 96-vertex freight pod was 78% of vertices and 0.2% of
   area, so the old median+8·md rule collapsed the frame onto the lettering (0.58 m of a
   2.21 m pod; pods 00–04 and partly freight_tug 2.55 of 5.47 m went out of frame /
   zoomed onto the end plate). `run.json.fit.raw_bbox` vs `fit.bbox` and
   `finish.raw_bbox` show the ratio; master #66/#67 keeps 2.163 m on the pods and 5.375 m
   on the tug (ratio 1.00 across the batch).

## Vote modes

| mode | rule | character |
|---|---|---|
| `wmedian` (**default**) | median weighted by projected polygon area (\|cos θ\|) | same robustness as median, but the view that resolved the polygon most densely decides; +10-15 % local detail measured on three assets, and confirmed by eye: "edge detailing is much nicer, the surface has depth that's lacking, small detail is surviving" (dish and jukebox) |
| `blend` (**used by `run`**) | resolution- and cosine-weighted average near a face boundary, fading over `DUSTBAKE_BLEND_R` (default 6) texels to the one-camera `coherent` colour in the interior of each coplanar face group; owner-missed texels take the same weighted vote of cameras that see them | keeps coherent's crisp face interior and weighted's soft edge blend: snail gallery rails 0.42% yellow vs 1.52% coherent / 0.31% weighted, spiral continuous (2026-12-22). Votes are weighted by projected density `(cell_w/scale)²·cos` (same term as the coherent owner score) so an 80×96 backup panel (~1% of a hero's weight) cannot tint the plate as it did on job 3cd45ca5d6b9 |
| `coherent` | one camera per coplanar face group, picked by visible weight × coverage; **face occlusion check** (th-4vj/th-yih): when a camera in the plan sees every interior texel of the group (within 1% miss tolerance for bolts/attached parts) and its MOSS panel actually supplied ≥half the face, partially-occluded cameras are discarded on that face and only the whole-face camera(s) may own or vote; when no usable whole-face camera exists in the plan, the best partial owner is kept (not wiped to fallback: attached parts leave the shade ceiling / wall plate with no whole-face view). Texels the owner cannot see propagate within the group or take the density-weighted votes above | stops per-texel view switching mid-face and stops a partial view's shadow being propagated over the hidden part of a face. Tested on knob.sculta (th-vtt): block strip [161,127,51]→[125,90,23] matching the neighbouring half [120,82,15]; chair/ship atlas means within 1 level of wmedian; monolith shadows 18b3d98c8ae8 (th-4vj) |
| `median` | per-channel median across views | suppresses inconsistent highlights, produces the "weathering"; softens fine detail |
| `best` | first accepted sample | sharper, one camera's opinion everywhere |
| `min` | darkest sample per channel | mutted, suppresses specular hard |
| `weighted` | weighted mean, weights from `DUSTBAKE_CAM_WEIGHTS` | operator-controlled blend; a camera can be made to win |
| `headon` | the most face-on camera wins the texel outright | sharpest; kills emergent variation |

`--region-best x0,x1,y0,y1,z0,z1` makes texels inside a world box use `headon`
(or `best`) while everything else keeps the chosen vote. This is how a logo or a
decal stays legible without making the whole object look mechanically sharp.

## Layers for hand editing

    DUSTBAKE_ONLY_CAM=i dustbake bake ... --vote best   # one camera wins every vote

Baking once per camera and stacking the results (consensus at the bottom, then each
camera) gives a document where erasing a layer reveals another complete image. Write
it as OpenRaster (`.ora`) — a zip with `mimetype` (stored, first), `stack.xml`,
`data/layerNN.png`, `mergedimage.png`, `Thumbnails/thumbnail.png`. Krita opens it and
saves `.kra`. Layers must be **full images** (no alpha masks) or erasing reveals holes.

## Layered document (hand repair)

Every run also writes `out/<name>/layers.ora`, an **OpenRaster** document (Krita opens
it; save as `.kra` if preferred). It holds n+1 layers:

- bottom: `consensus (median)`
- above: one layer per camera, named with its azimuth and elevation, each a *complete*
  atlas in which that camera won every vote it could

Layers are deliberately **not masked**. The workflow is: find a region on the consensus
that is blurred or wrong, erase it on that layer, and a whole alternative atlas is
revealed underneath — then repeat until the best camera has supplied each area. Masking
each layer to its own confident pixels defeats this, because erasing then reveals holes
rather than another version.

Cost: one bake per camera, so 16 extra bakes (~20 s each at 1024). `DUSTBAKE_LAYERS=0`
skips it. `tools/build_layers.py` can also be run standalone against an existing
`atlas.png` + `cams.json` + sheet. `--layer-size` caps the layer resolution (default
1024) independently of the atlas.

## Tests

| test | what it proves | pass condition |
|---|---|---|
| `dustbake selftest` | projection + resampling arithmetic | noise correlation 1.0000 at the known 180° rotation; quadrants correct |
| marker cube | UV orientation and face identity | stripes read 1..6, corner marker in the same place |
| QR cube | information survival end to end | 6/6 payloads decode on the correct faces |
| `DUSTBAKE_CAMS` dump + clay render | camera/list agreement | normalised silhouette IoU ≈ 1 against the depth sheet |
| marker through MOSS | how faithful the generative step is | pose: per-panel silhouette IoU ≈ 0.94; content: patterns are redrawn, so a QR decodes 0/6 by construction |

The marker and QR cubes are the regression tests. Both are independent of any
aesthetic judgement, and both fail loudly.

## Diagnostics

    DUSTBAKE_SAMPLES=samples.csv   per (texel, camera) records
    DUSTBAKE_CAMS=cams.json        camera manifest from views/bake
    DUSTBAKE_FILL=n                fill passes (default 6; large values flood the atlas)
    DUSTBAKE_TEXTURE_CAP=n         cap the GLB's embedded texture (default: master 2048)
    DUSTBAKE_BLEND_R=n             edge blend width in 512-texel UV units (scales with atlas)
    DUSTBAKE_MASK_TOL=x            auto_mask background flood tolerance (default 0.07; was 0.12;
                                   MOSS draws dark steel near the ~15-level background and 0.12
                                   ate the lamp's shade top-down panel — 116/23051 texels accepted)
    DUSTBAKE_FALLBACK_RADIUS=n     fallback neighbour radius in 512-texel UV units
    DUSTBAKE_PAD=k                 ortho padding (default 1.08 of the object's largest extent)
    DUSTBAKE_ELEV=lo,hi            elevation range (must match the generator)
    DUSTBAKE_KEY_TOL / DUSTBAKE_NORM / DUSTBAKE_NOREG   ablations

`bake` prints conserved telemetry every run:

    attempts N = accept + proj + mask + back + depth + key + automask   conserved true

If that line does not balance, the counters are wrong and any rejection statistic
derived from them is meaningless.

## Measurement rules learned the hard way

- A metric that cannot reach 1.0 is not measuring what you think. IoU with the
  intersection counted twice in the union scores 0.5 on a perfect match.
- Lit renders measure the lamp. Use unlit/emission for correspondence.
- Masks are evidence: label text, backdrops and shadows inside a mask invert the
  conclusion. Check what is in a mask before quoting a number from it.
- Correlate on colour differences, not luminance, when testing noise.

## What a healthy run looks like

Wall clock ~140 s, of which MOSS is ~110 s. The log prints, in order:

    PREP_DONE
    run: mesh out/<name>/model_uv.glb
    run: orientation F/C welded components had inward winding and were flipped (th-orient)
    views: 16 cameras, N parts, object X m, sheet 2048x2048 -> out/<name>/depth.png
    moss: got out/<name>/moss.png 108.3 s
    coverage: N direct texels (35-45%), max 9 votes
    export: atlas 1024^2 (box, linear light) -> out/<name>/atlas_1024.png
    bake: M texels, atlas 2048^2 -> out/<name>/atlas.png
    FINISH: wrote out/<name>/model_textured.glb
    FINISH_DONE
    gif 48 frames -> out/<name>/spin.gif
    run: done

Nine files should exist: `depth.png`, `cams.json`, `moss.png`, `atlas.png`,
`model_textured.glb`, `view_045/135/225/315.png`, `spin.gif`. When `--atlas` is
below 2048 the downsampled `atlas_<N>.png` is there too (not a tenth pipeline
output, an export copy of `atlas.png`).

The atlas should be **painted ≈ 1.00** (fill runs to convergence). A few percent of
very dark texels is deliberate shadow or soot, not a hole.

## Judge the sheet by mask, not by mean colour

The generated sheet is mostly green field: the object occupies roughly **15-25 % of a
panel**, matching the depth sheet's own occupancy. A mean-colour reading of
`moss.png` therefore measures the background — (21, 199, 27) is a normal, healthy
sheet, not a failed generation. Compare masked occupancy against `depth.png` before
concluding anything. (The requested `#00B140` is a request, not a guarantee: measure
the actual border colour, which typically comes back around (0, 0.83, 0.05).)

## Verifying without eyes

1. `atlas.png` painted fraction ≈ 1.0.
2. Correspondence is measured per sheet panel, same camera: the MOSS panel against the
   depth render at its own `cams.json` rect (`web/postflight.py`, floor 0.20 on the
   bbox-cropped silhouette; measured 0.235–0.997 across stored runs). The four finished
   stills are fixed az 45/135/225/315 el 18 views while the adaptive planner places the
   sheet cameras for coverage, so a still can be 36–46° from every panel; its best-panel
   IoU is reported as a diagnostic, not gated (th-5eh, sparse el_helm_1 sheet).
3. Cross-view consistency: a feature must sit on the same *physical* panel in all four
   stills, not the same screen position.
4. If mapping is in doubt, run the marker or QR cube through the same code path — both
   fail loudly.
5. VQA may be unavailable on a running server; do not block a run waiting for it.
   Measurements above are sufficient to accept an asset, with the caveat that only a
   human can judge whether it looks right.

## Prompt shape

`moss_one.py` prepends the task framing automatically:

    Preview of unlit textured game asset. (background: let the model choose; the 2026-12-14 run picked near-white and auto_mask still keyed 83% of it).
    <physical description>

Describe materials, colour, wear and structure. Do **not** ask for legible text,
numbers, dials or lettering — the generator cannot place them and they smear. If a
marking must be crisp, it has to exist in geometry and show in the depth sheet.

**Never ask for anything behind a transparent surface.** "Behind the glass, shelves of
records and a red platter" produced a smeared mess: the geometry is a flat panel, so the
interior existed only in the generated pixels, and each of the sixteen views invented its
own parallax. The bake assumes every sample is a point on a surface; anything with depth
depicted behind a transparent layer breaks that assumption and no vote mode can repair it.

Describe glazing as opaque: tinted, frosted, dusty, reflective, scratched. If the object
genuinely has a cavity, it has to exist in the geometry — otherwise the depth sheet shows
a flat face and the generator is being asked to hallucinate depth that cannot align.

**Mind the framing-to-description ratio.** The task framing is 69 characters; a
description of "A jukebox." makes it 89, so the strongest signal in the prompt becomes
"unlit textured game asset against a flat green background" and the model returns a
neutral clay cabinet. Two or three sentences put the description at 200+ characters and
it becomes the subject again. Short is good; *shorter than the boilerplate* is not.

**A bare object gets a concrete material default.** `moss_one.py` checks whether the
description names a material (wood, metal, fabric, leather, ceramic, ...). If none is
named, it appends a plain material clause for common objects — e.g. `a worn office chair`
becomes `a worn office chair, worn wood frame, padded fabric upholstery, scuffed metal
base`, and `a pair of scissors` gets steel blades with worn painted or rubber handles — with
a generic concrete fallback for unknown nouns; the prompt record carries
`source: moss_one.py:materials`. Measured 2026-12-20 on the `control-origin.glb` depth sheet,
seed 424242: the bare prompt and a generic "use plausible materials" prefix both produced
flat grey stone; concrete material words produced a wood/fabric/metal chair at seeds
424242 and 7. Any material the requester names is left untouched. Set
`MOSS_MATERIAL_DEFAULTS=0` to restore the bare prompt for an A/B run.

**Keep it to a few sentences.** A twelve-clause materials spec is counter-productive at
512 px per view: the generator cannot honour that much surface detail, so the clauses add
noise for the vote to average rather than detail. Three sentences naming the object, its
main materials, two or three structural features, and one overall mood give a cleaner
result than an exhaustive description. Measured example, same mesh and cameras: the long
prompt scored higher on gradient energy (0.0053 vs 0.0048) and looked worse — the metric
rewards grime, the eye rewards coherence. Short prompts also *add* structure the geometry
lacks (a speaker grille appeared that the long prompt never got drawn).

**Separate thin parts must be described as separate thin parts.** When the geometry is
two or more thin parallel strips (a 1.1 m x 1.2 cm bar is 2-4 px wide in a fitted 512
tile), the shared hardware boilerplate ("painted steel ... spaceship hardware") wins:
MOSS draws an equipment panel filling the box between the rails and the same-camera
panel gate rejects every panel. Measured on `desk_commander:obj_trim` (th-47l, job
`8e1de5e7cb06`, 5/5 attempts failed, panel IoU 0.04-0.09, moss 10-35% of tile vs depth
0.9-1.9%): naming the pieces in the description ("two separate long thin ... bars with a
gap between them and nothing between the bars (only the two thin strips, not a panel)")
took 6/10 panels over the 0.20 floor at the same seed; adding `cabinet, panel, plate,
box, filled rectangle, solid surface, door, wall` to the negative took 10/10 (min panel
IoU 0.346). Dilating the depth strokes +6 px alone did not (5/10). If a strip assembly
does not need its own texture, merging it into the part it sits on is the cheaper
source fix.

**Loose small parts that share a bulky noun.** When the geometry is a few small separated
fittings whose name implies a large assembly, the noun wins the same way: four loose valve
handwheels (~10 cm each, 40-46 px in a 512 tile, 0.5-3.3% depth coverage, spread across
a 1.27 x 0.62 m bbox) were drawn as a full valve body and cylinder in 8 of 9 seeds,
including all 5 attempts of request `12a0bfa7953b` (bead th-gw1; same-camera panel IoU
0.015-0.194, moss 6.6-14.6% of tile vs depth 0.5-3.3%), while a byte-identical depth sheet
passed once (`fdd73797fa05`, moss 1.4-4.2%). Say the pieces are separate and floating apart
with nothing between them and explicitly not the assembly ("only the four small red wheels
and their short stems, not a valve body, not a pipe, not a machine"), and append the implied
bulk terms to the neg (`valve body, pipe, tube, cylinder, tank, housing, engine, machine,
equipment, panel, plate, box, block, solid disc, filled circle, solid surface`). Corrected
request `4519e574f13b` passed 16/16 panels (min IoU 0.436). Depth/frame/scale were correct.

## Cost and throughput

Measured per model on this pod: prep ~3 s, 16 depth views ~5 s, **MOSS 94-110 s**,
bake 15-30 s, finish (4 stills + 48-frame turntable) ~25 s. Roughly **2.5 min
serial**, of which the generation is ~70 %.

The layered document (`layers.ora`, on by default) adds one bake per camera: ~16 x
20 s at 1024, so **~4 min per asset** with layers against ~2.5 without. Set
`DUSTBAKE_LAYERS=0` for bulk runs that do not need hand repair.

One GPU therefore caps out near **860 generations/day** if nothing else runs:
**550-650 finished assets/day** without layers, **350-400 with them**. Past that needs
a second GPU or a smaller sheet — the generation size, not the bake, is the lever.

Scaling is not a compute problem first. The failures in this project were
*object-specific* (a box-projected UV layout, a single-mesh assumption, a display-only
bug), so at batch scale the acceptance gates have to do the judging:

- `atlas.png` painted fraction ≈ 1.0 (fill runs to convergence)
- object occupancy in `moss.png` matches `depth.png` within a couple of percent,
  measured with a mask built from the measured border colour
- the direct-coverage line is conserved
- run the marker cube (stripes 1..6) weekly; it catches mapping regressions cheaply
- keep one known-good asset per model family and diff against it after code changes

Any asset failing a gate should be flagged, not silently shipped. A thousand assets a
day is worthless if 5 % are mis-mapped and nobody looked.

## Per-view vote gate (visibility without a threshold)

`DUSTBAKE_GATE_DIR=<dir>` loads `lit_<i>_counts.png` — the `_counts.png` written by a
per-camera bake (`DUSTBAKE_ONLY_CAM=i`) — and refuses a view's sample for any texel that
view never voted on. That is visibility per texel, from data the baker already produced:
no light rig, no threshold, no mask sheet.

Measured on the switch at atlas 512: accepts fall from 1,010,185 to 449,950 and direct
coverage from 59.8 % to 39.1 % — the gate rejects 72 % of sample attempts that the depth
test was allowing.

Two things I got wrong, recorded so they are not repeated:

- **The rejection telemetry does not conserve with the gate on.** `attempts` was
  2,672,000 while accept + rejects summed to 2,812,000, which is impossible. The gate's
  counter is being incremented on a path that does not also increment `n_att`; until
  that is fixed, "ungated" in the telemetry line is not a rate.
- **It did not reduce the red bleed under the rocker** (16.1 % → 16.4 % of atlas texels).
  So that bleed is not caused by views voting on texels they could not see — it survives
  gating, which points at fill or at the UV island of the recess itself.

## Open defect: the bake does not reproduce its own input (2026-12-13)

**SOLVED 2026-12-13 — the dominant cause was the visibility tolerance.** A fixed 20 mm
depth tolerance on a 39 mm object is ~96 sheet pixels: a surface nearly 2 cm behind the
front-most one still received the foreground's colour. 85 % of all observed disagreements
were occluded samples.

Depth tolerance is now **scale-aware by default** (`cam.scale / depth.size * 1.5`, about
1.5 pixel widths); `DUSTBAKE_DEPTH_TOL` overrides it. Two other faults were found and fixed
in the same pass: the `_coverage`/`_counts` diagnostics were still written with the pre-fix
V flip, and the green despill ran unconditionally, rewriting legitimate greens (a (0,255,0)
plane exported as (0,12,0)). Despill is now opt-in (`DUSTBAKE_DESPILL=1`).

Face-colour test, atlas 512, per-texel comparison against the Blender-baked input atlas:

| depth tolerance | sampled texels | identical (<8) | close (<40) | mean diff |
|---|---|---|---|---|
| 0.02 m (old default) | 156,754 | 28.2 % | 36.8 % | 116 |
| 0.02 m, after the two fixes | 156,754 | 62.2 % | 64.7 % | 72 |
| 0.002 m | 115,572 | 84.1 % | 85.2 % | 26 |
| 0.0002 m | 106,979 | 90.4 % | 91.5 % | 13 |
| scale-aware (now default) | 107,927 | 89.9 % | 91.1 % | 14 |

Residual error is boundary sampling: with visibility correct, samples at least 2 px inside a
UV island agree 92–99 %; the 32 px+ interiors that scored 42 % overall score 98 % once
occlusion is removed. Correspondence mathematics was sound; the predicate was not.

## Known limits

- **Detail can be lost in two different places, and they need different fixes.**
  Measure first: gradient energy in the sheet panel, then in the bake of it.
  - *Not in the sheet.* The generator did not draw it. The chair's cushion ribbing was
    in the prompt and absent from the panels; no vote mode can recover what was never
    drawn. This was misdiagnosed for several versions as a median artefact.
  - *In the sheet, lost in the bake.* One camera resolved it at a glancing angle and the
    vote outvoted it — the wolf emblem measured 0.0094 in the sheet, 0.0028 under median
    and 0.0041 with one camera winning. `--region-best` or a per-camera layer fixes this.
- Surfaces no camera sees are filled by dilation until nothing changes; report the
  `filled` share rather than hiding it.
- The baker assumes orthographic cameras and known framing. Perspective would need a
  different projection path.


## MOSS camera-box layout prompt (`moss_one.py` / `moss_depth.graph_bbox`, th-e48)

When `run` passes `MOSS_CAMS=cams.json`, `moss_one.py` uses Astra's combined depth +
bounding-box workflow instead of the legacy labelled-sheet graph:

- `CreateBoundingBoxes`: one box per panel from `cams.json` rects; the whole image
  description stays the base text of `MOSSImageLayoutPrompt`; each box caption is only
  the camera location label (`AZ <az> EL <el>`, same text `camera_label` prints).
- `MOSSImageLayoutPrompt` (elements + width/height) produces the layout prompt wired
  into the positive `TextEncodeMOSSImageEdit.prompt`; the unlabeled depth sheet still
  feeds its `images.image_0` input (and the negative encode).
- Models in this graph: `moss_image_base_int8_convrot.safetensors` + depth-control
  LoRA `moss_image_sft_depth_control_lora.safetensors`, Qwen3.5 CLIP, flux2 VAE;
  KSampler `er_sde` / `simple`, 25 steps, cfg 5.1, negative empty (reference default).
- The depth sheet is rendered without `--labels` (Qwen does not see garbled label
  text); `moss.prompt.json` records the generator pointers including `boxes` and
  `layout_prompt: true`. Without `MOSS_CAMS` / valid rects, `moss_one.py` falls back to
  the legacy `moss_depth.graph` (SFT + `moss_depth_control_thedeoxen`, 30 steps cfg 4).

## Generator backend (2026-12-11)

MOSS is still the generator of record; Qwen-Image 2.1 + `alibaba-pai/Qwen-Image-2.1-Fun-Controlnet-Union`
is being benched as its replacement. The graph, the optional depth/16-reference/latent
controls and the layered plan runner live in `generators/`; the model install is Taiga
#1094. `dustbake capture` renders per-pass depth sheets with explicit cameras and
`dustbake bake-groups` votes across every view in every pass, so a 1 MP hero, a
0.5 MP three-quarter pass and a 0.25 MP fill pass can share one atlas. The legacy
single-sheet `bake` path is unchanged and byte-identical on the container regression.

## Group-aware view planning (`run`, th-e48 / th-kss)

`run` solves a view-plan optimization (`src/viewcov.rs`) over sampled camera directions
and arbitrary rectangular panels packed into the 2048x2048 budget. The earlier fixed
templates (`4x4-512`, `2x2-1024`, `hero1024+12x512`, ...) were replaced by the golden
ladder (th-kss): panel size follows marginal coverage instead of a grid.

- **Samples.** One canonical sample per occupied atlas pixel, stably owned (interior-first,
  deterministic under shuffled triangle order), with world surface area per texel as its
  weight. Groups are the baker's coplanar triangle patches (canonically relabelled). The
  optimization table uses every second sample (~100k) for speed; final verification and
  reporting use the full table.
- **Aspect-fit panels.** For every candidate direction the mesh's robust bbox is projected
  to the camera's right/up axes; the natural aspect `dx/dy` is clamped to `1:4..4:1` and
  the panel is quantised to 16 px with both sides at least 256 px = 0.25k
  (`MIN_SIDE`, `MAX_ASPECT`, `QUANT`; th-dfe "Cameras too small"). The camera is re-fitted to that aspect with the same margin and
  outline-midpoint centring as `fit::fit_camera`, so a long/skinny object gets a 3:1 or
  4:1 side panel and a near-square end panel instead of a square tile with empty space.
- **Option score.** For a direction and panel `w x h`: `k = w*h / (frame_w_m *
  frame_h_m)` (pixels per m^2 at face-on); `q = visible * positive_cos *
  min(1, area_per_texel * cos * k)`; group `H` = area-weighted fraction seen at
  `cos >= 0.5`; `A = mean(q over the group, zeros included) * H` (two half-views cannot
  claim a coherent single-owner group).
- **Per-group coverage floors.** Every group that is meaningfully visible from anywhere
  (`max_dir H >= 0.10`) **and significant** (at least `1/200` = 0.5% of the sample table,
  `GROUP_MIN_FRAC`) must reach `target = min(0.95, 0.90 * achievable_H)` in
  single-camera good coverage; a strong penalty (`GROUP_PENALTY = 20`) on the shortfall
  makes the solver cover every visible face (inner armrests, base top, seat bottom), not
  just the protected backrest. Sub-0.5% slivers (e.g. the 32 instanced knurl ridges on a
  knob, which produce 2,400+ coplanar groups) still contribute to the objective and gain
  coverage, but do not make a bounded 16-camera plan infeasible. Poorly covered groups
  (`achievable_H < 0.70`) get a 25-direction offset search (±20°/±40° az/el) around their
  normal, and the best view is added to the candidate set.
- **Low-priority input tags (th-01o).** Geometry tagged in the input GLB — material name
  starting `dustbake_lowprio`, or node/mesh name starting `lowprio`/`dustbake_lowprio`
  (case-insensitive) — is loaded with `Mesh.low_priority`. Samples keep their physical
  world-area weight (so the density/q term is unchanged), but the objective's sample weight
  `w[t]` and group weight `W[g]` are multiplied by `LOW_PRIORITY_WEIGHT = 0.1`, the group
  gets **no coverage floor** (`target_h = 0`) and is excluded from protected-face pinning
  and the poorly-covered offset search. A candidate direction whose visible surface weight
  is >=90% low-priority (`LOW_PRIORITY_DIR_SHARE`) is held at the smallest ladder rung
  (`MIN_SIDE`, currently 256 px) and skipped by the budget upgrade and plateau-fill passes:
  tagged faces still get colour coverage on a small tile, but cannot win the hero rung or
  be scaled up to fill the sheet. An explicit `views_forced` shot still wins (it is pinned).
  Measured on a frustum knob fixture: untagged underside is a 1024x1024 hero; tagged, it is
  capped to the 256 px tile while the top stays 1024x1024 and floors drop 26 -> 25.
- **Objective.** `F(S) = 0.4 * sum_t w[t] max_S q[t,o] + 0.6 * sum_g W[g] max_S A[g,o]
  + golden retention - group-floor penalty`. Directions are chosen greedily by marginal
  objective at the hero density (golden directions win ties); a bounded local-swap pass
  reselects each non-pinned direction at its rung and keeps only improvements that still
  pack.
- **Golden ladder.** Panel sides descend by phi from a 1024 hero: `1024, 640, 400, 256`
  (16 px quantised, `MIN_SIDE = 256` = 0.25k; no generator render below 0.25k, th-dfe).
  Panel area follows the marginal
  objective each view bought when it was added, snapped to the nearest ladder rung (a
  view whose new coverage is small gets a colour-only tail tile); any remaining budget is
  spent on the best marginal-gain-per-pixel rung upgrades. Forced caller views and the
  face-on direction of each protected seam-risk group are pinned at the hero rung; when
  the budget cannot hold every pinned hero, shrink order is non-pinned first, then
  protected pinned, then forced pinned last (th-a0v).
  Direction/rect lists are a minimum of 2 and at most 16 views (`MIN_VIEWS`, `MAX_VIEWS`);
  a flat double-sided panel stops at two face-on views.
- **Packing (no grid).** Arbitrary rects are placed largest-area-first by a deterministic
  MaxRects packer into 2048x2048; there is no grid or fixed column/row. If fragmentation
  prevents packing, the single-rung downgrade with the least objective loss is applied
  until the rects fit (same non-pinned → protected pinned → forced pinned order); then a
  pack-aware upgrade pass spends any freed pixels on the best objective-per-pixel rung
  upgrades that still pack, including zero-objective-gain (q-saturated) upgrades that buy
  effective resolution (th-a0v), so views are not left at the floor rung while the sheet
  has room. The depth sheet is padded to a multiple of 64 px (`SHEET_ALIGN`)
  and `plan.sheet_w/h` is that padded extent; `views` uses the same 64 px padding so
  depth.png, MOSS resolution and `cams.json` rects share one grid. `cams.json` carries
  per-view `rect: [x,y,w,h]` and matching `aspect`; `views`/`bake`/`postflight` read rects
  (legacy manifests without rects keep the uniform grid).
- **Camera cost.** Every plan is scored net of a per-camera cost
  (`VIEW_COST_FRAC = 0.01` × the all-directions reference objective, computed with the
  old square-2048 framing so the th-31t calibration is unchanged). Prefix lengths of the
  greedy direction order are ranked by cheap cache objective net of that cost, the best
  two plus the minimum-view plan are full-verified, and the final local-search plan is
  re-verified before selection. Without the cost, sub-1% gains escalate simple objects to
  13-16 cameras.
- **Face occlusion in the planner (th-4vj / th-yih).** For every candidate direction the
  planner records which interior samples of each coplanar face group it sees whole (same
  1% miss tolerance as the bake). When a group has any whole-face candidate, partial
  directions earn zero `q`, `H` and `A` for it, so whole-face views win credit and the
  targeted offset pass (Phase 2) also searches groups with no whole-face candidate.
  Verification (`stats_from_masks`, group floors, protected-face check) only counts
  whole-face cameras where one exists; seam-risk "protected" pins are only demanded for
  groups that have a whole-face candidate (a wall plate behind its own shade cannot get a
  zero-fallback single owner). On job 3cd45ca5d6b9 this turns the infeasible 13-view plan
  into a feasible plan with oblique plate-front (`az125 el+31`) and under-shade
  (`az270 el-72`, `az90 el-63`, `az0 el-85`) views. A 1% miss tolerance absorbs bolts and
  attached rims; groups whose best single-camera coverage is far below whole-face keep
  partial scoring and the smear report flags any long fill that results.
- **Verification.** Rerasterise every panel at its actual `w x h` (not a nominal tile
  size), simulate coherent winners and interior owner fallback, and require: seen/good
  within 1% of the golden-4 512 baseline (`BASELINE_SLACK = 0.01`); all group coverage
  floors met; every significant seam-risk face (>=90% visible, baseline single-camera
  good 90-95%, >=1% samples) reaches >=95% single good with zero interior owner fallback.
  `run.json.view_plan` records the ladder plan name (`ladder-Nv[-ls]`), padded sheet
  size, used pixels, views/rects/cameras, certainty distribution, baseline/plan stats,
  group-floor counts, and every tried layout's verdict.

### Measured fixture survey (th-kss, z620 release, atlas 1024, pad 1.2)

`planner_fixture_survey` (ignored test; run with `--ignored` and
`DUSTBAKE_SURVEY_ATLAS=1024`) builds ring/girder/mast/thin-bars/synthetic-dish meshes plus
`chair_geo_uv.glb`; `DUSTBAKE_SURVEY_DISH=<path>` substitutes the real rejected radio
dish `4f6b9b61512e/model_uv.glb`. Old = th-31t template planner (`f46dcdc`); new = golden
ladder.

| fixture | old views / objective / px | new views / objective / px | new panel sides (WxH) |
|---|---|---|---|
| dish-real (4f6b9b61512e) | 4 / 54.7966 / 4,194,304 | 4 / 54.7629 / 2,913,536 | 1136x928, 1088x960, 704x576, 624x656 |
| dish (synthetic) | 10 / 2.3289 / 4,194,304 | 7 / 2.4304 / 3,334,656 | 1024x1024, 1328x784, 832x496, 688x592, 640x640, 96x80 x2 |
| ring | 10 / 1.2108 / 4,194,304 | 5 / 1.2914 / 2,552,064 | 1072x992 x2, 976x416, 128x80, 112x80 |
| chair | 10 / 0.7222 / 4,194,304 | 13 / 0.7221 / 3,430,656 | 944x1120, 928x1120, 592x688, 512x800, 480x336, 304x528, 304x512, 80x96, 80x80 x5 |
| girder | 10 / 2.1860 / 4,194,304 | 12 / 3.1387 / 3,312,896 | 2048x512, 1472x720, 1280x320, 848x480, 800x208 x2, 160x80, 128x80 x2, 112x80, 80x96 x3 |
| mast | 4 / 0.7036 / 4,194,304 | 10 / 1.4066 / 3,054,080 | 560x1872, 1184x352, 352x1168, 320x1280 x2, 752x208, 208x800, 80x160, 80x144 x2 |
| thin bars | 4 / 0.1889 / 4,194,304 (infeasible: protected 0/1) | 5 / 0.3137 / 3,611,392 | 2048x512 x2, 1680x624, 1280x320, 176x320 |

All new plans meet every group floor, the protected-face check and the 1% baseline
slack; panels span the full ladder from a 1024-class hero down to 80 px colour-only
tails, and aspect ratios reach the 1:4 / 4:1 cap on long members (girder, mast, bars,
synthetic dish side views). The real dish keeps the th-31t 4-view count while using ~31%
fewer generated pixels and dropping the square 1024 tiles for two hero panels plus two
ladder backups.

**th-udp update (2026-12-24, same survey command after pack-aware upgrades + 0.5%
group-floor gate):** synthetic dish 7 views / 2.4349 / 3,535,872 px; ring 5 / 1.4751 /
3,352,576; chair 12 / 0.7195 / 3,768,576; girder 8 / 3.2649 / 3,419,392; mast 10 /
1.4452 / 3,639,808; thin bars 5 / 0.3140 / 3,715,584. No fixture keeps an 80 px tail
with free sheet space (sheet fill 80–94%), and girder drops from 12 to 8 cameras. Live
repro on job `03dfa296c813` (`dust9b_knob.glb`, 2,448 coplanar groups / 2,212 sampled):
was `ladder-16v` (2,588,672 px, 13 × 80 px dots, infeasible 1123/1190 floors); now
`ladder-12v` (3,953,664 px, 25/25 significant floors, smallest panel 128×160).

**th-dfe update (2026-12-24, MIN_SIDE 80 → 256 px = 0.25k):** Evans rejected job
`a62297cb8ce5` (`dust_00053_.glb`, 16-view `ladder-16v`) as "Cameras too small":
"MOSS can't do versions that small. .25k is the smallest a render is allowed to be.
Cap the minimum size." That plan had 9/16 panels below 256 px (112×80 ×3, 128×80,
176×112, 112×176, 176×320, 304×192, 208×288). `MIN_SIDE` is now 256 px, so the ladder
is `1024, 640, 400, 256` and every panel side is ≥ 256 px. The survey tables above
were measured at the old 80 px floor and are kept as the historical record.
