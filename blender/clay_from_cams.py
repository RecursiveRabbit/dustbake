import bpy, os, json
from mathutils import Vector, Matrix
WS=os.getcwd(); OUT='renders/corr'; os.makedirs(os.path.join(WS,OUT), exist_ok=True)
cams=json.load(open(os.path.join(WS,os.environ.get('CAMS','chair_cams.json'))))
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,'renders/chair_green/chair_uv.glb'))
m=bpy.data.materials.new('clay'); m.use_nodes=True
m.node_tree.nodes['Principled BSDF'].inputs['Base Color'].default_value=(0.55,0.55,0.55,1)
for o in [x for x in bpy.data.objects if x.type=='MESH']: o.data.materials.clear(); o.data.materials.append(m)
sc=bpy.context.scene; sc.render.engine='CYCLES'; sc.cycles.samples=8; sc.cycles.use_denoising=False
sc.render.resolution_x=512; sc.render.resolution_y=512
sc.world=bpy.data.worlds.new('w'); sc.world.use_nodes=True
sc.world.node_tree.nodes['Background'].inputs[0].default_value=(0.35,0.35,0.35,1)
cam_d=bpy.data.cameras.new('c'); cam=bpy.data.objects.new('c',cam_d); bpy.context.collection.objects.link(cam); sc.camera=cam
cam_d.type='ORTHO'
for i,c in enumerate(cams):
    def b(v): return Vector((v[0], -v[2], v[1]))
    right, up, fwd, pos = b(c['right']), b(c['up']), b(c['fwd']), b(c['pos'])
    R = Matrix(((right.x, up.x, -fwd.x), (right.y, up.y, -fwd.y), (right.z, up.z, -fwd.z)))
    cam.matrix_world = Matrix.Translation(pos) @ R.to_4x4(); cam_d.ortho_scale=c['scale']
    bpy.context.view_layer.update()
    sc.render.filepath=os.path.join(WS,OUT,'clay%02d.png'%i)
    bpy.ops.render.render(write_still=True)
print('CLAY_DONE')
