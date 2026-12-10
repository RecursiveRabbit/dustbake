"""render_atlas.py — render the object with JOB['render_atlas'] to JOB['render_out']."""
import bpy, os, math, json
from mathutils import Vector
WS=os.getcwd(); JOB=json.load(open(os.path.join(WS,'pipeline','job.json')))
ap=os.path.join(WS,JOB['render_atlas']); op=os.path.join(WS,JOB['render_out'])
print('ATLAS_IN', JOB['render_atlas'], 'size', os.path.getsize(ap), 'mtime', int(os.path.getmtime(ap)))
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,JOB['object']))
sc=bpy.context.scene; ms=[o for o in bpy.data.objects if o.type=='MESH']
for o in ms:
    bpy.ops.object.select_all(action='DESELECT'); o.select_set(True); bpy.context.view_layer.objects.active=o
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT')
    while o.data.uv_layers: o.data.uv_layers.remove(o.data.uv_layers[0])
    bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.02)
    bpy.ops.object.mode_set(mode='OBJECT')
m=bpy.data.materials.new('b'); m.use_nodes=True
b=m.node_tree.nodes['Principled BSDF']; b.inputs['Roughness'].default_value=0.95; b.inputs['Metallic'].default_value=0
if 'Specular IOR Level' in b.inputs: b.inputs['Specular IOR Level'].default_value=0
tx=m.node_tree.nodes.new('ShaderNodeTexImage'); tx.interpolation='Closest'
tx.image=bpy.data.images.load(ap, check_existing=False)
m.node_tree.links.new(tx.outputs['Color'], b.inputs['Base Color'])
for o in ms: o.data.materials.clear(); o.data.materials.append(m)
p=[o.matrix_world @ Vector(c) for o in ms for c in o.bound_box]
mn=Vector((min(v.x for v in p),min(v.y for v in p),min(v.z for v in p)))
mx=Vector((max(v.x for v in p),max(v.y for v in p),max(v.z for v in p)))
ctr=(mn+mx)/2; size=max((mx-mn).x,(mx-mn).y,(mx-mn).z)
def light(loc,e,sz,col=(1,1,1)):
    ld=bpy.data.lights.new('L','AREA'); ld.energy=e; ld.size=sz; ld.color=col
    ob=bpy.data.objects.new('L',ld); bpy.context.collection.objects.link(ob); ob.location=loc
    ob.rotation_euler=(ctr-ob.location).to_track_quat('-Z','Y').to_euler()
k=max(0.6,size)*max(0.6,size)*55.0
light(ctr+Vector((size*1.4,-size*1.6,size*1.4)), k, size*2.4, (1.0,0.97,0.92))
light(ctr+Vector((-size*1.6,size*1.0,size*0.8)), k*0.5, size*2.2, (0.75,0.84,1.0))
light(ctr+Vector((size*0.2,size*1.6,-size*0.4)), k*0.4, size*2.0, (1.0,0.9,0.8))
w=bpy.data.worlds.new('w'); w.use_nodes=True; w.node_tree.nodes['Background'].inputs[0].default_value=(0.10,0.11,0.13,1); sc.world=w
cd=bpy.data.cameras.new('c'); cam=bpy.data.objects.new('c',cd); bpy.context.collection.objects.link(cam); sc.camera=cam; cd.lens=70
cam.location=ctr+Vector((size*1.35,-size*1.7,size*0.95)); cam.rotation_euler=(ctr-cam.location).to_track_quat('-Z','Y').to_euler()
sc.render.engine='CYCLES'; sc.cycles.device='CPU'; sc.cycles.samples=64; sc.cycles.use_denoising=True
sc.render.resolution_x,sc.render.resolution_y=JOB.get('render_res',[560,640])
sc.view_settings.view_transform=JOB.get('view_transform','Filmic'); sc.view_settings.exposure=JOB.get('exposure',0.5)
sc.render.filepath=op; bpy.ops.render.render(write_still=True)
print('RENDER_OUT', JOB['render_out'], os.path.getsize(op))
