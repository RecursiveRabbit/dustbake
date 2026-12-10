"""stylise.py — PS1-era control knobs applied to a baked atlas."""
import numpy as np, os, json
from PIL import Image
WS=os.getcwd()

def bayer4():
    return np.array([[0,8,2,10],[12,4,14,6],[3,11,1,9],[15,7,13,5]],np.float32)/16.0

def quantise(img, bits=5, dither=True):
    levels = 2**bits - 1
    a = img.copy()
    if dither:
        b = bayer4()
        h,w = a.shape[:2]
        t = np.tile(b, (h//4+1, w//4+1))[:h,:w]
        a = a + (t[...,None]-0.5)/levels
    return np.clip(np.round(a*levels)/levels, 0, 1)

def downsample(img, size):
    im = Image.fromarray((np.clip(img,0,1)*255).astype(np.uint8))
    return np.asarray(im.resize((size,size), Image.BILINEAR), np.float32)/255.0

def upscale_nearest(img, size):
    im = Image.fromarray((np.clip(img,0,1)*255).astype(np.uint8))
    return np.asarray(im.resize((size,size), Image.NEAREST), np.float32)/255.0

def streak(img, length=8, angle_deg=45, strength=0.6):
    """directional smear: the 'diagonal' look, made deliberate"""
    a = img.copy()
    n = max(1,int(length))
    acc = np.zeros_like(a)
    ang = np.radians(angle_deg)
    dx, dy = np.cos(ang), np.sin(ang)
    for k in range(n):
        off = int(round((k-(n-1)/2)*dx)), int(round((k-(n-1)/2)*dy))
        acc += np.roll(np.roll(a, off[1], axis=0), off[0], axis=1)
    return np.clip(a*(1-strength) + (acc/n)*strength, 0, 1)

if __name__ == "__main__":
    src = os.path.join(WS, 'renders/chair_ben/chair_ben_atlas_faces.png')
    a = np.asarray(Image.open(src).convert('RGB'), np.float32)/255.0
    A = a.shape[0]
    out = os.path.join(WS,'renders/chair_ben/style'); os.makedirs(out, exist_ok=True)
    variants = {
        '0_clean': a,
        '1_ps1_256_dither': quantise(upscale_nearest(downsample(a,256),A), bits=5, dither=True),
        '2_ps1_128_streak': quantise(upscale_nearest(downsample(streak(a, 12, 45, 0.7),128),A), bits=5, dither=True),
        '3_raw_streak': streak(a, 16, 45, 0.8),
    }
    for name, img in variants.items():
        Image.fromarray((np.clip(img,0,1)*255).astype(np.uint8)).save(os.path.join(out, f'{name}.png'))
        print('wrote', name)
