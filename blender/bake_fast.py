"""bake_fast.py — cached texel table + vectorised sampling. One mesh, many textures."""
import bpy, os, math, json, hashlib
import numpy as np
from mathutils import Vector
WS=os.getcwd(); JOB=json.load(open(os.path.join(WS,'pipeline','job.json')))
D=os.path.join(WS,JOB['out_dir'],'depth'); meta=json.load(open(os.path.join(D,'meta.json')))
VIEWS,T,S=meta['views'],meta['tile'],meta['ortho_scale']
OUT=os.path.join(WS,JOB['out_dir']); os.makedirs(OUT,exist_ok=True)
A=JOB['atlas']
tag=hashlib.sha1((JOB['object']+json.dumps(VIEWS)+str(S)+str(A)).encode()).hexdigest()[:12]
cache=os.path.join(OUT,f'table_{tag}.npz')
if os.path.exists(cache):
    z=np.load(cache); TX,TY,Q,buffers=z['TX'],z['TY'],z['Q'],list(z['B'])
    print('CACHE_HIT', cache, len(TX),'texels')
else:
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
    buffers=[]; MATS=[]
    for i,(az,el) in enumerate(VIEWS):
        cam.location=ctr+dirv(az,el)*(size*4); look(cam,ctr); bpy.context.view_layer.update()
        cd.ortho_scale=S
        fo.file_slots[0].path=f'fa{i:02d}_'
        bpy.ops.render.render(write_still=False)
        exr=os.path.join(D,f'fa{i:02d}_0001.exr')
        img=bpy.data.images.load(exr, check_existing=False)
        buffers.append(np.array(img.pixels[:],dtype=np.float32).reshape(img.size[1],img.size[0],4)[...,0])
        MATS.append(np.array(cam.matrix_world.inverted()))
        bpy.data.images.remove(img); os.remove(exr)
    TX=[];TY=[];Q=[]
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
                    TX.append(tx);TY.append(ty);Q.append((q.x,q.y,q.z,1.0))
    TX=np.array(TX,np.int32);TY=np.array(TY,np.int32);Q=np.array(Q,np.float32)
    np.savez_compressed(cache, TX=TX,TY=TY,Q=Q,B=np.stack(buffers),M=np.stack(MATS))
    print('CACHE_WRITE', len(TX),'texels')
    globals()['MATS']=MATS

# ---------- sampling: one pass over all texels per view ----------
KEY=np.array(JOB['key_rgb'],np.float32); TOL=JOB.get('key_tol',0.08)
src=bpy.data.images.load(os.path.join(WS,JOB['source']), check_existing=False)
sw,sh=src.size; sa=np.array(src.pixels[:],dtype=np.float32).reshape(sh,sw,4)
cols_n,rows_n=JOB['grid']; PW,PH=sw//cols_n, sh//rows_n
panels=[]
for r in range(rows_n):
    for c in range(cols_n):
        y0=sh-(r+1)*PH; panels.append(sa[y0:y0+PH, c*PW:(c+1)*PW])
NV=len(VIEWS); N=len(TX)
stack=np.full((NV,N,3),np.nan,np.float32)
for i in range(NV):
    P=Q @ MATS[i].T
    u=0.5+P[:,0]/S; v=0.5+P[:,1]/S; zc=-P[:,2]
    ok=(u>=0)&(u<1)&(v>=0)&(v<1)
    ix=np.clip((u*PW).astype(np.int32),0,PW-1); iy=np.clip(((1-v)*PH).astype(np.int32),0,PH-1)
    ixT=np.clip((u*T).astype(np.int32),0,T-1); iyT=np.clip(((1-v)*T).astype(np.int32),0,T-1)
    bz=buffers[i][(T-1)-iyT, ixT]
    ok &= np.isfinite(bz) & (bz<1e4) & (zc<=bz+0.02)
    col=panels[i][PH-1-iy, ix][:,:3]
    ok &= np.linalg.norm(col-KEY,axis=1)>TOL
    stack[i,ok]=col[ok]
med=np.nanmedian(stack,axis=0)
good=~np.isnan(med[:,0])
acc=np.zeros((A,A,3),np.float32); cov=np.zeros((A,A),np.float32)
acc[TY[good],TX[good]]=med[good]; cov[TY[good],TX[good]]=1
direct=float(cov.mean())
for _ in range(32):
    if not (cov==0).any(): break
    pad=np.pad(acc,((1,1),(1,1),(0,0)),mode='edge'); pc=np.pad(cov,((1,1),(1,1)))
    nb=np.zeros_like(acc); nbc=np.zeros_like(cov)
    for dy in (-1,0,1):
        for dx in (-1,0,1):
            if (dy,dx)==(0,0): continue
            nb+=pad[1+dy:1+dy+A,1+dx:1+dx+A]; nbc+=pc[1+dy:1+dy+A,1+dx:1+dx+A]
    f=(cov==0)&(nbc>0); acc[f]=nb[f]/nbc[f][:,None]; cov[f]=1
g=acc[...,1]; rb=np.maximum(acc[...,0],acc[...,2]); acc[...,1]=np.where(g>rb+0.05,rb+0.05,g)
name=os.path.splitext(os.path.basename(JOB['source']))[0]
p=os.path.join(OUT,f'{name}_atlas.png')
rgba=np.dstack([np.clip(acc,0,1),np.ones((A,A),np.float32)])
im=bpy.data.images.new('at',width=A,height=A,alpha=False)
im.pixels.foreach_set(rgba.astype(np.float32).ravel()); im.file_format='PNG'
im.filepath_raw=p; im.save()
clip=float((acc[cov>0]>0.95).mean()); print('BAKED', p, 'direct %.3f'%direct, 'filled %.3f'%cov.mean(), 'clipped %.3f'%clip)
