#!/usr/bin/env python3
"""blend_to_glb.py IN.blend OUT.glb — a real headless Blender import/export.

Run with the bpy interpreter (DUSTBAKE_BPY, default /home/sexton/blender/venv/bin/python).
Exports the file's MESH objects as one GLB so the Dustbake pipeline can bake it. Cameras
and lights are not exported; prep.py will join the parts and unwrap.
"""
import os
import sys

import bpy


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: blend_to_glb.py IN.blend OUT.glb", file=sys.stderr)
        return 2
    src, out = sys.argv[1], sys.argv[2]
    bpy.ops.wm.open_mainfile(filepath=src)
    meshes = [o for o in bpy.data.objects if o.type == "MESH"]
    if not meshes:
        print("blend_to_glb: the file contains no mesh objects", file=sys.stderr)
        return 3
    bpy.ops.object.select_all(action="DESELECT")
    for obj in meshes:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = meshes[0]
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    bpy.ops.export_scene.gltf(filepath=out, export_format="GLB", use_selection=True)
    if not os.path.isfile(out) or os.path.getsize(out) == 0:
        print("blend_to_glb: export produced no file", file=sys.stderr)
        return 5
    print("BLEND_TO_GLB_DONE", out, os.path.getsize(out), "bytes", len(meshes), "mesh object(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
