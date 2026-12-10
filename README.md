# dustbake

Model + description -> depth views -> MOSS texture -> baked atlas -> textured game asset.

```
dustbake run --sculta parts/lever.sculta --desc "a worn brass lever" --out out/lever
```

Stages:
1. `sculta` compiles the `.sculta` source to a GLB (pure Rust, no Blender).
2. `views` rasterises N orthographic depth maps (golden-angle cameras) into one labelled sheet.
3. `comfy` uploads the sheet to ComfyUI and runs the MOSS depth graph.
4. `bake` projects the generated sheet back onto the UV atlas: per texel, per camera,
   depth-tested, median vote.
5. `export` writes `<name>.glb` with the atlas embedded.

Status: stages 1, 2 and 4 implemented; 3 talks HTTP but the graph is injected from JSON;
5 writes the atlas but not yet the GLB (see `src/export.rs`).
