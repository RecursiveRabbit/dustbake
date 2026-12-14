#!/usr/bin/env python3
"""build_layers.py — write an OpenRaster document with n+1 full atlases.

Bottom layer is the consensus bake; above it one layer per camera, each an atlas
where that camera won every vote it could. Layers are FULL images (no masks): the
point is to erase a blurry region on the consensus and reveal a complete alternative
underneath, not to switch a layer on and off.

    build_layers.py --glb M --sheet S --cams C --atlas A --out D.ora [--bin PATH]

Runs one bake per camera with DUSTBAKE_ONLY_CAM=i; that is the expensive part
(~20 s each), so the atlas size sets the cost.
"""
import argparse, io, json, os, subprocess, sys, tempfile, zipfile
import numpy as np
from PIL import Image

def bake(binp, glb, sheet, cams, out, size, only=None):
    env=dict(os.environ, DUSTBAKE_MANIFEST=cams)
    if only is not None: env['DUSTBAKE_ONLY_CAM']=str(only)
    cmd=[binp,'bake',glb,sheet,out,'--views','16','--layout','golden','--cols','4',
         '--atlas',str(size),'--vote','best' if only is not None else 'median']
    r=subprocess.run(cmd, env=env, capture_output=True, text=True)
    if r.returncode!=0:
        sys.exit(f'bake failed (only={only}): {r.stderr[-400:]}')

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--glb',required=True); ap.add_argument('--sheet',required=True)
    ap.add_argument('--cams',required=True); ap.add_argument('--atlas',required=True)
    ap.add_argument('--out',required=True); ap.add_argument('--layer-size',type=int,default=1024)
    ap.add_argument('--bin',default=os.environ.get('DUSTBAKE_BIN','dustbake'))
    a=ap.parse_args()
    size=min(a.layer_size, Image.open(a.atlas).size[0])
    cs=json.load(open(a.cams))
    tmp=tempfile.mkdtemp(prefix='layers_')
    layers=[]
    cons=Image.open(a.atlas).convert('RGB')
    if cons.size!=(size,size): cons=cons.resize((size,size), Image.LANCZOS)  # ORA layers must match the document
    layers.append(('consensus (median)', cons))
    for i in range(len(cs)):
        p=os.path.join(tmp,f'cam{i}.png')
        bake(a.bin,a.glb,a.sheet,a.cams,p,size,only=i)
        f=cs[i]['fwd']
        az=np.degrees(np.arctan2(-f[2],-f[0]))%360
        el=np.degrees(np.arcsin(max(-1,min(1,-f[1]))))
        layers.append((f'cam {i:02d}  az {int(round(az)):3d}  el {int(round(el)):+3d}',
                       Image.open(p).convert('RGB')))
    W,H=cons.size
    stack=['<?xml version="1.0" encoding="UTF-8"?>', f'<image w="{W}" h="{H}" name="atlas" version="0.1">','<stack>']
    for n,(name,_) in enumerate(layers):
        stack.append(f'  <layer name="{name}" src="data/layer{n:02d}.png" x="0" y="0" visibility="visible" opacity="1.0"/>')
    stack+=['</stack>','</image>']
    with zipfile.ZipFile(a.out,'w') as z:
        z.writestr('mimetype','image/openraster', compress_type=zipfile.ZIP_STORED)
        z.writestr('stack.xml','\n'.join(stack), compress_type=zipfile.ZIP_DEFLATED)
        for n,(_,im) in enumerate(layers):
            b=io.BytesIO(); im.save(b,'PNG')
            z.writestr(f'data/layer{n:02d}.png', b.getvalue(), compress_type=zipfile.ZIP_DEFLATED)
        b=io.BytesIO(); cons.save(b,'PNG'); z.writestr('mergedimage.png', b.getvalue())
        t=cons.copy(); t.thumbnail((256,256)); b=io.BytesIO(); t.save(b,'PNG')
        z.writestr('Thumbnails/thumbnail.png', b.getvalue())
    print(f'layers: {len(layers)} layers -> {a.out} ({os.path.getsize(a.out)//1024} KB)')

main()
