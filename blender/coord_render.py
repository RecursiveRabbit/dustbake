import bpy, os, math, json
from mathutils import Vector
WS=os.getcwd(); D=os.environ['DIR']
cams=json.load(open(os.path.join(WS,D,'cams.json')))
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.path.join(WS,D,'model_uv.glb'))
ms=[o for o in bpy.data.objects if o.type=='MESH']
m=bpy.data.materials.new('c'); m.use_nodes=True; nt=m.node_tree; nt.nodes.clear()
tx=nt.nodes.new('ShaderNodeTexImage'); tx.interpolation='Closest'
tx.image=bpy.data.images.load(os.path.join(WS,D,os.environ.get('TEX','coord.png')), check_existing=False)
em=nt.nodes.new('ShaderNodeEmission'); o=nt.nodes.new('ShaderNodeOutputMaterial')
nt.links.new(tx.outputs['Color'], em.inputs[0]); nt.links.new(em.outputs[0], o.inputs[0])
for ob in ms: ob.data.materials.clear(); ob.data.materials.append(m)
sc=bpy.context.scene; sc.render.engine='CYCLES'; sc.cycles.samples=4; sc.cycles.use_denoising=False
sc.render.resolution_x=512; sc.render.resolution_y=512
sc.world=bpy.data.worlds.new('w'); sc.world.use_nodes=True
sc.world.node_tree.nodes['Background'].inputs[0].default_value=(0.35,0.35,0.35,1)
cam_d=bpy.data.cameras.new('c'); cam=bpy.data.objects.new('c',cam_d); bpy.context.collection.objects.link(cam); sc.camera=cam
cam_d.type='ORTHO'
for i,c in enumerate(cams):
    def b(v): return Vector((v[0], -v[2], v[1]))
    right,up,fwd,pos=b(c['right']),b(c['up']),b(c['fwd']),b(c['pos'])
    M=((right.x,up.x,-fwd.x),(right.y,up.y,-fwd.y),(right.z,up.z,-fwd.z))
    from mathutils import Matrix
    cam.matrix_world=Matrix.Translation(pos)@Matrix(M).to_4x4(); cam_d.ortho_scale=c['scale']
    bpy.context.view_layer.update()
    sc.render.filepath=os.path.join(WS,D,'cd%02d.png'%i)
    bpy.ops.render.render(write_still=True)
print('COORD_DONE')
