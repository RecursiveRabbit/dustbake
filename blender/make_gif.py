"""make_gif.py <dir> — assemble <dir>/spin/f*.png into <dir>/spin.gif (shared palette)."""
import sys, os, glob
from PIL import Image
d=sys.argv[1]
fs=sorted(glob.glob(os.path.join(d,'spin','f*.png')))
ims=[Image.open(f).convert('RGB') for f in fs]
pal=ims[0].convert('P', palette=Image.ADAPTIVE, colors=128)
out=[im.quantize(palette=pal, dither=Image.FLOYDSTEINBERG) for im in ims]
out[0].save(os.path.join(d,'spin.gif'), save_all=True, append_images=out[1:], duration=70, loop=0, optimize=False)
print('gif', len(ims), 'frames ->', os.path.join(d,'spin.gif'))
