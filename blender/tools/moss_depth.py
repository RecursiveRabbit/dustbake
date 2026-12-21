"""moss_depth.py — PIPELINE §4 graph: MOSS-Image SFT + depth LoRA, depth in the text encoder."""
import sys, os, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comfy

UNET = "moss_image_sft_int8_convrot.safetensors"
LORA = "moss_depth_control_thedeoxen.safetensors"
CLIP = "qwen3.5_9b_w4a8_gptq.safetensors"
VAE  = "flux2-vae_small.safetensors"
POS = ("worn grey industrial metal hull plating, matte painted steel panels, subtle grime, "
       "flat even lighting, hand-painted game texture, muted, low contrast, no colour cast")
NEG = ("photo, 3d render, dramatic lighting, heavy shadow, depth of field, text, watermark, "
       "blurry, noise, grain, speckle, saturated, comic outline, high contrast, "
       "wall, room, background scenery, floor, horizon")

def graph(image_name, seed=7, steps=30, cfg=4.0, res=1024, prompt=None, res_h=None, neg=None):
    enc = lambda prompt: {
        "clip": ["3", 0], "prompt": prompt, "edit_format": "ai-toolkit",
        "images.image_0": ["5", 0], "image_strength": 1.0, "vae": ["4", 0]}
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET, "weight_dtype": "default"}},
        "2": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": LORA, "strength_model": 1.0}},
        "3": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP, "type": "moss_image"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "5": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "6": {"class_type": "TextEncodeMOSSImageEdit", "inputs": enc(prompt or POS)},
        "7": {"class_type": "TextEncodeMOSSImageEdit", "inputs": enc(neg if neg else NEG)},
        "8": {"class_type": "EmptyLatentImage", "inputs": {"width": res, "height": res_h or res, "batch_size": 1}},
        "9": {"class_type": "KSampler", "inputs": {"model": ["2", 0], "seed": seed, "steps": steps, "cfg": cfg,
              "sampler_name": "euler", "scheduler": "simple", "positive": ["6", 0], "negative": ["7", 0],
              "latent_image": ["8", 0], "denoise": 1.0}},
        "10": {"class_type": "VAEDecode", "inputs": {"samples": ["9", 0], "vae": ["4", 0]}},
        "11": {"class_type": "SaveImage", "inputs": {"images": ["10", 0], "filename_prefix": "lark/moss_depth"}},
    }

if __name__ == "__main__":
    src, out = sys.argv[1], sys.argv[2]
    prompt = sys.argv[3] if len(sys.argv) > 3 else None
    resarg = sys.argv[4] if len(sys.argv) > 4 else '1024'
    if 'x' in resarg:
        res, res_h = [int(v) for v in resarg.split('x')]
    else:
        res, res_h = int(resarg), None
    if prompt:
        print("prompt:", prompt)
    name = comfy.upload(src)
    img, secs = comfy.run(graph(name, prompt=prompt, res=res, res_h=res_h), timeout=900)
    p, n = comfy.download(img, out)
    print(json.dumps({"src": src, "uploaded_as": name, "out": p, "bytes": n, "seconds": secs}))
