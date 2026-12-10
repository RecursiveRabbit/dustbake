"""bake_v6.py — colour as a function of 3D position: seams vanish by construction."""
import bpy, os, math, json
import numpy as np
from mathutils import Vector
WS=os.getcwd(); JOB=json.load(open(os.path.join(WS,'pipeline','job.json')))
D=os.path.join(WS,JOB['out_dir'],'depth'); meta=json.load(open(os.path.join(D,'meta.json')))
VIEWS,T,S=meta['views'],meta['tile'],meta['ortho_scale']
OUT=os.path.join(WS,JOB['out_dir'])
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,JOB['object']))
sc=bpy.context.scene; ms=[o for o in bpy.data.objects if o.type=='MESH']
for o in ms:
    while o.data.uv_layers: o.data.uv_layers.remove(o.data.uv_layers[0])
    bpy.ops.object.select_all(action='DESELECT'); o.select_set(True); bpy.context.view_layer.objects.active=o
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.02)
    bpy.ops.object.mode_set(mode='OBJECT')
clay=bpy.data.materials.new('clay'); clay.use_nodes=True
clay.node_tree.nodes['Principled BSDF'].inputs['Base Color'].default_value=(0.6,0.6,0.6,1)
for o in ms: o.data.materials.clear(); o.data.materials.append(clay)
w=bpy.data.worlds.new('w'); w.use_nodes=True; w.node_tree.nodes['Background'].inputs[0].default_value=(0,0,0,1); sc.world=w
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
    fo.file_slots[0].path=f'v6_{i:02d}_'
    bpy.ops.render.render(write_still=False)
    exr=os.path.join(D,f'v6_{i:02d}_0001.exr')
    img=bpy.data.images.load(exr, check_existing=False)
    buffers.append(np.array(img.pixels[:],dtype=np.float32).reshape(img.size[1],img.size[0],4)[...,0])
    mats.append(np.array(cam.matrix_world.inverted()))
    bpy.data.images.remove(img); os.remove(exr)
src=bpy.data.images.load(os.path.join(WS,JOB['source']), check_existing=False)
sw,sh=src.size; sa=np.array(src.pixels[:],dtype=np.float32).reshape(sh,sw,4)
cols_n,rows_n=JOB['grid']; PW,PH=sw//cols_n, sh//rows_n
panels=[]
for r in range(rows_n):
    for c in range(cols_n):
        y0=sh-(r+1)*PH; panels.append(sa[y0:y0+PH, c*PW:(c+1)*PW])
KEY=np.array(JOB['key_rgb'],np.float32); TOL=JOB.get('key_tol',0.20)
# adaptive rim: erode only pixels that are key-tinted or adjacent to background
valid=[]
for i,pnl in enumerate(panels):
    rgb=pnl[...,:3]; dist=np.linalg.norm(rgb-KEY,axis=2)
    cyan=(rgb[...,1] > np.maximum(rgb[...,0],rgb[...,2])+0.02) & (dist<0.75)
    pad=np.pad(cyan,1); near=pad[1:-1,1:-1]|pad[:-2,1:-1]|pad[2:,1:-1]|pad[1:-1,:-2]|pad[1:-1,2:]
    bz=buffers[i][::-1,:]
    m=np.isfinite(bz)&(bz<1e4)&(dist>TOL)&(~near)
    valid.append(m)
print('VALID mean %.3f'%float(np.mean([v.mean() for v in valid])))
A=JOB['atlas']
TX=[];TY=[];QX=[];QY=[];QZ=[];FID=[]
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
        ax,ay=uv[0]; bx,by=uv[1]; cx2,cy2=uv[2]
        den=(by-cy2)*(ax-cx2)+(cx2-bx)*(ay-cy2)
        if abs(den)<1e-12: continue
        for ty in range(y0,y1):
            pyv=(ty+0.5)/A
            for tx in range(x0,x1):
                pxu=(tx+0.5)/A
                w0=((by-cy2)*(pxu-cx2)+(cx2-bx)*(pyv-cy2))/den
                w1=((cy2-ay)*(pxu-cx2)+(ax-cx2)*(pyv-cy2))/den
                w2=1-w0-w1
                if w0<-1e-4 or w1<-1e-4 or w2<-1e-4: continue
                q=P[0]*w0+P[1]*w1+P[2]*w2
                TX.append(tx);TY.append(ty);QX.append(q.x);QY.append(q.y);QZ.append(q.z);FID.append(tri.polygon_index+1)
TX=np.array(TX);TY=np.array(TY)
Q=np.stack([QX,QY,QZ],axis=1)
FID=np.array(FID)
QK=np.round(Q/0.002).astype(np.int64)
key=QK[:,0]*1000003+QK[:,1]*10007+QK[:,2]
uk,inv=np.unique(key,return_inverse=True)
print('TEXELS',len(TX),'GROUPS',len(uk))
acc=np.zeros((A,A,3),np.float32); cov=np.zeros((A,A),np.float32)
for n in range(len(TX)):
    p=Vector(Q[n]); SAMP=[]
    for i in range(len(VIEWS)):
        lp=mats[i] @ np.array([p.x,p.y,p.z,1.0])
        u=0.5+lp[0]/S; v=0.5+lp[1]/S
        if not (0<=u<1 and 0<=v<1): continue
        ix=int(u*PW); iy=int((1-v)*PH)
        if not (0<=iy<PH and 0<=ix<PW): continue
        bz=buffers[i][(T-1)-iy,ix]
        if not np.isfinite(bz) or bz>1e4: continue
        if (-lp[2])>bz+0.02: continue
        if not valid[i][PH-1-iy,ix]: continue
        col=panels[i][PH-1-iy,ix][:3]
        if np.linalg.norm(col-KEY)<TOL: continue
        SAMP.append(col)
    if SAMP:
        acc[TY[n],TX[n]]=np.median(np.stack(SAMP),axis=0); cov[TY[n],TX[n]]=1
print('direct %.3f'%cov.mean())
# seam blend: average colours of texels within 2.5 mm in 3D that belong to different polygons
print('SEAM PASS')
from collections import defaultdict
grid=defaultdict(list)
for n in range(len(TX)):
    g=tuple(np.round(Q[n]/0.0025).astype(int))
    grid[g].append(n)
blended=0
newacc=acc.copy()
for g,idx in grid.items():
    if len(idx)<2: continue
    ids={FID[i] for i in idx}
    if len(ids)<2: continue
    cols=[acc[TY[i],TX[i]] for i in idx if cov[TY[i],TX[i]]>0]
    if len(cols)<2: continue
    m=np.mean(np.stack(cols),axis=0)
    for i in idx:
        newacc[TY[i],TX[i]]=m
    blended+=1
acc=newacc
print('SEAM_CELLS',blended)
for _ in range(96):
    if not (cov==0).any(): break
    pad=np.pad(acc,((1,1),(1,1),(0,0)),mode='edge'); pc=np.pad(cov,((1,1),(1,1)))
    nb=np.zeros_like(acc); nbc=np.zeros_like(cov)
    for dy in (-1,0,1):
        for dx in (-1,0,1):
            if (dy,dx)==(0,0): continue
            nb+=pad[1+dy:1+dy+A,1+dx:1+dx+A]; nbc+=pc[1+dy:1+dy+A,1+dx:1+dx+A]
    f=(cov==0)&(nbc>0); acc[f]=nb[f]/nbc[f][:,None]; cov[f]=1
g=acc[...,1]; rb=np.maximum(acc[...,0],acc[...,2]); acc[...,1]=np.where(g>rb+0.05,rb+0.05,g)
p=os.path.join(OUT,'chair_ben_atlas_v7.png')
rgba=np.dstack([np.clip(acc,0,1),np.ones((A,A),np.float32)])
im=bpy.data.images.new('v6',width=A,height=A,alpha=False)
im.pixels.foreach_set(rgba.astype(np.float32).ravel()); im.file_format='PNG'
im.filepath_raw=p; im.save()
print('REPORT filled %.3f'%cov.mean())
