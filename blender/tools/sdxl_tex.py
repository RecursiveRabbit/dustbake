"""sdxl_tex.py — SDXL + depth ControlNet + optional LoRA, for texture sheets."""
import sys, os, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comfy

def graph(image_name, prompt, neg, ckpt="sd_xl_turbo_1.0_fp16.safetensors", lora=None, lora_w=0.6,
          seed=11, steps=30, cfg=5.5, w=2048, h=1024, strength=0.85, end=1.0,
          sampler_name="dpmpp_2m", scheduler="karras"):
    g = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": neg, "clip": ["1", 1]}},
        "4": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "5": {"class_type": "ControlNetLoader", "inputs": {"control_net_name": "sdxl_depth_fp16.safetensors"}},
        "6": {"class_type": "ControlNetApplyAdvanced",
              "inputs": {"positive": ["2", 0], "negative": ["3", 0], "control_net": ["5", 0],
                         "image": ["4", 0], "strength": strength, "start_percent": 0.0, "end_percent": end}},
        "7": {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
        "8": {"class_type": "KSampler",
              "inputs": {"model": ["1", 0], "positive": ["6", 0], "negative": ["6", 1],
                         "latent_image": ["7", 0], "seed": seed, "steps": steps, "cfg": cfg,
                         "sampler_name": sampler_name, "scheduler": scheduler, "denoise": 1.0}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["1", 2]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": "lark/sdxl"}},
    }
    if lora:
        g["11"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": lora, "strength_model": lora_w}}
        g["8"]["inputs"]["model"] = ["11", 0]
    return g

if __name__ == "__main__":
    src, out = sys.argv[1], sys.argv[2]
    prompt = sys.argv[3]
    lora = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] != "-" else None
    ckpt = sys.argv[5] if len(sys.argv) > 5 else "sd_xl_turbo_1.0_fp16.safetensors"
    w = int(sys.argv[6]) if len(sys.argv) > 6 else 1024
    h = int(sys.argv[7]) if len(sys.argv) > 7 else 512
    name = comfy.upload(src)
    img, secs = comfy.run(graph(name, prompt,
        "photo, dramatic lighting, harsh shadow, depth of field, blur, noise, grain, text, watermark, wall, room, floor, tiling pattern, repeating ornament",
        lora=lora, ckpt=ckpt, w=w, h=h), timeout=900)
    p, n = comfy.download(img, out)
    print(json.dumps({"out": p, "bytes": n, "seconds": secs}))
