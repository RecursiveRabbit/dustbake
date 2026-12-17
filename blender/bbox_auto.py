#!/usr/bin/env python3
"""bbox_auto.py <glb> <cams.json> <outdir> --w 2048 --h 1024 --cols 4 --prompt "<base caption>" [--seed N]

Automated part-labelled bounding box layout for MOSS-Image.
1. dumps every named part's world-space bounds from the GLB via Blender (bx)
2. projects each part's bbox corners through each camera -> pixel box in its tile
3. auto-labels parts from their node names (CamelCase split, known words)
4. writes <outdir>/bbox_layout.json (the JSON layout prompt) and submits it to MOSS-Image
   (moss_image_sft_int8_convrot + qwen3.5 9b + flux2-vae) -> <outdir>/moss_bbox.png
"""
import json, os, re, sys, time, math, random, argparse, urllib.request, urllib.error, subprocess
WS='/home/lark/workspace'
HOST='http://10.0.0.72:8188'

LOOK = ("weathered ivory enamel hull, faded safety-orange identification bands, exposed gunmetal "
        "structural ribs, dark recessed glass or metal detail, chipped edges, grime in the seams")
SPECIAL = {
 'keel':   'long keel beam running the length of the hull — %s' % LOOK,
 'spine':  'dorsal spine rib along the top of the hull — exposed gunmetal structure, grime',
 'forecastle': 'blunt forecastle prow block — %s' % LOOK,
 'cockpit': 'recessed cockpit canopy glazing — dark blue-black glass in a chipped frame',
 'canopy':  'recessed canopy glazing — dark blue-black glass in a chipped frame',
 'engine': 'engine nacelle — weathered casing, heat-blued exhaust bell, cyan drive ring',
 'thruster': 'thruster bell — heat-blued metal, black soot',
 'nozzle': 'exhaust nozzle — heat-blued metal, soot rings',
 'reactor': 'reactor band ring — scuffed gunmetal and heat-blued metal',
 'outrigger': 'outrigger strut — %s' % LOOK,
 'rail': 'thin hull rail — exposed gunmetal',
 'cheek': 'cheek plate on the hull flank — %s' % LOOK,
 'antenna': 'thin antenna mast — dull grey metal',
 'dish':   'sensor dish — pale scuffed metal',
 'hatch':  'service hatch — %s' % LOOK,
 'container': 'cargo container clamped to the hull — faded painted steel',
}

def words(name):
    s=re.sub(r'\d+$','',name)
    s=re.sub(r'([a-z])([A-Z])', r'\1 \2', s)
    return s.replace('_',' ').strip().lower()

def desc_for(name):
    ws=words(name)
    for k,v in SPECIAL.items():
        if k in ws: return v
    return '%s of the freighter — %s' % (ws, LOOK)

def dump_parts(glb, outdir):
    pj=os.path.join(outdir,'parts.json')
    scr=os.path.join(WS,'pipeline','parts_bbox_arg.py')
    open(scr,'w').write('''import bpy, os, json
from mathutils import Vector
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=os.environ['GLB'])
out=[]
for o in [x for x in bpy.data.objects if x.type=='MESH']:
    pts=[o.matrix_world @ Vector(c) for c in o.bound_box]
    mn=[min(p[i] for p in pts) for i in range(3)]; mx=[max(p[i] for p in pts) for i in range(3)]
    out.append({'name':o.name,'mn':mn,'mx':mx})
json.dump(out, open(os.environ['PART_OUT'],'w'))
print('PARTS_JSON', len(out))
''')
    rel_glb=os.path.relpath(glb, WS); rel_out=os.path.relpath(pj, WS)
    subprocess.run(['bx','-c',f"import os; os.environ['GLB']='{rel_glb}'; os.environ['PART_OUT']='{rel_out}'; exec(open('pipeline/parts_bbox_arg.py').read())"], check=True, timeout=300)
    return json.load(open(pj))

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('glb'); ap.add_argument('cams'); ap.add_argument('outdir')
    ap.add_argument('--w',type=int,default=2048); ap.add_argument('--h',type=int,default=1024)
    ap.add_argument('--cols',type=int,default=4); ap.add_argument('--tile',type=int,default=512)
    ap.add_argument('--prompt',default='An unlit game-asset contact sheet: panels of the same model from different camera angles on a solid flat black background.')
    ap.add_argument('--max-boxes',type=int,default=22); ap.add_argument('--min-px',type=int,default=18)
    ap.add_argument('--seed',type=int,default=None); ap.add_argument('--no-submit',action='store_true')
    a=ap.parse_args()
    os.makedirs(a.outdir, exist_ok=True)
    parts=dump_parts(a.glb, a.outdir)
    cams=json.load(open(a.cams))
    W,H,T,COLS=a.w,a.h,a.tile,a.cols
    def gltf(p): return [p[0], p[2], -p[1]]
    def proj(cam,p):
        d=[p[i]-cam['pos'][i] for i in range(3)]
        return (0.5+sum(d[i]*cam['right'][i] for i in range(3))/cam['scale'],
                0.5+sum(d[i]*cam['up'][i] for i in range(3))/cam['scale'])
    els=[]; nb=0
    for i,cam in enumerate(cams):
        ox,oy=(i%COLS)*T,(i//COLS)*T
        cand=[]
        for p in parts:
            xs=[];ys=[]
            for cx in (p['mn'][0],p['mx'][0]):
                for cy in (p['mn'][1],p['mx'][1]):
                    for cz in (p['mn'][2],p['mx'][2]):
                        u,v=proj(cam,gltf([cx,cy,cz])); xs.append(u*T); ys.append(v*T)
            x0,x1,y0,y1=min(xs),max(xs),min(ys),max(ys)
            if x1<0 or y1<0 or x0>T or y0>T: continue
            x0=max(0,x0); y0=max(0,y0); x1=min(T,x1); y1=min(T,y1)
            w,h=x1-x0,y1-y0
            if w<a.min_px or h<a.min_px: continue
            cand.append((w*h,x0,y0,w,h,p['name']))
        cand.sort(reverse=True)
        for _,x0,y0,w,h,name in cand[:a.max_boxes]:
            els.append({'x':int(ox+x0),'y':int(oy+y0),'width':int(w),'height':int(h),
                'metadata':{'type':'obj','text':'','desc':desc_for(name),'palette':[]}}); nb+=1
        f=cam['fwd']; az=math.degrees(math.atan2(-f[2],-f[0]))%360; el=math.degrees(math.asin(max(-1,min(1,-f[1]))))
        lbl=f'AZ {round(az):03d} EL {el:+.0f}'
        els.append({'x':int(ox+8),'y':int(oy+8),'width':170,'height':22,
            'metadata':{'type':'text','text':lbl,'desc':f'small stencilled grey caption in the top-left corner reading "{lbl}"','palette':[]}})
    json.dump(els, open(os.path.join(a.outdir,'bbox_elements.json'),'w'))
    # model-facing JSON layout prompt (OpenMOSS USERGUIDE format)
    items=[]
    for e in els:
        x,y,w,h=e['x'],e['y'],e['width'],e['height']; m=e['metadata']
        it={'label': 'text' if m['type']=='text' else 'object', 'caption': m['desc'],
            'bbox':[y-H/2, x-W/2, y+h-H/2, x+w-W/2]}
        if m['type']=='text': it['text']=m['text']
        items.append(it)
    layout={'summary':{'meta':['contact sheet'],'canvas':'single','caption':a.prompt}, 'items':items,
            'bbox_coord_space':'abs_centralized','bbox_format':'yxyx'}
    lp=os.path.join(a.outdir,'bbox_layout.json'); json.dump(layout, open(lp,'w'))
    print(f'bbox_auto: {len(parts)} parts, {nb} boxes ({nb//max(1,len(cams))}/panel), layout {lp}')
    if a.no_submit: return
    seed=a.seed if a.seed is not None else random.randrange(2**31)
    g={
     "1":{"class_type":"UNETLoader","inputs":{"unet_name":"moss_image_sft_int8_convrot.safetensors","weight_dtype":"default"}},
     "2":{"class_type":"CLIPLoader","inputs":{"clip_name":"qwen3.5_9b_w4a8_gptq.safetensors","type":"moss_image","device":"default"}},
     "3":{"class_type":"VAELoader","inputs":{"vae_name":"flux2-vae_small.safetensors"}},
     "5":{"class_type":"CLIPTextEncode","inputs":{"text":json.dumps(layout),"clip":["2",0]}},
     "6":{"class_type":"CLIPTextEncode","inputs":{"text":"nsfw, worst quality, watermark, jpeg artifact","clip":["2",0]}},
     "7":{"class_type":"EmptyFlux2LatentImage","inputs":{"width":W,"height":H,"batch_size":1}},
     "8":{"class_type":"SkipLayerGuidanceDiTSimple","inputs":{"model":["1",0],"double_layers":"","single_layers":"22","start_percent":0.0,"end_percent":0.5}},
     "9":{"class_type":"KSampler","inputs":{"model":["8",0],"seed":seed,"steps":25,"cfg":2.5,"sampler_name":"er_sde","scheduler":"simple","positive":["5",0],"negative":["6",0],"latent_image":["7",0],"denoise":1.0}},
     "10":{"class_type":"VAEDecode","inputs":{"samples":["9",0],"vae":["3",0]}},
     "11":{"class_type":"SaveImage","inputs":{"images":["10",0],"filename_prefix":"lark_bbox"}},
    }
    r=urllib.request.Request(HOST+'/prompt', data=json.dumps({"prompt":g,"client_id":"lark-bboxauto"}).encode(), headers={'Content-Type':'application/json'})
    try: res=json.loads(urllib.request.urlopen(r, timeout=60).read().decode())
    except urllib.error.HTTPError as e: print('HTTP', e.code, e.read().decode()[:300]); sys.exit(1)
    pid=res['prompt_id']; t0=time.time(); print('submitted', pid[:8], 'seed', seed)
    while time.time()-t0<600:
        h=json.loads(urllib.request.urlopen(f'{HOST}/history/{pid}', timeout=30).read().decode())
        if pid in h:
            e=h[pid]
            if e.get('status',{}).get('status_str')=='error': print('ERROR', json.dumps(e.get('status'))[:300]); sys.exit(2)
            ims=[im for n in e.get('outputs',{}).values() for im in n.get('images',[])]
            if ims:
                im=ims[0]; url=f"{HOST}/view?filename={im['filename']}&subfolder={im.get('subfolder','')}&type={im.get('type','output')}"
                outp=os.path.join(a.outdir,'moss_bbox.png')
                open(outp,'wb').write(urllib.request.urlopen(url, timeout=60).read())
                print('got', outp, round(time.time()-t0,1),'s'); return
        time.sleep(3)
    print('TIMEOUT'); sys.exit(3)
main()
