import bpy, os
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(os.getcwd(),os.environ.get('GLB','out/miner/model.glb')))
for o in [x for x in bpy.data.objects if x.type=='MESH']:
    uv=o.data.uv_layers.active
    if not uv: print('NO UV'); continue
    us=[d.uv[0] for d in uv.data]; vs=[d.uv[1] for d in uv.data]
    area=0.0
    for p in o.data.polygons:
        li=list(p.loop_indices)
        a=uv.data[li[0]].uv; b=uv.data[li[1]].uv; c=uv.data[li[2]].uv
        area+=abs((b[0]-a[0])*(c[1]-a[1])-(c[0]-a[0])*(b[1]-a[1]))/2
    print(f'UVCOUNT {len(us)} u {min(us):.3f}..{max(us):.3f} v {min(vs):.3f}..{max(vs):.3f} total_uv_area {area:.4f}')
