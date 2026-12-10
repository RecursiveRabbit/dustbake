"""views.py — depth views for the object in pipeline/job.json. Writes tiles + meta."""
import bpy, os, sys, math, json
import numpy as np
from mathutils import Vector
WS = os.getcwd()
JOB = json.load(open(os.path.join(WS, open(os.path.join(WS,'pipeline','job_path.txt')).read().strip())))
OUT = os.path.join(WS, JOB['out_dir'], 'depth')
os.makedirs(OUT, exist_ok=True)

def golden(n, lo, hi):
    out = []
    for i in range(n):
        z = 1 - 2 * (i + 0.5) / n
        el = math.degrees(math.asin(z))
        el = lo + (el + 90.0) * (hi - lo) / 180.0
        out.append((round((i * 137.507) % 360, 1), round(el, 1)))
    return out

VIEWS = [tuple(v) for v in JOB['view_list']] if JOB.get('view_list') else golden(JOB['views'], *JOB['elev_range'])
json.dump(VIEWS, open(os.path.join(OUT, 'views.json'), 'w'))

bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS, JOB['object']))
sc = bpy.context.scene
meshes = [o for o in bpy.data.objects if o.type == 'MESH']
clay = bpy.data.materials.new('clay'); clay.use_nodes = True
clay.node_tree.nodes['Principled BSDF'].inputs['Base Color'].default_value = (0.6, 0.6, 0.6, 1)
for o in meshes: o.data.materials.clear(); o.data.materials.append(clay)
w = bpy.data.worlds.new('w'); w.use_nodes = True
w.node_tree.nodes['Background'].inputs[0].default_value = (0, 0, 0, 1); sc.world = w
pts = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
mn = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
mx = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
ctr = (mn + mx) / 2; size = max((mx - mn).x, (mx - mn).y, (mx - mn).z)
cd = bpy.data.cameras.new('dc'); cam = bpy.data.objects.new('dc', cd)
bpy.context.collection.objects.link(cam); sc.camera = cam; cd.type = 'ORTHO'
T = JOB['tile']; sc.render.resolution_x = sc.render.resolution_y = T
sc.render.engine = 'CYCLES'; sc.cycles.device = 'CPU'; sc.cycles.samples = 4
sc.view_layers[0].use_pass_z = True
sc.use_nodes = True; nt = sc.node_tree
for n in list(nt.nodes): nt.nodes.remove(n)
rl = nt.nodes.new('CompositorNodeRLayers'); fo = nt.nodes.new('CompositorNodeOutputFile')
fo.base_path = OUT; fo.format.file_format = 'OPEN_EXR'; fo.format.color_depth = '32'
nt.links.new(rl.outputs['Depth'], fo.inputs[0])
def look(o, t):
    d = Vector(t) - o.location; o.rotation_euler = d.to_track_quat('-Z', 'Y').to_euler()
def dirv(az, el):
    a, e = math.radians(az), math.radians(el)
    return Vector((math.cos(e)*math.cos(a), math.cos(e)*math.sin(a), math.sin(e)))
need = []
for az, el in VIEWS:
    cam.location = ctr + dirv(az, el)*(size*4); look(cam, ctr); bpy.context.view_layer.update()
    R = cam.matrix_world.to_3x3(); right = R @ Vector((1,0,0)); up = R @ Vector((0,1,0))
    xs = [(p-cam.location).dot(right) for p in pts]; ys = [(p-cam.location).dot(up) for p in pts]
    need.append(max(max(xs)-min(xs), max(ys)-min(ys)))
S = max(need) * JOB.get('fit', 1.22)
json.dump({'ortho_scale': S, 'tile': T, 'views': VIEWS, 'center': list(ctr), 'size': size},
          open(os.path.join(OUT, 'meta.json'), 'w'))
for i, (az, el) in enumerate(VIEWS):
    cam.location = ctr + dirv(az, el)*(size*4); look(cam, ctr); bpy.context.view_layer.update()
    cd.ortho_scale = S
    fo.file_slots[0].path = f'v{i:02d}_'
    bpy.ops.render.render(write_still=False)
    exr = os.path.join(OUT, f'v{i:02d}_0001.exr')
    img = bpy.data.images.load(exr, check_existing=False)
    px = np.array(img.pixels[:], dtype=np.float32).reshape(img.size[1], img.size[0], 4)[..., 0]
    obj = np.isfinite(px) & (px > 1e-6) & (px < 1e4)
    lo, hi = float(px[obj].max()), float(px[obj].min())
    if lo-hi < 1e-4: hi = lo-1e-4
    zn = np.where(obj, np.clip((lo-px)/(lo-hi), 0, 1), 0.0)
    p = os.path.join(OUT, f'v{i:02d}.png')
    rgba = np.dstack([zn, zn, zn, np.ones_like(zn)]).astype(np.float32).ravel()
    im = bpy.data.images.new(f'v{i}', width=T, height=T, alpha=False, float_buffer=True)
    im.pixels.foreach_set(rgba); im.file_format = 'PNG'
    sc.render.image_settings.color_depth = '16'
    im.filepath_raw = p; im.save()
    bpy.data.images.remove(im); bpy.data.images.remove(img); os.remove(exr)
print('VIEWS_DONE', len(VIEWS), 'S', round(S, 3))
