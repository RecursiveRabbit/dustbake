"""prep.py — env DIR: normalise UVs into 0..1 and export model_uv.glb."""
import bpy, os
WS=os.getcwd(); D=os.environ['DIR']
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,D,'model.glb'))
# Multiple parts each unwrapped into 0..1 would overlap in the atlas. Join first.
meshes=[o for o in bpy.data.objects if o.type=='MESH']
if len(meshes)>1:
    bpy.ops.object.select_all(action='DESELECT')
    for o in meshes: o.select_set(True)
    bpy.context.view_layer.objects.active=meshes[0]
    bpy.ops.object.join()
    print(f'joined {len(meshes)} parts into one mesh')
    meshes=[bpy.context.view_layer.objects.active]
# glTF import splits vertices per face (flat shading), so smart_project sees every
# triangle as its own island: a jigsaw of 2,572 islands covering 0.6% of the atlas.
# Weld coplanar duplicates first; the UV area then goes 0.57% -> 63% on the LastToll ship.
import bmesh
for o in [x for x in bpy.data.objects if x.type=='MESH']:
    size=max(o.dimensions) if len(o.dimensions) else 1.0
    dist=max(size*1e-5, 1e-5)
    bm=bmesh.new(); bm.from_mesh(o.data)
    n0=len(bm.verts)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dist)
    # Some source GLBs carry box walls with normals+winding pointing INTO the
    # solid (the 2026-12-25 waystation batch): the planner/bake facing tests then
    # treat every outer face as back-facing and finish shades the mesh inside
    # out. Recalculate consistent outward normals per welded island before the
    # UV unwrap/export. (geom::load in Rust applies the same repair as a guard.)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(o.data); bm.free(); o.data.update()
    print(f'welded {n0} -> {len(o.data.vertices)} verts (dist {dist:.5f}), normals recalculated')
for o in [x for x in bpy.data.objects if x.type=='MESH']:
    uv=o.data.uv_layers.active
    # A box projection (UVs far outside 0..1) leaves faces overlapping: scaling it
    # into 0..1 keeps the overlap and each face samples another face's texture.
    # Always unwrap for real.
    bpy.ops.object.select_all(action='DESELECT'); o.select_set(True); bpy.context.view_layer.objects.active=o
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
    while o.data.uv_layers: o.data.uv_layers.remove(o.data.uv_layers[0])
    bpy.ops.uv.smart_project(angle_limit=1.15, island_margin=0.002)
    bpy.ops.object.mode_set(mode='OBJECT'); uv=o.data.uv_layers.active
    if uv is None:
        bpy.ops.object.select_all(action='DESELECT'); o.select_set(True); bpy.context.view_layer.objects.active=o
        bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.uv.smart_project(angle_limit=1.15, island_margin=0.002)
        bpy.ops.object.mode_set(mode='OBJECT'); uv=o.data.uv_layers.active
    us=[d.uv[0] for d in uv.data]; vs=[d.uv[1] for d in uv.data]
    u0,u1,v0,v1=min(us),max(us),min(vs),max(vs)
    du,dv=max(u1-u0,1e-9),max(v1-v0,1e-9)
    print(f'UV before: u {u0:.2f}..{u1:.2f} v {v0:.2f}..{v1:.2f}')
    if u0< -0.001 or u1>1.001 or v0< -0.001 or v1>1.001:
        s=0.98/max(du,dv)
        for d in uv.data:
            d.uv=(0.01+(d.uv[0]-u0)*s, 0.01+(d.uv[1]-v0)*s)
        print('UV normalised into 0..1')
bpy.ops.export_scene.gltf(filepath=os.path.join(WS,D,'model_uv.glb'), export_format='GLB')
print('PREP_DONE')
