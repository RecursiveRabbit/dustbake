"""spin.py — Workbench turntable + one still, from the baked atlas."""
import bpy, os, math, json
from mathutils import Vector
WS = os.getcwd()
JOB = json.load(open(os.path.join(WS, 'pipeline', 'job.json')))
OUT = os.path.join(WS, JOB['out_dir']); os.makedirs(os.path.join(OUT, 'spin'), exist_ok=True)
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
m = bpy.data.materials.new('baked'); m.use_nodes = True
b = m.node_tree.nodes['Principled BSDF']; b.inputs['Roughness'].default_value = 0.6
tx = m.node_tree.nodes.new('ShaderNodeTexImage')
tx.image = bpy.data.images.load(os.path.join(OUT, f'{JOB["name"]}_atlas.png'), check_existing=False)
m.node_tree.links.new(tx.outputs['Color'], b.inputs['Base Color'])
for o in meshes: o.data.materials.clear(); o.data.materials.append(m)
pts = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
mn = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
mx = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
ctr = (mn+mx)/2; size = max((mx-mn).x, (mx-mn).y, (mx-mn).z)
cd = bpy.data.cameras.new('c'); cam = bpy.data.objects.new('c', cd)
bpy.context.collection.objects.link(cam); sc.camera = cam; cd.lens = 60
sc.render.engine = 'BLENDER_WORKBENCH'
sh = sc.display.shading
sh.light = 'STUDIO'; sh.color_type = 'TEXTURE'; sh.show_cavity = True; sh.show_shadows = False
sh.show_specular_highlight = False
sc.render.resolution_x, sc.render.resolution_y = 640, 480
sc.render.film_transparent = True
sc.render.image_settings.file_format = 'PNG'; sc.render.image_settings.color_mode = 'RGBA'
sc.view_settings.view_transform = 'Standard'
N = JOB.get('spin_frames', 60)
for i in range(N):
    a = 2*math.pi*i/N
    cam.location = ctr + Vector((math.cos(a)*size*2.4, math.sin(a)*size*2.4, size*1.1))
    cam.rotation_euler = (ctr - cam.location).to_track_quat('-Z','Y').to_euler()
    sc.render.filepath = os.path.join(OUT, 'spin', f'f_{i:03d}.png')
    bpy.ops.render.render(write_still=True)
print('SPIN_DONE', N)
