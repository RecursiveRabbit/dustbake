"""single_view.py — one atlas per source panel + UV face-border map."""
import bpy, os, math, json
import numpy as np
from mathutils import Vector
WS=os.getcwd()
JOB=json.load(open(os.path.join(WS,'pipeline','job.json')))
D=os.path.join(WS,JOB['out_dir'],'depth')
meta=json.load(open(os.path.join(D,'meta.json')))
VIEWS,T,S=meta['views'],meta['tile'],meta['ortho_scale']
OUT=os.path.join(WS,JOB['out_dir'],'single'); os.makedirs(OUT,exist_ok=True)
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,JOB['object']))
sc=bpy.context.scene; ms=[o for o in bpy.data.objects if o.type=='MESH']
for o in ms:
    while o.data.uv_layers: o.data.uv_layers.remove(o.data.uv_layers[0])
    bpy.ops.object.select_all(action='DESELECT'); o.select_set(True); bpy.context.view_layer.objects.active=o
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.02)
    bpy.ops.object.mode_set(mode='OBJECT')
# UV edge list for the border map
edges=[]
for o in ms:
    me=o.data; uvl=me.uv_layers.active.data
    for poly in me.polygons:
        li=list(poly.loop_indices)
        for k in range(len(li)):
            a=uvl[li[k]].uv; b=uvl[li[(k+1)%len(li)]].uv
            edges.append([[a[0],a[1]],[b[0],b[1]]])
json.dump(edges, open(os.path.join(OUT,'uv_edges.json'),'w'))
print('uv edges', len(edges))
clay=bpy.data.materials.new('clay'); clay.use_nodes=True
clay.node_tree.nodes['Principled BSDF'].inputs['Base Color'].default_value=(0.6,0.6,0.6,1)
for o in ms: o.data.materials.clear(); o.data.materials.append(clay)
w=bpy.data.worlds.new('w'); w.use_nodes=True
w.node_tree.nodes['Background'].inputs[0].default_value=(0,0,0,1); sc.world=w
pts=[o.matrix_world @ Vector(c) for o in ms for c in o.bound_box]
mn=Vector((min(p.x for p in pts),min(p.y for p in pts),min(p.z for p in pts)))
mx=Vector((max(p.x for p in pts),max(p.y for p in pts),max(p.z for p in pts)))
ctr=(mn+mx)/2; size=max((mx-mn).x,(mx-mn).y,(mx-mn).z)
cd=bpy.data.cameras.new('dc'); cam=bpy.data.objects.new('dc',cd)
bpy.context.collection.objects.link(cam); sc.camera=cam; cd.type='ORTHO'
sc.render.resolution_x=sc.render.resolution_y=T
sc.render.engine='CYCLES'; sc.cycles.device='CPU'; sc.cycles.samples=4
sc.view_layers[0].use_pass_z=True
sc.use_nodes=True; nt=sc.node_tree
for n in list(nt.nodes): nt.nodes.remove(n)
rl=nt.nodes.new('CompositorNodeRLayers'); fo=nt.nodes.new('CompositorNodeOutputFile')
fo.base_path=D; fo.format.file_format='OPEN_EXR'; fo.format.color_depth='32'
nt.links.new(rl.outputs['Depth'], fo.inputs[0])
def look(o,t):
    d=Vector(t)-o.location; o.rotation_euler=d.to_track_quat('-Z','Y').to_euler()
def dirv(az,el):
    a,e=math.radians(az),math.radians(el)
    return Vector((math.cos(e)*math.cos(a), math.cos(e)*math.sin(a), math.sin(e)))
buffers=[]; mats=[]
for i,(az,el) in enumerate(VIEWS):
    cam.location=ctr+dirv(az,el)*(size*4); look(cam,ctr); bpy.context.view_layer.update()
    cd.ortho_scale=S
    fo.file_slots[0].path=f'sv{i:02d}_'
    bpy.ops.render.render(write_still=False)
    exr=os.path.join(D,f'sv{i:02d}_0001.exr')
    img=bpy.data.images.load(exr, check_existing=False)
    px=np.array(img.pixels[:],dtype=np.float32).reshape(img.size[1],img.size[0],4)[...,0]
    buffers.append(px); mats.append(np.array(cam.matrix_world.inverted()))
    bpy.data.images.remove(img); os.remove(exr)
A=JOB['atlas']
# texel table: (tx, ty, x,y,z)
TX=[]; TY=[]; QX=[]; QY=[]; QZ=[]
for o in ms:
    me=o.data; M=o.matrix_world; uvl=me.uv_layers.active.data
    me.calc_loop_triangles()
    for tri in me.loop_triangles:
        P=[M @ me.vertices[i].co.copy() for i in tri.vertices]
        uv=[(uvl[li].uv[0],uvl[li].uv[1]) for li in tri.loops]
        us=[p[0] for p in uv]; vs=[p[1] for p in uv]
        x0=max(0,int(min(us)*A)); x1=min(A,int(max(us)*A)+1)
        y0=max(0,int(min(vs)*A)); y1=min(A,int(max(vs)*A)+1)
        if x1<=x0 or y1<=y0: continue
        ax,ay=uv[0]; bx,by=uv[1]; cx,cy=uv[2]
        den=(by-cy)*(ax-cx)+(cx-bx)*(ay-cy)
        if abs(den)<1e-12: continue
        e01=math.hypot(bx-ax,by-ay); e12=math.hypot(cx-bx,cy-by); e20=math.hypot(ax-cx,ay-cy)
        eps=0.5/A
        t0=-(eps*e12)/abs(den) if e12>0 else 0.0
        t1=-(eps*e20)/abs(den) if e20>0 else 0.0
        t2=-(eps*e01)/abs(den) if e01>0 else 0.0
        for ty in range(y0,y1):
            pyv=(ty+0.5)/A
            for tx in range(x0,x1):
                pxu=(tx+0.5)/A
                w0=((by-cy)*(pxu-cx)+(cx-bx)*(pyv-cy))/den
                w1=((cy-ay)*(pxu-cx)+(ax-cx)*(pyv-cy))/den
                w2=1-w0-w1
                if w0<t0 or w1<t1 or w2<t2: continue
                q=P[0]*w0+P[1]*w1+P[2]*w2
                TX.append(tx); TY.append(ty); QX.append(q.x); QY.append(q.y); QZ.append(q.z)
TX=np.array(TX); TY=np.array(TY)
Q=np.stack([QX,QY,QZ,np.ones(len(QX))],axis=1)
print('texels', len(TX))
# source panels
src=bpy.data.images.load(os.path.join(WS,JOB['source']), check_existing=False)
sw,sh=src.size; sa=np.array(src.pixels[:],dtype=np.float32).reshape(sh,sw,4)
cols,rows=JOB['grid']; PW,PH=sw//cols, sh//rows
panels=[]
for r in range(rows):
    for c in range(cols):
        y0=sh-(r+1)*PH
        panels.append(sa[y0:y0+PH, c*PW:(c+1)*PW])
KEY=np.array(JOB['key_rgb'],np.float32); TOL=JOB.get('key_tol',0.20)
for i in range(len(VIEWS)):
    M4=mats[i]
    P4=Q @ M4.T
    u=0.5+P4[:,0]/S; v=0.5+P4[:,1]/S
    zc=-P4[:,2]
    ok=(u>=0)&(u<1)&(v>=0)&(v<1)
    ix=np.clip((u*PW).astype(int),0,PW-1); iy=np.clip(((1-v)*PH).astype(int),0,PH-1)
    bz=buffers[i][(T-1)-iy, ix]
    ok &= np.isfinite(bz) & (bz<1e4) & (zc <= bz+0.02)
    col=panels[i][PH-1-iy, ix][:,:3]
    ok &= np.linalg.norm(col-KEY,axis=1) > TOL
    flat=np.zeros((A,A,3),np.float32); mask=np.zeros((A,A),np.float32)
    flat[TY[ok],TX[ok]]=col[ok]; mask[TY[ok],TX[ok]]=1
    # small fill
    for _ in range(6):
        if not (mask==0).any(): break
        pad=np.pad(flat,((1,1),(1,1),(0,0)),mode='edge'); pc=np.pad(mask,((1,1),(1,1)))
        nb=sum(pad[1+dy:1+dy+A,1+dx:1+dx+A] for dy in (-1,0,1) for dx in (-1,0,1) if (dy,dx)!=(0,0))
        nbc=sum(pc[1+dy:1+dy+A,1+dx:1+dx+A] for dy in (-1,0,1) for dx in (-1,0,1) if (dy,dx)!=(0,0))
        f=(mask==0)&(nbc>0)
        flat[f]=nb[f]/nbc[f][:,None]; mask[f]=1
    rgba=np.dstack([np.clip(flat,0,1),np.ones((A,A),np.float32)])
    im=bpy.data.images.new(f'sv{i}',width=A,height=A,alpha=False)
    im.pixels.foreach_set(rgba.astype(np.float32).ravel()); im.file_format='PNG'
    im.filepath_raw=os.path.join(OUT,f'view_{i:02d}.png'); im.save()
    bpy.data.images.remove(im)
    print('view',i,'coverage %.3f'%mask.mean())
print('SINGLE_VIEW_DONE')
