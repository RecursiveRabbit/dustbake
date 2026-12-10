"""label.py — tile the depth views into a labelled sheet (pod-side, needs PIL)."""
import sys, os, json
sys.path.insert(0, 'tools')
from png16 import decode16
from PIL import Image, ImageDraw, ImageFont
import numpy as np
WS = os.getcwd()
JOB = json.load(open(os.path.join(WS, open(os.path.join(WS,'pipeline','job_path.txt')).read().strip())))
D = os.path.join(WS, JOB['out_dir'], 'depth')
meta = json.load(open(os.path.join(D, 'meta.json')))
views = meta['views']; T = meta['tile']; cols = JOB.get('grid_cols', 4)
rows = (len(views) + cols - 1) // cols
sheet = Image.new('L', (T*cols, T*rows), 0); dr = ImageDraw.Draw(sheet)
font = ImageFont.load_default(size=max(18, T//22))
for i, (az, el) in enumerate(views):
    a = decode16(os.path.join(D, f'v{i:02d}.png'))
    tile = Image.fromarray((np.clip(a, 0, 1)*255).astype(np.uint8))
    x, y = (i % cols)*T, (i // cols)*T
    sheet.paste(tile, (x, y))
    txt = 'TOP-DOWN' if el >= 89 else f'AZ {az:.0f}°  EL {el:+.0f}°'
    dr.text((x+8, y+6), txt, fill=255, font=font)
out = os.path.join(WS, JOB['out_dir'], f'{JOB["name"]}_depth_labelled.png')
sheet.save(out)
print('SHEET', out, sheet.size)
