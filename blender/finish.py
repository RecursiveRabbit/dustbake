"""finish.py — env DIR: textured GLB + four 3/4 stills + turntable frames."""
import bpy, os, math
from mathutils import Vector
WS=os.getcwd(); D=os.environ['DIR']
atlas=os.environ.get('FINISH_ATLAS','atlas.png')
bpy.ops.wm.read_factory_settings(use_empty=True)
# Must be the same mesh the bake used: the unwrapped one. Loading the original
# applies the atlas to a different UV layout.
_mesh = os.path.join(WS,D,'model_uv.glb')
if not os.path.exists(_mesh): _mesh = os.path.join(WS,D,'model.glb')
print('FINISH_MESH', os.path.basename(_mesh))
bpy.ops.import_scene.gltf(filepath=_mesh)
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
p=[o.matrix_world @ Vector(c) for o in ms for c in o.bound_box]
mn=Vector((min(v.x for v in p),min(v.y for v in p),min(v.z for v in p)))
mx=Vector((max(v.x for v in p),max(v.y for v in p),max(v.z for v in p)))
ctr=(mn+mx)/2; size=max((mx-mn).x,(mx-mn).y,(mx-mn).z)
sc=bpy.context.scene; sc.render.engine='CYCLES'; sc.cycles.use_denoising=False
sc.render.resolution_x=1000; sc.render.resolution_y=1000; sc.cycles.samples=64
sc.view_settings.view_transform='Standard'   # AgX desaturates: vivid albedo renders brown
sc.view_settings.look='None'
sc.view_settings.exposure=float(os.environ.get('EXPOSURE','0.0'))
sc.world=bpy.data.worlds.new('w'); sc.world.use_nodes=True
sc.world.node_tree.nodes['Background'].inputs[0].default_value=(0.06,0.06,0.07,1)
def light(loc,e,sz):
    ld=bpy.data.lights.new('L','AREA'); ld.energy=e; ld.size=sz
    ob=bpy.data.objects.new('L',ld); bpy.context.collection.objects.link(ob); ob.location=Vector(loc)
    ob.rotation_euler=(ctr-ob.location).to_track_quat('-Z','Y').to_euler()
light((ctr.x+2*size, ctr.y-2*size, ctr.z+2*size), 55*size*size, size)
light((ctr.x-2*size, ctr.y-size, ctr.z+size), 18*size*size, size*1.5)
cam_d=bpy.data.cameras.new('c'); cam=bpy.data.objects.new('c',cam_d); bpy.context.collection.objects.link(cam); sc.camera=cam
cam_d.type='ORTHO'; cam_d.ortho_scale=size*1.45
cam_d.clip_start=size*0.01; cam_d.clip_end=size*40   # default clip_end=100m clips any object bigger than ~25m
for az in (45,135,225,315):
    a=math.radians(az); e=math.radians(18)
    d=Vector((math.cos(e)*math.cos(a), math.sin(e), math.cos(e)*math.sin(a)))
    cam.location=Vector((d.x, -d.z, d.y))*size*4 + ctr
    cam.rotation_euler=(ctr-cam.location).to_track_quat('-Z','Y').to_euler()
    bpy.context.view_layer.update()
    sc.render.filepath=os.path.join(WS,D,f'view_{az:03d}.png')
    bpy.ops.render.render(write_still=True)
spin=os.path.join(WS,D,'spin'); os.makedirs(spin, exist_ok=True)
sc.render.resolution_x=400; sc.render.resolution_y=400; sc.cycles.samples=24
for o in ms: o.rotation_mode='XYZ'
a=math.radians(30); e=math.radians(20)
cam.location=Vector((math.cos(e)*math.cos(a), -math.cos(e)*math.sin(a), math.sin(e)))*size*4 + ctr
cam.rotation_euler=(ctr-cam.location).to_track_quat('-Z','Y').to_euler()
for i in range(48):
    ang=2*math.pi*i/48
    for o in ms: o.rotation_euler[2]=ang
    bpy.context.view_layer.update()
    sc.render.filepath=os.path.join(spin,'f%03d.png'%i)
    bpy.ops.render.render(write_still=True)
print('FINISH_DONE')
