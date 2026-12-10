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
