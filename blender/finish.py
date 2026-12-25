"""finish.py — env DIR: textured GLB + four 3/4 stills + turntable frames.

Camera framing is fitted from the object's own robust bbox at every scale
(dustbake issue #1 / class A): no absolute clip or fixed distance, and the
margin/aspect policy is written to finish.json (which run.json carries).
"""
import bpy, os, math, json
import numpy as np
from mathutils import Vector

WS=os.getcwd(); D=os.environ['DIR']
atlas=os.environ.get('FINISH_ATLAS','atlas.png')
MARGIN=float(os.environ.get('FINISH_MARGIN','1.15'))
ASPECT_ON=(os.environ.get('FINISH_ASPECT_POLICY','on').lower() not in ('0','off','false','no'))
POLICY="side 2:1, front/back 1:1, near-cubic 1:1"

bpy.ops.wm.read_factory_settings(use_empty=True)
# Must be the same mesh the bake used: the unwrapped one. Loading the original
# applies the atlas to a different UV layout.
_mesh = os.path.join(WS,D,'model_uv.glb')
if not os.path.exists(_mesh): _mesh = os.path.join(WS,D,'model.glb')
print('FINISH_MESH', os.path.basename(_mesh))
# Flat face normals: the low-poly sources carry averaged/smooth vertex normals across sharp
# edges; under the finish lights that interpolation produced a shading terminator / zigzag
# shadow across the coplanar quad's triangle diagonal as the turntable rotated. Evans 2026-12-21:
# flat shading "huge improvement". (Model texturing/bake is untouched; this is render normals.)
bpy.ops.import_scene.gltf(filepath=_mesh, import_shading="FLAT")
ms=[o for o in bpy.data.objects if o.type=='MESH']
m=bpy.data.materials.new('baked'); m.use_nodes=True; nt=m.node_tree
b=nt.nodes['Principled BSDF']; b.inputs['Roughness'].default_value=0.85; b.inputs['Metallic'].default_value=0.0
if 'Specular IOR Level' in b.inputs: b.inputs['Specular IOR Level'].default_value=0.15
tx=nt.nodes.new('ShaderNodeTexImage'); tx.interpolation='Linear'
tx.image=bpy.data.images.load(os.path.join(WS,D,atlas), check_existing=False)
tx.image.pack()
nt.links.new(tx.outputs['Color'], b.inputs['Base Color'])
for o in ms: o.data.materials.clear(); o.data.materials.append(m)
bpy.ops.export_scene.gltf(filepath=os.path.join(WS,D,'model_textured.glb'), export_format='GLB')
print('FINISH: wrote', os.path.join(D,'model_textured.glb'))

# Robust bbox: welded connected components (parts) vote once each, then AABB
# adjacency clusters keep the main union and trim only far outlier clusters
# (th-p9a: 1396 lettering vertices on a 1780-vertex freight pod collapsed the
# frame onto the lettering). Shared rule with src/geom.rs.
pts=[]; comps=[]
for o in ms:
    vs=o.data.vertices; nv=len(vs); mw=o.matrix_world
    if nv == 0: continue
    parent=list(range(nv))
    def find(x):
        while parent[x] != x:
            parent[x]=parent[parent[x]]; x=parent[x]
        return x
    def union(a,b):
        ra=find(a); rb=find(b)
        if ra != rb: parent[rb]=ra
    world=[]
    weld={}
    for i, v in enumerate(vs):
        p=mw @ v.co
        world.append((p.x,p.y,p.z))
        key=(round(p.x/1e-5), round(p.y/1e-5), round(p.z/1e-5))
        if key in weld: union(weld[key], i)
        else: weld[key]=i
    edges=o.data.edges
    if len(edges):
        for e in edges: union(e.vertices[0], e.vertices[1])
    elif len(o.data.polygons):
        for poly in o.data.polygons:
            pv=poly.vertices
            if len(pv) > 1:
                for k in pv[1:]: union(pv[0], k)
    else:
        for k in range(1, nv): union(0, k)
    by_root={}
    for i, p in enumerate(world):
        idx=len(pts); pts.append(p)
        by_root.setdefault(find(i), []).append(idx)
    for idxs in by_root.values(): comps.append(idxs)
arr=np.asarray(pts, dtype=np.float64)
def _bounds_of(ids):
    a=arr[ids]
    return a.min(axis=0), a.max(axis=0)
bounds_info=None
if len(arr) >= 16 and comps:
    boxes=[_bounds_of(c) for c in comps]
    def _ext(box): return box[1]-box[0]
    def _diag(box): return float(np.linalg.norm(_ext(box)))
    def _maxext(box): return float(np.max(_ext(box)))
    def _volume(box):
        e=np.maximum(_ext(box), 1e-9)
        return float(e[0]*e[1]*e[2])
    def _gap(a,b):
        # symmetric Chebyshev AABB gap: max over axes, 0 when boxes overlap
        return float(np.max(np.maximum(0.0, np.maximum(b[0]-a[1], a[0]-b[1]))))
    def _ubox(a,b):
        return np.minimum(a[0],b[0]), np.maximum(a[1],b[1])
    main_i=max(range(len(comps)), key=lambda i: (_volume(boxes[i]), _diag(boxes[i])))
    tol=0.05*_maxext(boxes[main_i])
    nc=len(comps); cpar=list(range(nc))
    def cfind(x):
        while cpar[x] != x:
            cpar[x]=cpar[cpar[x]]; x=cpar[x]
        return x
    def cunion(a,b):
        ra=cfind(a); rb=cfind(b)
        if ra != rb: cpar[rb]=ra
    for i in range(nc):
        for j in range(i+1, nc):
            if _gap(boxes[i], boxes[j]) <= tol: cunion(i,j)
    groups={}
    for i in range(nc): groups.setdefault(cfind(i), []).append(i)
    main_root=cfind(main_i)
    kept=list(groups.get(main_root, [main_i]))
    core_min, core_max = boxes[main_i]
    for i in kept:
        if i != main_i:
            core_min, core_max = _ubox((core_min,core_max), boxes[i])
    others=sorted([ids for r,ids in groups.items() if r != main_root], key=lambda ids: ids[0])
    while others:
        changed=False; rest=[]
        for ids in others:
            gb=boxes[ids[0]]
            for i in ids[1:]: gb=_ubox(gb, boxes[i])
            outlier=max(0.5*_diag((core_min,core_max)), 4.0*tol)
            if _gap((core_min,core_max), gb) <= outlier:
                kept.extend(ids); core_min, core_max = _ubox((core_min,core_max), gb); changed=True
            else:
                rest.append(ids)
        others=rest
        if not changed or not others: break
    core=np.concatenate([arr[comps[i]] for i in sorted(set(kept))], axis=0) if kept else arr
    raw_min=arr.min(axis=0); raw_max=arr.max(axis=0)
    bounds_info={
        'raw_size': [float(x) for x in (raw_max-raw_min)],
        'kept_size': [float(core_max[k]-core_min[k]) for k in range(3)],
        'parts': nc, 'clusters': len(groups), 'kept_parts': len(set(kept)),
        'dropped_parts': nc-len(set(kept)),
    }
    print('FINISH_BOUNDS', bounds_info)
else:
    core=arr
raw_min=arr.min(axis=0); raw_max=arr.max(axis=0)
mn=core.min(axis=0); mx=core.max(axis=0)
ctr=Vector(((mn[0]+mx[0])/2.0, (mn[1]+mx[1])/2.0, (mn[2]+mx[2])/2.0))
ext=mx-mn
size=max(float(ext[0]), float(ext[1]), float(ext[2]))
raw_ext=raw_max-raw_min
raw_size=max(float(raw_ext[0]), float(raw_ext[1]), float(raw_ext[2]))
size_safe=size if size>1e-9 else 1.0
raw_safe=raw_size if raw_size>1e-9 else 1.0
dist=raw_safe*4.0
clip_start=max(dist-raw_safe*2.0, raw_safe*1e-4)
clip_end=dist+raw_safe*2.0
core_vecs=[Vector((float(x),float(y),float(z))) for x,y,z in core]

def aspect_for(fwd, extents):
    if not ASPECT_ON: return 1.0
    ax=max(range(3), key=lambda k: extents[k])
    lo=min(extents)
    if lo <= 0 or extents[ax] / lo < 1.25: return 1.0
    f=(fwd.x, fwd.y, fwd.z)
    l=math.sqrt(f[0]*f[0]+f[1]*f[1]+f[2]*f[2]) or 1.0
    return 1.0 if abs(f[ax])/l >= 0.5 else 2.0

def fit_view(az, el, aspect):
    a=math.radians(az); e=math.radians(el)
    d=Vector((math.cos(e)*math.cos(a), math.sin(e), math.cos(e)*math.sin(a)))
    bdir=Vector((d.x, -d.z, d.y))
    cam.location=ctr + bdir*dist
    cam.rotation_euler=(ctr-cam.location).to_track_quat('-Z','Y').to_euler()
    bpy.context.view_layer.update()
    R=cam.matrix_world.to_3x3()
    right=R @ Vector((1,0,0)); up=R @ Vector((0,1,0))
    xs=[(p-cam.location).dot(right) for p in core_vecs]
    ys=[(p-cam.location).dot(up) for p in core_vecs]
    dx=max(xs)-min(xs) if xs else size_safe
    dy=max(ys)-min(ys) if ys else size_safe
    dx=max(dx, 1e-6); dy=max(dy, 1e-6)
    width_m=max(dx, dy*aspect)*MARGIN
    height_m=width_m/aspect
    fill=min(1.0, max(0.0, (dx*dy)/(width_m*height_m)))
    return width_m, height_m, fill

sc=bpy.context.scene; sc.render.engine='CYCLES'; sc.cycles.use_denoising=False
sc.render.resolution_percentage=100
sc.cycles.samples=64
sc.view_settings.view_transform='Standard'   # AgX desaturates: vivid albedo renders brown
sc.view_settings.look='None'
sc.view_settings.exposure=float(os.environ.get('EXPOSURE','0.0'))
sc.world=bpy.data.worlds.new('w'); sc.world.use_nodes=True
sc.world.node_tree.nodes['Background'].inputs[0].default_value=(0.06,0.06,0.07,1)
def light(loc,e,sz):
    ld=bpy.data.lights.new('L','AREA'); ld.energy=e; ld.size=sz
    ob=bpy.data.objects.new('L',ld); bpy.context.collection.objects.link(ob); ob.location=Vector(loc)
    ob.rotation_euler=(ctr-ob.location).to_track_quat('-Z','Y').to_euler()
light((ctr.x+2*raw_safe, ctr.y-2*raw_safe, ctr.z+2*raw_safe), 55*raw_safe*raw_safe, raw_safe)
light((ctr.x-2*raw_safe, ctr.y-raw_safe, ctr.z+raw_safe), 18*raw_safe*raw_safe, raw_safe*1.5)
cam_d=bpy.data.cameras.new('c'); cam=bpy.data.objects.new('c',cam_d); bpy.context.collection.objects.link(cam); sc.camera=cam
cam_d.type='ORTHO'; cam_d.sensor_fit='HORIZONTAL'
cam_d.clip_start=clip_start; cam_d.clip_end=clip_end
view_meta=[]
for az in (45,135,225,315):
    a=math.radians(az); e=math.radians(18)
    dir0=Vector((math.cos(e)*math.cos(a), math.sin(e), math.cos(e)*math.sin(a)))
    fwd_blender=Vector((dir0.x, -dir0.z, dir0.y))  # from center toward camera; fwd is opposite
    aspect=aspect_for(-fwd_blender, ext)
    width_m, height_m, fill = fit_view(az, 18, aspect)
    cam_d.ortho_scale=width_m
    sc.render.resolution_x=int(round(1000*aspect)); sc.render.resolution_y=1000
    bpy.context.view_layer.update()
    sc.render.filepath=os.path.join(WS,D,f'view_{az:03d}.png')
    bpy.ops.render.render(write_still=True)
    view_meta.append({
        'az': az, 'el': 18, 'aspect': aspect, 'width_m': width_m, 'height_m': height_m,
        'fill': fill, 'resolution': [sc.render.resolution_x, sc.render.resolution_y],
        'pos': [cam.location.x, cam.location.y, cam.location.z],
        'rotation_euler': [cam.rotation_euler.x, cam.rotation_euler.y, cam.rotation_euler.z],
        'ortho_scale': cam_d.ortho_scale, 'clip_start': clip_start, 'clip_end': clip_end,
    })
    print('FINISH_VIEW', az, 'aspect', aspect, 'fill', round(fill,3), 'size', sc.render.resolution_x, sc.render.resolution_y)

spin=os.path.join(WS,D,'spin'); os.makedirs(spin, exist_ok=True)
sc.render.resolution_x=400; sc.render.resolution_y=400; sc.cycles.samples=24
for o in ms: o.rotation_mode='XYZ'
a=math.radians(30); e=math.radians(20)
d=Vector((math.cos(e)*math.cos(a), math.sin(e), math.cos(e)*math.sin(a)))
bdir=Vector((d.x, -d.z, d.y))
cam.location=ctr + bdir*dist
cam.rotation_euler=(ctr-cam.location).to_track_quat('-Z','Y').to_euler()
# The turntable rotates around Z: fit the bounding sphere so every frame stays in.
diag=math.sqrt(float(ext[0]*ext[0]+ext[1]*ext[1]+ext[2]*ext[2])) or size_safe
cam_d.ortho_scale=diag*MARGIN
cam_d.clip_start=clip_start; cam_d.clip_end=clip_end
bpy.context.view_layer.update()
# Rotate around the bbox centre, NOT each mesh's own origin: an asset whose origin is
# far from its bbox (LastToll: 672 m hull, off-centre origin) swung off to the right.
pivot=bpy.data.objects.new('spin_pivot', None)
bpy.context.collection.objects.link(pivot)
pivot.location=ctr
bpy.context.view_layer.update()
for o in ms:
    o.parent=pivot
    o.matrix_parent_inverse=pivot.matrix_world.inverted()
bpy.context.view_layer.update()
for i in range(48):
    ang=2*math.pi*i/48
    pivot.rotation_euler[2]=ang
    bpy.context.view_layer.update()
    sc.render.filepath=os.path.join(spin,'f%03d.png'%i)
    bpy.ops.render.render(write_still=True)
print('FINISH_DONE')
finish_meta={
    'bbox': {'min':[float(x) for x in mn], 'max':[float(x) for x in mx], 'size': float(size),
             'center':[float(ctr.x), float(ctr.y), float(ctr.z)]},
    'raw_bbox': {'min':[float(x) for x in raw_min], 'max':[float(x) for x in raw_max], 'size': float(raw_size)},
    'bounds': bounds_info,
    'margin': MARGIN, 'policy': POLICY,
    'clip': {'start': clip_start, 'end': clip_end, 'distance': dist},
    'views': view_meta,
    'spin': {'resolution': [400,400], 'ortho_scale': cam_d.ortho_scale, 'frames': 48},
}
json.dump(finish_meta, open(os.path.join(WS,D,'finish.json'),'w'), indent=2)
print('FINISH_META', os.path.join(D,'finish.json'))
