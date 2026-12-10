# OBJECT PIPELINE — mesh → labelled depth → generation → per-texel bake

Status: 2026-12-08. Every number below was measured on the chair case
(`assets/kenney_space/space-station/chair-armrest.glb`). Nothing here is assumed.

The point: we cannot prompt a good *object*, but we can feed a model a depth map it
cannot argue with. The mesh supplies shape; the generator supplies surface; the bake
puts the surface back on the shape without inventing anything.

---

## 0. What this is for

Any hard-surface object we can model — a crate, a chair, a ship module. The outputs are
an **albedo atlas** (UV-mapped) and a **textured asset**. Lighting, scenes and sprites
are downstream of that and are not part of this document.

---

## 1. Modelling rules

- **Everything intersects.** Sink every piece into its neighbour by 2–5 cm. A gap of
  1 mm renders as a black seam for ever and cannot be fixed downstream.
- **Respect the taper.** If a hull narrows, its deck and belt must narrow with it or
  stop before the taper. Otherwise the add-on floats beside the hull.
- **Prefer compact modules.** A near-cubic module has depth range in every view; a 9:1
  hull has almost none from the top. Build a ship as several modules, not one sliver.
- **Detail is optional; structure is not.** Chamfers, steps and panel breaks survive
  the bake. Rivets and greebles are cheaper to paint than to model.
- **Scale: 1 Blender unit = 1 m.** Cameras and lights below are sized from the object's
  bounding box, so absolute scale only matters for downstream sprite rules.

UVs are **regenerated** by the pipeline (smart project, 66°, margin 0.02). Do not spend
time hand-unwrapping.

---

## 2. Depth views (`pipeline/views.py`)

- Orthographic cameras, one per view.
- **Directions: golden angle.** azimuth step 137.5°, elevation uniform in sin(z):
  `z = 1 - 2(i+0.5)/N`, `az = (i*137.507) mod 360`. This gives even sphere coverage
  **with no mirrored pairs** — symmetric pairs (45/225) are what made the model swap
  details between panels.
- **One shared ortho scale**: `max(projected extent over all views) × 1.22`. Shared, so
  the panels register with each other and with the bake.
- Tile size 512², sheet `4 × ceil(N/4)`.
- Depth convention: **near = white**, background exactly 0, per-view normalised
  (`(zmax - z)/(zmax - zmin)` over object pixels only).
- **Label every cell** with its exact angles: `AZ 137°  EL +54°`. On a Qwen-based model
  (MOSS) the label is what disambiguates the cell; unlabelled grids mirror.

Measured: 16 views, shared scale 0.991 m, 2048×2048 sheet.

---

## 3. Generation (`pipeline/generate.py`)

Two routes, both fed the labelled sheet:

| route | when | settings that worked |
|---|---|---|
| **MOSS / Qwen** | best design coherence across cells | depth in the text encoder, 30 steps, cfg 4.0, 2048 |
| **SDXL + depth CN** | faster, more literal, more controllable | ZavyChromaXL, `euler/normal`, 30 steps, **cfg 4.5**, **CN 0.85**, 2048×1024 |

Rules learned the hard way:

- **One sheet per generation.** Four *separate* generations produce four different
  objects. The sheet is the only thing that makes the cells agree.
- **Canvas = the sheet's own size.** Generating a 2048×1024 sheet at 1024×512 quarters
  the detail per object. (This cost us several rounds.)
- **Black or keyed background.** Black is matte-able but eats dark parts of the object;
  a saturated key (`#00B140`, field ≈ 0.00/0.75/0.48) keeps black objects and is
  matte-able by colour distance. Ask for "solid flat background, no gradient, no
  shadow on the background".
- **Name the materials, not the vibe.** "black basalt, gold filigree, red cloth" works;
  "ceramic hull with golden suns" spreads gold over everything.
- **ControlNet strength 0.85** for the SDXL route: 0.4 ignores the shape (IoU 0.33),
  1.0 over-constrains and bulges (IoU 0.58), 0.6–0.85 sits at IoU 0.91.

---

## 4. Bake (`pipeline/bake.py`)

Per **texel**, not per face. Per-face selection is what let one panel's invention
survive unchallenged.

1. Regenerate UVs (same smart-project settings as the bake run must use).
2. Rasterise every triangle into the atlas (Blender's `loop_triangles` — Kenney meshes
   are quads, and a triangle-only rasteriser silently covers nothing).
3. For each texel's 3D point, project into every camera. Keep the sample if:
   - it lands inside the panel,
   - it is **not behind the surface that camera saw**: `zcam <= zbuffer + 0.02`,
   - its colour is **not the key colour**: `||rgb - field|| > 0.20`.
4. Composite with the **median** of surviving samples. With 16 views this outvotes any
   single panel's invention and erases key spill (1.0 % → 0.1 %).
5. Fill unseen texels by iterative dilation (this is a smear — count it and report it).
6. Optional despill: `G = min(G, max(R,B) + 0.05)`.

Measured on the chair: 58.8 % direct coverage, 95.3 % after fill, 0.1 % spill.

**Verify before believing:** per-panel silhouette IoU against the depth tile it was
generated from. Under 0.90 means the model drifted or the panels are mismatched.

---

## 5. Preview and render

- **Texture inspection:** Workbench, `color_type='TEXTURE'`, `show_cavity=True`,
  **`show_specular_highlight=False`** (otherwise the studio highlight travels with the
  camera and the wood "flashes").
- **Beauty:** Cycles, area lights scaled to the object — for a 0.5 m object, 12/6/3 W at
  ~1.5 m. The hull rig (300 W at 1 m) is ~50× too hot for a chair and clips to white.
  Filmic, exposure −0.2.
- Turntable: 60 frames at 640×480, Workbench, ~6 s total; encode GIF with **one global
  palette** and `disposal=2` (per-frame palettes corrupt in Firefox).

---

## 6. Failure modes that look like success

| symptom | cause |
|---|---|
| render is magenta | material's image not bound; load the atlas **from disk** after saving |
| bake covers 0 texels | mesh is quads (use `loop_triangles`), or UV layer is all zeros (re-unwrap) |
| every depth panel looks identical | compositor OutputFile **increments** its filename; parse the real one |
| script does nothing, no error | bpy exec namespace has `__name__ == 'builtins'`, so `if __name__ == "__main__"` never runs |
| bpy cannot see the workspace | host path differs; use `os.getcwd()` inside the process |
| PIL reads a 16-bit depth PNG as nearly black | PIL mishandles 16-bit RGB; decode by hand (`tools/png16.py`) |

---

## 7. Generalising to a new object

1. Model it to §1 (or import a GLB).
2. Write `pipeline/job.json`: path, name, view count, tile size, atlas size, key colour,
   source image (once generated), panel grid.
3. `sh pipeline/run.sh views` — depth sheet + labels.
4. Generate from that sheet (MOSS or SDXL route), save the result as `job.source`.
5. `sh pipeline/run.sh bake` — atlas + bake report.
6. `sh pipeline/run.sh check` — per-panel IoU, coverage, spill.
7. `sh pipeline/run.sh spin` — turntable for review.

The only object-specific inputs are the mesh path and the view list. Everything else
(cameras, ortho scale, panels, atlas, compositing) is derived.

---

## 8. The toolkit

```
pipeline/job.json      the only object-specific file
pipeline/views.py      depth views + views.json + meta.json  (bpy)
pipeline/label.py      labelled sheet from the tiles          (PIL)
pipeline/bake.py       per-texel bake -> atlas + report.json  (bpy)
pipeline/spin.py       Workbench turntable + still            (bpy)
pipeline/run.sh        views | label | bake | spin
```

`job.json` fields: `name`, `object` (GLB), `views` (count), `tile`, `atlas`,
`elev_range`, `key_rgb`, `key_tol`, `source` (the generated sheet), `grid` (panels as
cols×rows), `out_dir`, `fit`, `spin_frames`.

Full run on the chair from configuration alone (2026-12-08):

```
sh pipeline/run.sh views   -> 16 views, shared ortho scale 0.993 m, 2048x2048 sheet
sh pipeline/run.sh label   -> renders/chair_job/chair_depth_labelled.png
  ... generate from that sheet, save as job.source ...
sh pipeline/run.sh bake    -> direct 58.5 %, filled 97.7 %, atlas 1.45 MB
sh pipeline/run.sh spin    -> 60-frame turntable
```

Adding a new object is: model it per §1, write a new `job.json`, run the four commands.
Nothing in the scripts names the chair.

---

## 9. One unwrap, or nothing

Three separate scripts touch the mesh: the bake, the render and the export. If any of them
prepares the mesh differently (weld, merge triangles, different smart-project angle), the
UV layout differs and the texture lands in the wrong place. The symptom is not an error —
it is a ship covered in grey blobs that look like a bad generation.

**Rule: bake, render and export must call the same `prepare_mesh()`.** Any change to
welding, merging or unwrap settings must be made in that one function, and the atlas must be
re-baked in the same run that renders it.

This cost a full debugging cycle on the hauler: the bake used the raw triangulated mesh,
the render welded and quad-merged first, and the result looked like MOSS had produced
rubbish when it had produced a perfectly good sheet.
