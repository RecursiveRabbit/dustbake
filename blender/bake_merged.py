"""bake_faces.py — one decision per face: pick a camera, sample only it."""
import bpy, os, math, json
import numpy as np
from mathutils import Vector
WS=os.getcwd()
JOB=json.load(open(os.path.join(WS,'pipeline','job.json')))
D=os.path.join(WS,JOB['out_dir'],'depth')
meta=json.load(open(os.path.join(D,'meta.json')))
VIEWS,T,S=meta['views'],meta['tile'],meta['ortho_scale']
OUT=os.path.join(WS,JOB['out_dir']); os.makedirs(OUT,exist_ok=True)
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,JOB['object']))
sc=bpy.context.scene; ms=[o for o in bpy.data.objects if o.type=='MESH']
for o in ms:
    bpy.ops.object.select_all(action='DESELECT'); o.select_set(True); bpy.context.view_layer.objects.active=o
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.tris_convert_to_quads(face_threshold=math.radians(8), shape_threshold=math.radians(40))
    print('after dissolve: polys', len(o.data.polygons), 'verts', len(o.data.vertices))
    while o.data.uv_layers: o.data.uv_layers.remove(o.data.uv_layers[0])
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
buffers=[]; mats=[]; campos=[]
for i,(az,el) in enumerate(VIEWS):
    cam.location=ctr+dirv(az,el)*(size*4); look(cam,ctr); bpy.context.view_layer.update()
    cd.ortho_scale=S
    fo.file_slots[0].path=f'bf{i:02d}_'
    bpy.ops.render.render(write_still=False)
    exr=os.path.join(D,f'bf{i:02d}_0001.exr')
    img=bpy.data.images.load(exr, check_existing=False)
    buffers.append(np.array(img.pixels[:],dtype=np.float32).reshape(img.size[1],img.size[0],4)[...,0])
    mats.append(np.array(cam.matrix_world.inverted())); campos.append(np.array(cam.location))
    bpy.data.images.remove(img); os.remove(exr)
src=bpy.data.images.load(os.path.join(WS,JOB['source']), check_existing=False)
sw,sh=src.size; sa=np.array(src.pixels[:],dtype=np.float32).reshape(sh,sw,4)
cols,rows=JOB['grid']; PW,PH=sw//cols, sh//rows
panels=[]
for r in range(rows):
    for c in range(cols):
        y0=sh-(r+1)*PH
        panels.append(sa[y0:y0+PH, c*PW:(c+1)*PW])
KEY=np.array(JOB['key_rgb'],np.float32); TOL=JOB.get('key_tol',0.20)
A=JOB['atlas']
acc=np.zeros((A,A,3),np.float32); cov=np.zeros((A,A),np.float32)
choice_tally=[0]*len(VIEWS); face_map=np.zeros((A,A),np.uint8)
for o in ms:
    me=o.data; M=o.matrix_world; NM=M.to_3x3().inverted().transposed(); uvl=me.uv_layers.active.data
    uvl=me.uv_layers.active.data
    for poly in me.polygons:
        li=list(poly.loop_indices)
        if len(li)<3: continue
        P=[M @ me.vertices[me.loops[l].vertex_index].co.copy() for l in li]
        uv=[(uvl[l].uv[0], uvl[l].uv[1]) for l in li]
        n=(NM @ poly.normal).normalized()
        c=M @ poly.center
        best=-1; bestscore=-1.0
        for i in range(len(VIEWS)):
            d=n.dot((Vector(campos[i])-c).normalized())
            if d<=0.05: continue
            lp=mats[i] @ np.array([c.x,c.y,c.z,1.0])
            u=0.5+lp[0]/S; v=0.5+lp[1]/S
            if not (0<=u<1 and 0<=v<1): continue
            ix=int(u*PW); iy=int((1-v)*PH)
            bz=buffers[i][(T-1)-iy,ix]
            if not np.isfinite(bz) or bz>1e4 or (-lp[2])>bz+0.02: continue
            L=float(panels[i][PH-1-iy,ix][:3].mean())
            score=d*(0.35 if L>0.60 else 1.0)
            if score>bestscore: best, bestscore = i, score
        if best<0:
            best=int(np.argmax([n.dot((Vector(campos[i])-c).normalized()) for i in range(len(VIEWS))]))
        choice_tally[best]+=1
        for k in range(1,len(li)-1):
            tri=[0,k,k+1]
            uv3=[uv[t] for t in tri]
            us=[p[0] for p in uv3]; vs=[p[1] for p in uv3]
            x0=max(0,int(min(us)*A)); x1=min(A,int(max(us)*A)+1)
            y0=max(0,int(min(vs)*A)); y1=min(A,int(max(vs)*A)+1)
            if x1<=x0 or y1<=y0: continue
            ax,ay=uv3[0]; bx,by=uv3[1]; cx2,cy2=uv3[2]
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
                    q=P[tri[0]]*w0+P[tri[1]]*w1+P[tri[2]]*w2
                    lp=mats[best] @ np.array([q.x,q.y,q.z,1.0])
                    u=0.5+lp[0]/S; v=0.5+lp[1]/S
                    if not (0<=u<1 and 0<=v<1): continue
                    ix=int(u*PW); iy=int((1-v)*PH)
                    if not (0<=iy<PH and 0<=ix<PW): continue
                    bz=buffers[best][(T-1)-iy,ix]
                    if not np.isfinite(bz) or bz>1e4 or (-lp[2])>bz+0.02: continue
                    col=panels[best][PH-1-iy,ix][:3]
                    if np.linalg.norm(col-KEY)<TOL: continue
                    acc[ty,tx]=col; cov[ty,tx]=1; face_map[ty,tx]=best+1
for _ in range(64):
    if not (cov==0).any(): break
    pad=np.pad(acc,((1,1),(1,1),(0,0)),mode='edge'); pc=np.pad(cov,((1,1),(1,1)))
    nb=sum(pad[1+dy:1+dy+A,1+dx:1+dx+A] for dy in (-1,0,1) for dx in (-1,0,1) if (dy,dx)!=(0,0))
    nbc=sum(pc[1+dy:1+dy+A,1+dx:1+dx+A] for dy in (-1,0,1) for dx in (-1,0,1) if (dy,dx)!=(0,0))
    f=(cov==0)&(nbc>0)
    acc[f]=nb[f]/nbc[f][:,None]; cov[f]=1; face_map[f]=face_map[f]
rgba=np.dstack([np.clip(acc,0,1),np.ones((A,A),np.float32)])
im=bpy.data.images.new('faces',width=A,height=A,alpha=False)
im.pixels.foreach_set(rgba.astype(np.float32).ravel()); im.file_format='PNG'
im.filepath_raw=os.path.join(OUT,f'{JOB["name"]}_atlas_merged.png'); im.save()
# choice map as colour for inspection
cm=np.zeros((A,A,4),np.float32)
palette=np.array([[1,0,0],[0,1,0],[0,0,1],[1,1,0],[1,0,1],[0,1,1],[1,.5,0],[.5,0,1],
                  [0,.5,.5],[.5,.5,0],[1,.3,.3],[.3,1,.3],[.3,.3,1],[.8,.8,.8],[.6,.3,.1],[.1,.3,.6]],np.float32)
for i in range(len(VIEWS)):
    m=(face_map==i+1)
    cm[m,:3]=palette[i%16]; cm[m,3]=1
im2=bpy.data.images.new('cmap',width=A,height=A,alpha=False)
im2.pixels.foreach_set(cm.ravel()); im2.file_format='PNG'
im2.filepath_raw=os.path.join(OUT,'face_choice_map_merged.png'); im2.save()
json.dump({'tally':choice_tally}, open(os.path.join(OUT,'face_choices_merged.json'),'w'), indent=1)
print('FACES_DONE tally', choice_tally, 'coverage %.3f'%cov.mean())
