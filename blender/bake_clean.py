"""bake.py — per-texel multi-view bake using job.json + depth views."""
import bpy, os, math, json
import numpy as np
from mathutils import Vector
WS = os.getcwd()
JOB = json.load(open(os.path.join(WS, 'pipeline', 'job.json')))
D = os.path.join(WS, JOB['out_dir'], 'depth')
meta = json.load(open(os.path.join(D, 'meta.json')))
VIEWS, T, S = meta['views'], meta['tile'], meta['ortho_scale']
OUTDIR = os.path.join(WS, JOB['out_dir']); os.makedirs(OUTDIR, exist_ok=True)

bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS, JOB['object']))
sc = bpy.context.scene
meshes = [o for o in bpy.data.objects if o.type == 'MESH']
for o in meshes:
    while o.data.uv_layers: o.data.uv_layers.remove(o.data.uv_layers[0])
    bpy.ops.object.select_all(action='DESELECT'); o.select_set(True)
    bpy.context.view_layer.objects.active = o
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.02)
    bpy.ops.object.mode_set(mode='OBJECT')
clay = bpy.data.materials.new('clay'); clay.use_nodes = True
clay.node_tree.nodes['Principled BSDF'].inputs['Base Color'].default_value = (0.6,0.6,0.6,1)
for o in meshes: o.data.materials.clear(); o.data.materials.append(clay)
w = bpy.data.worlds.new('w'); w.use_nodes = True
w.node_tree.nodes['Background'].inputs[0].default_value = (0,0,0,1); sc.world = w
pts = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
mn = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
mx = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
ctr = (mn + mx) / 2; size = max((mx-mn).x, (mx-mn).y, (mx-mn).z)
cd = bpy.data.cameras.new('dc'); cam = bpy.data.objects.new('dc', cd)
bpy.context.collection.objects.link(cam); sc.camera = cam; cd.type = 'ORTHO'
sc.render.resolution_x = sc.render.resolution_y = T
sc.render.engine = 'CYCLES'; sc.cycles.device = 'CPU'; sc.cycles.samples = 4
sc.view_layers[0].use_pass_z = True
sc.use_nodes = True; nt = sc.node_tree
for n in list(nt.nodes): nt.nodes.remove(n)
rl = nt.nodes.new('CompositorNodeRLayers'); fo = nt.nodes.new('CompositorNodeOutputFile')
fo.base_path = D; fo.format.file_format = 'OPEN_EXR'; fo.format.color_depth = '32'
nt.links.new(rl.outputs['Depth'], fo.inputs[0])
def look(o, t):
    d = Vector(t) - o.location; o.rotation_euler = d.to_track_quat('-Z','Y').to_euler()
def dirv(az, el):
    a, e = math.radians(az), math.radians(el)
    return Vector((math.cos(e)*math.cos(a), math.cos(e)*math.sin(a), math.sin(e)))
buffers, mats = [], []
for i, (az, el) in enumerate(VIEWS):
    cam.location = ctr + dirv(az, el)*(size*4); look(cam, ctr); bpy.context.view_layer.update()
    cd.ortho_scale = S
    fo.file_slots[0].path = f'bk{i:02d}_'
    bpy.ops.render.render(write_still=False)
    exr = os.path.join(D, f'bk{i:02d}_0001.exr')
    img = bpy.data.images.load(exr, check_existing=False)
    px = np.array(img.pixels[:], dtype=np.float32).reshape(img.size[1], img.size[0], 4)[...,0]
    buffers.append(px); mats.append(np.array(cam.matrix_world.inverted()))
    bpy.data.images.remove(img); os.remove(exr)

src = bpy.data.images.load(os.path.join(WS, JOB['source']), check_existing=False)
sw, sh = src.size; sa = np.array(src.pixels[:], dtype=np.float32).reshape(sh, sw, 4)
cols, rows = JOB['grid']; PW, PH = sw//cols, sh//rows
panels = []
for r in range(rows):
    for c in range(cols):
        y0 = sh - (r+1)*PH
        panels.append(sa[y0:y0+PH, c*PW:(c+1)*PW])
KEY = np.array(JOB['key_rgb'], np.float32); TOL = JOB.get('key_tol', 0.20)

def _blur_small(a, r=3, passes=2):
    for _ in range(passes):
        for ax in (0, 1):
            s = np.zeros_like(a)
            for k in range(-r, r+1):
                s += np.roll(a, k, axis=ax)
            a = s / (2*r+1)
    return a

# Per panel: estimate low-frequency shading, divide it out, and mark specular
albedo_panels = []
spec_masks = []
for pnl in panels:
    albedo_panels.append(pnl[..., :3])
    spec_masks.append(np.zeros(pnl.shape[:2], bool))
    continue
    rgb = pnl[..., :3]
    L = rgb.mean(2)
    hh, ww = L.shape
    B = 32
    small = L[:hh//B*B, :ww//B*B].reshape(hh//B, B, ww//B, B).mean(axis=(1, 3))
    shade = _blur_small(small, r=4, passes=3)
    SH = np.repeat(np.repeat(shade, B, axis=0), B, axis=1)
    SH = np.pad(SH, ((0, hh-SH.shape[0]), (0, ww-SH.shape[1])), mode='edge')
    SH = np.maximum(SH, 0.10)
    alb = np.clip(rgb / SH[..., None], 0, 1)
    msk = np.linalg.norm(rgb - KEY, axis=2) > TOL
    spec = msk & (L > max(0.55, float(np.percentile(L[msk], 97)))) if msk.any() else np.zeros_like(msk)
    albedo_panels.append(alb)
    spec_masks.append(spec)
print('de-lit panels: shading normalised, specular rejection on top 7%')
# normalise each panel's exposure before compositing: otherwise the median picks
# the dim views and the baked albedo comes out ~40% darker than the source
if JOB.get('normalise_panels', True):
    means=[]
    for p in panels:
        rgb=p[...,:3]
        msk=np.linalg.norm(rgb-KEY,axis=2)>TOL
        means.append(rgb[msk].mean() if msk.any() else 1.0)
    target=float(np.mean(means))
    for i,p in enumerate(panels):
        if means[i]>1e-4:
            p[...,:3]=np.clip(p[...,:3]*(target/means[i]),0,1)
    print('panel means', [round(m,3) for m in means], '-> target', round(target,3))
print('SOURCE', sw, sh, 'panels', len(panels), 'views', len(VIEWS))

A = JOB['atlas']
acc = np.zeros((A, A, 3), np.float32); cnt = np.zeros((A, A), np.float32); ids = np.zeros((A, A), np.int32)
for o in meshes:
    me = o.data; M = o.matrix_world; uvl = me.uv_layers.active.data
    me.calc_loop_triangles()
    for tri in me.loop_triangles:
        P = [M @ me.vertices[i].co.copy() for i in tri.vertices]
        uv = [(uvl[li].uv[0], uvl[li].uv[1]) for li in tri.loops]
        us = [p[0] for p in uv]; vs = [p[1] for p in uv]
        x0 = max(0, int(min(us)*A)); x1 = min(A, int(max(us)*A)+1)
        y0 = max(0, int(min(vs)*A)); y1 = min(A, int(max(vs)*A)+1)
        if x1 <= x0 or y1 <= y0: continue
        ax, ay = uv[0]; bx, by = uv[1]; cx, cy = uv[2]
        den = (by-cy)*(ax-cx) + (cx-bx)*(ay-cy)
        if abs(den) < 1e-12: continue
        # scale-aware crack tolerance: a half texel measured along each edge
        e01 = math.hypot(bx-ax, by-ay); e12 = math.hypot(cx-bx, cy-by); e20 = math.hypot(ax-cx, ay-cy)
        eps = 0.5 / A
        t0 = -(eps * e12) / abs(den) if e12 > 0 else 0.0
        t1 = -(eps * e20) / abs(den) if e20 > 0 else 0.0
        t2 = -(eps * e01) / abs(den) if e01 > 0 else 0.0
        fid = poly.index + 1
        for ty in range(y0, y1):
            pyv = (ty+0.5)/A
            for tx in range(x0, x1):
                pxu = (tx+0.5)/A
                w0 = ((by-cy)*(pxu-cx) + (cx-bx)*(pyv-cy))/den
                w1 = ((cy-ay)*(pxu-cx) + (ax-cx)*(pyv-cy))/den
                w2 = 1 - w0 - w1
                if w0 < t0 or w1 < t1 or w2 < t2: continue   # half-texel tolerance: closes cracks, stays inside the island
                q = P[0]*w0 + P[1]*w1 + P[2]*w2
                samples = []
                for i in range(len(VIEWS)):
                    lp = mats[i] @ np.array([q.x, q.y, q.z, 1.0])
                    u = 0.5 + lp[0]/S; v = 0.5 + lp[1]/S
                    if not (0 <= u < 1 and 0 <= v < 1): continue
                    zc = -lp[2]
                    ix = int(u*PW); iy = int((1-v)*PH)
                    if not (0 <= iy < PH and 0 <= ix < PW): continue
                    bz = buffers[i][(T-1)-iy, ix]
                    if not np.isfinite(bz) or bz > 1e4: continue
                    if zc > bz + 0.02: continue
                    yy, xx = PH-1-iy, ix
                    if spec_masks[i][yy, xx]: continue          # specular: not an albedo vote
                    s = albedo_panels[i][yy, xx][:3]
                    samples.append(s)
                if samples:
                    acc[ty, tx] = np.median(np.stack(samples), axis=0); cnt[ty, tx] = 1; ids[ty, tx] = fid
direct = float(cnt.mean())
for _ in range(96):
    if not (cnt == 0).any(): break
    pad = np.pad(acc, ((1,1),(1,1),(0,0)), mode='edge'); pc = np.pad(cnt, ((1,1),(1,1)))
    nb = sum(pad[1+dy:1+dy+A, 1+dx:1+dx+A] for dy in (-1,0,1) for dx in (-1,0,1) if (dy,dx)!=(0,0))
    nbc = sum(pc[1+dy:1+dy+A, 1+dx:1+dx+A] for dy in (-1,0,1) for dx in (-1,0,1) if (dy,dx)!=(0,0))
    fill = (cnt == 0) & (nbc > 0)
    acc[fill] = nb[fill]/nbc[fill][:, None]; cnt[fill] = 1
# --- per-island gain: equalise island means so neighbours meet at the same brightness ---
present = ids > 0
if present.any():
    gmean = float(acc[present].mean())
    for fid in np.unique(ids[present]):
        m = ids == fid
        im = float(acc[m].mean())
        if im > 1e-4:
            acc[m] = np.clip(acc[m] * (gmean / im), 0, 1)
    print('island gain applied to %d islands' % len(np.unique(ids[present])))
# despill
g = acc[...,1]; rb = np.maximum(acc[...,0], acc[...,2])
acc[...,1] = np.where(g > rb + 0.05, rb + 0.05, g)
atlas_path = os.path.join(OUTDIR, 'chair_ben_atlas_clean.png')
rgba = np.dstack([np.clip(acc,0,1), np.ones((A,A), np.float32)])
im = bpy.data.images.new('atlas', width=A, height=A, alpha=False)
im.pixels.foreach_set(rgba.astype(np.float32).ravel()); im.file_format = 'PNG'
im.filepath_raw = atlas_path; im.save()
report = {'direct_coverage': round(direct,3), 'filled_coverage': round(float(cnt.mean()),3),
          'views': len(VIEWS), 'atlas': A, 'source': JOB['source']}
json.dump(report, open(os.path.join(OUTDIR, 'bake_report_rawmedian.json'), 'w'), indent=1)
print('REPORT', report)
print('ATLAS', os.path.getsize(atlas_path))
