"""render_angles.py — render the baked object from the exact view angles in views.json."""
import bpy, os, math, json, sys
from mathutils import Vector
WS=os.getcwd(); JOB = json.load(open(os.path.join(WS, open(os.path.join(WS,'pipeline','job_path.txt')).read().strip())))
D=os.path.join(WS,JOB['out_dir'],'depth'); meta=json.load(open(os.path.join(D,'meta.json')))
VIEWS,S,T=meta['views'],meta['ortho_scale'],meta['tile']
IDX=[int(x) for x in sys.argv[1].split(',')] if len(sys.argv)>1 and sys.argv[1] else [1,3,5,7]
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,JOB['object']))
sc=bpy.context.scene; ms=[o for o in bpy.data.objects if o.type=='MESH']
for o in ms:
    while o.data.uv_layers: o.data.uv_layers.remove(o.data.uv_layers[0])
    bpy.ops.object.select_all(action='DESELECT'); o.select_set(True); bpy.context.view_layer.objects.active=o
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.02)
    bpy.ops.object.mode_set(mode='OBJECT')
m=bpy.data.materials.new('b'); m.use_nodes=True
b=m.node_tree.nodes['Principled BSDF']; b.inputs['Roughness'].default_value=0.9; b.inputs['Metallic'].default_value=0.05
if 'Specular IOR Level' in b.inputs: b.inputs['Specular IOR Level'].default_value=0.2
tx=m.node_tree.nodes.new('ShaderNodeTexImage'); tx.interpolation='Closest'
tx.image=bpy.data.images.load(os.path.join(WS,JOB['render_atlas']), check_existing=False)
m.node_tree.links.new(tx.outputs['Color'], b.inputs['Base Color'])
for o in ms: o.data.materials.clear(); o.data.materials.append(m)
p=[o.matrix_world @ Vector(c) for o in ms for c in o.bound_box]
mn=Vector((min(v.x for v in p),min(v.y for v in p),min(v.z for v in p)))
mx=Vector((max(v.x for v in p),max(v.y for v in p),max(v.z for v in p)))
ctr=(mn+mx)/2; size=max((mx-mn).x,(mx-mn).y,(mx-mn).z)
cd=bpy.data.cameras.new('c'); cam=bpy.data.objects.new('c',cd); bpy.context.collection.objects.link(cam)
sc.camera=cam; cd.type='ORTHO'; cd.ortho_scale=S
def light(loc,e,sz,col=(1,1,1)):
    ld=bpy.data.lights.new('L','AREA'); ld.energy=e; ld.size=sz; ld.color=col
    ob=bpy.data.objects.new('L',ld); bpy.context.collection.objects.link(ob); ob.location=loc
    ob.rotation_euler=(ctr-ob.location).to_track_quat('-Z','Y').to_euler()
light(ctr+Vector((size*1.2,-size*1.2,size*1.6)), 220, size*1.6, (1.0,0.97,0.92))
light(ctr+Vector((-size*1.4,size*0.9,size*0.5)), 90, size*1.5, (0.75,0.84,1.0))
light(ctr+Vector((0,size*1.6,size*0.2)), 60, size*1.5, (1.0,0.9,0.8))
w=bpy.data.worlds.new('w'); w.use_nodes=True; w.node_tree.nodes['Background'].inputs[0].default_value=(0.045,0.05,0.06,1); sc.world=w
sc.render.engine='CYCLES'; sc.cycles.device='CPU'; sc.cycles.samples=64; sc.cycles.use_denoising=True
sc.render.resolution_x=sc.render.resolution_y=T
sc.render.image_settings.file_format='PNG'; sc.render.image_settings.color_mode='RGB'
sc.view_settings.view_transform='Filmic'; sc.view_settings.exposure=0.3
out=os.path.join(WS,JOB['out_dir'],'angles'); os.makedirs(out,exist_ok=True)
def look(o,t):
    d=Vector(t)-o.location; o.rotation_euler=d.to_track_quat('-Z','Y').to_euler()
def dirv(az,el):
    a,e=math.radians(az),math.radians(el)
    return Vector((math.cos(e)*math.cos(a), math.cos(e)*math.sin(a), math.sin(e)))
for i in IDX:
    az,el=VIEWS[i]
    cam.location=ctr+dirv(az,el)*(size*5); look(cam,ctr); bpy.context.view_layer.update()
    sc.render.filepath=os.path.join(out,f'view_{i:02d}.png')
    bpy.ops.render.render(write_still=True)
    print('RENDERED',i,az,el, os.path.exists(sc.render.filepath), os.path.getsize(sc.render.filepath) if os.path.exists(sc.render.filepath) else 0)
