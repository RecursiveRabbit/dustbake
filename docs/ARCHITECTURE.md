# dustbake — architecture

Input: a `.sculta` source and one sentence of description.
Output: a textured `.glb` with a baked albedo atlas.

```
 .sculta ──sculta──▶ model.glb ──views──▶ sheet.png (N ortho depth tiles, labelled)
                                              │
                     description ──prompt────▶│──comfy(MOSS)──▶ tex.png (N painted tiles)
                                              │
                        model.glb + tex.png ──┴──bake──▶ atlas.png ──export──▶ out.glb
```

## Invariants (each one cost us a debugging cycle)

1. **One unwrap, everywhere.** The bake, the render and the export must use the same UV
   layout. Different `smart_project` settings produce a texture that lands in the wrong
   place — and it looks like a bad generation, not like a bug.
2. **The sheet is the contract.** Every camera's azimuth and elevation is written on its
   tile. Unlabelled grids mirror; labelled ones don't.
3. **Never smaller than 2048 wide.** At 1024 MOSS stops respecting the framing and zooms
   to fill each cell, which makes every projection miss.
4. **Near = white, background = 0**, normalised per tile over covered pixels only.
5. **Depth test before voting.** `z_cam <= z_buffer + tol`, tol ≈ 2 % of the view depth.
6. **Vote, don't pick.** A median over visible cameras removes invented detail and
   specular; picking the most head-on camera picks the highlight.
7. **Prompt is a material spec, not a mood.** Name materials and wear; never say *glow*
   unless the object is a light. "Glowing red button" produced 9.8 % clipped pixels.
8. **Report coverage and clipping.** A bake that says `direct 0.59 clipped 0.01` is
   healthy; one that says `direct 0.10` is broken regardless of how it looks.

## Performance (measured)

| stage | Blender/bpy | this crate |
|---|---|---|
| 8 depth views, 512² | 38.6 s | **0.5 s** |
| texel table, 620 k texels | 50 s | todo (same algorithm) |
| bake, cache hit | 4.4 s | todo |
| MOSS generation (2048²) | 95 s (ComfyUI, unchanged) | 95 s |

The host bpy process was the slow and fragile part: a socket that orphans on restart, a
mount namespace that hides `/home/lark`, and 4 s of interpreter startup per call.

## Modules

| file | role |
|---|---|
| `src/geom.rs` | GLB import → triangles with UVs, node transforms applied |
| `src/views.rs` | golden-angle cameras, z-buffer raster, per-view normalise, tiling |
| `src/bake.rs` | texel table (UV → 3D) and the projection vote |
| `src/comfy.rs` | upload / prompt / poll / download against ComfyUI |
| `src/http.rs` | HTTP/1.1 over TcpStream — no TLS, no C deps, builds without `cc` |
| `src/export.rs` | GLB texturing — **stub** |

## Not done yet

- `export`: embedding the atlas into the GLB (needs a small glTF writer).
- Labels on the sheet: the pipeline requires them; `views` currently tiles without text.
- Sculta stage shells out to `npx sculta-3d eval`; a native binary would remove node.
- The prompt/graph is not generated from `--desc` yet; a graph JSON is passed through.

## Build note

No system C compiler on this pod, so linking uses zig:
`RUSTFLAGS="-C linker=/tmp/cc-zig" cargo build` where `cc-zig` execs `zig cc`.
Dependencies are pure Rust on purpose (that is why `ureq` was replaced by `http.rs`).

## Stub contracts (what "done" means for each)

### 1. `export::write_textured_glb(src_glb, atlas_png, out_glb)`
Write one GLB containing: positions, normals, `TEXCOORD_0`, indices, one PNG image, one
`pbrMetallicRoughness` material whose `baseColorTexture` is that image, sampler
`magFilter = NEAREST` (the crunch must not be smoothed by the engine).
Refuse and explain if the source has no `TEXCOORD_0`.
**Accept:** the game's Art Lab loads it, triangle count equals the source, the texture is
visible, file size < 1.5 × (source + atlas).

### 2. Labels on the depth sheet
`"AZ {az:.0f}°  EL {el:+.0f}°"`, drawn top-left of every tile with an 8 px margin, in a
1-bit bitmap font scaled to `tile/22`, white on black.
**Accept:** a human reads every label at 100 %; and, end to end, the generated sheet keeps
the grid — per-panel silhouette IoU against its depth tile ≥ 0.85 for all panels.

### 3. `--desc` → prompt and graph
Template: `"A {object phrase}. {palette clause}. Flat even lighting, hand-painted game
texture, plain black background."`
Negative: `"glow, specular highlight, cast shadow, text, watermark, noise"`.
Rules: no *glow / bright / shiny* unless the asset is meant to emit; after the bake, if
`clipped > 3 %` of covered texels, retry once with matte wording and report which prompt won.
**Accept:** one sentence in, one textured asset out, with no manual prompt editing.

### 4. Texel cache
`<out>/texels_<sha1(mesh bytes + cameras + atlas)>.bin`: magic `DTEX`, u32 version, u32
atlas, u64 count, then per texel `(u32 x, u32 y, f32 x3 p)`.
**Accept:** second bake produces a byte-identical atlas and runs in < 0.2 s for < 500 k texels.

## Stage: plan (no generation)

`dustbake plan model.glb` answers "which cameras can see this object" from geometry alone:
for a grid of candidates (az every 30°, el ∈ −60…+80) it renders a 128² z-buffer, tests every
face for facing + occlusion, and greedily picks the fewest cameras that cover every face.

Output is a camera list in the same `az/el` form `views` consumes, plus an explicit count of
faces **no camera can see**. Those are concavities, not camera mistakes: the answer is to
model them shut, accept the fill, or add an interior camera — never to spend a generation
on a view that cannot help.

Measured: box (44 faces) → 4 cameras, 0 unreachable. Chair (98 faces) → 6 cameras,
6 unreachable (the armrest gaps).
