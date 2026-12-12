#!/usr/bin/env python3
"""qwen21.py — Qwen-Image 2.1 + optional Fun-ControlNet-Union + up to 16 references.

One command generates one image from:
  - a prompt (material spec, not a mood)
  - an optional depth/control image (ControlNet)
  - 0..16 optional reference images (seen by the text encoder)
  - a target size, seed and sampler settings
  - the text-encoder latent, or a plain empty latent for non-square sizes

The graph is built for ComfyUI's API (/prompt), not the UI. Use --print-graph to
inspect it and --validate to check every class/input against the running server
before any weights are installed. The model filenames are flags, so the script is
not tied to one checkpoint.

Example:
  python3 generators/qwen21.py \
    --depth out/chair/hero_depth_labels.png \
    --ref out/chair/hero_paint.png \
    --prompt "worn red leather, brass rivets, matte, flat light" \
    --width 1024 --height 1024 --out out/chair/hero_paint.png
"""
import argparse, hashlib, json, os, sys, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "blender", "tools"))
try:
    import comfy  # noqa: E402  (upload/run/download; honours COMFY_HOST)
except Exception:
    comfy = None

DEFAULT_UNET = "qwen_image_2.1_int8_convrot.safetensors"
DEFAULT_CLIP = "qwen3vl_8b_int8_convrot.safetensors"
DEFAULT_VAE = "qwen_image_2.1_vae_bf16.safetensors"
DEFAULT_PATCH = "qwen_image_2.1_fun_controlnet_union_int8_convrot.safetensors"

POS_PREFIX = (
    "Preview of an unlit textured game asset on a solid flat #00B140 background. "
    "The image is a contact sheet of the same object; panels are ordered left to right, "
    "top to bottom. Repaint every panel as one coherent material design. Keep each "
    "panel's silhouette, framing and camera exactly; do not add, remove or move geometry. "
    "Flat even lighting, no cast shadows on the background, no text, no labels, no grid lines. "
)
NEG_DEFAULT = (
    "text, letters, numbers, labels, watermark, grid lines, borders, frame, seam, "
    "photo, dramatic lighting, heavy shadow, depth of field, glossy highlight, "
    "background scenery, floor, horizon, wall, room, saturated colour cast"
)


def node(class_type, **inputs):
    return {"class_type": class_type, "inputs": inputs}


def build_graph(
    prompt,
    negative=NEG_DEFAULT,
    depth=None,
    refs=(),
    width=1024,
    height=1024,
    resolution=None,
    unet=DEFAULT_UNET,
    clip=DEFAULT_CLIP,
    vae=DEFAULT_VAE,
    patch=DEFAULT_PATCH,
    control_strength=0.75,
    control_start=0.0,
    control_end=1.0,
    seed=7,
    steps=30,
    cfg=4.0,
    sampler="euler",
    scheduler="simple",
    cache="auto",
    cache_dtype="int8",
    latent="auto",
    prefix="qwen21",
    depth_image_name=None,
    ref_image_names=(),
):
    """Return (graph, meta). All image inputs are names already uploaded to ComfyUI."""
    if len(refs) > 16:
        raise ValueError("Qwen-Image 2.1 accepts at most 16 reference images")
    if resolution is None:
        resolution = max(width, height)
    g = {
        "1": node("UNETLoader", unet_name=unet, weight_dtype="default"),
        "2": node("CLIPLoader", clip_name=clip, type="qwen_image"),
        "3": node("VAELoader", vae_name=vae),
    }
    model = ["1", 0]
    if depth is not None:
        g["4"] = node("ModelPatchLoader", name=patch)
        g["5"] = node("LoadImage", image=depth_image_name or depth)
        g["6"] = node("QwenImageDiffsynthControlnet",
                      model=model, model_patch=["4", 0], vae=["3", 0], image=["5", 0],
                      strength=float(control_strength),
                      start_percent=float(control_start), end_percent=float(control_end))
        model = ["6", 0]
    enc_inputs = {
        "clip": ["2", 0],
        "prompt": POS_PREFIX + prompt,
        "negative_prompt": negative,
        "resolution": int(resolution),
    }
    names = list(ref_image_names or refs)
    if names:
        for i, name in enumerate(names):
            nid = str(20 + i)
            g[nid] = node("LoadImage", image=name)
            enc_inputs["images.image_%d" % (i + 1)] = [nid, 0]
    else:
        # COMFY_AUTOGROW_V3 with min 0: an explicit empty container is the
        # zero-reference form; with references the dotted keys are the form.
        enc_inputs["images"] = []
    enc_inputs["vae"] = ["3", 0]
    g["7"] = node("TextEncodeQwenImage21", **enc_inputs)

    # The text-encoder node returns a LATENT sized from the reference set/resolution.
    # For a non-square target, or when explicitly asked, use a plain empty latent.
    use_text_latent = latent == "text" or (latent == "auto" and width == height and resolution == width)
    if use_text_latent:
        latent_in = ["7", 2]
        latent_src = "text-encoder"
    else:
        g["12"] = node("EmptyLatentImage", width=int(width), height=int(height), batch_size=1)
        latent_in = ["12", 0]
        latent_src = "empty"

    g["8"] = node("QwenImage21Cache", model=model, device=cache, dtype=cache_dtype)
    g["9"] = node("KSampler", model=["8", 0], seed=int(seed), steps=int(steps), cfg=float(cfg),
                  sampler_name=sampler, scheduler=scheduler,
                  positive=["7", 0], negative=["7", 1], latent_image=latent_in, denoise=1.0)
    g["10"] = node("VAEDecode", samples=["9", 0], vae=["3", 0])
    g["11"] = node("SaveImage", images=["10", 0], filename_prefix=prefix)

    meta = {
        "unet": unet, "clip": clip, "vae": vae, "patch": patch if depth is not None else None,
        "depth": depth, "refs": list(refs), "width": width, "height": height,
        "resolution": resolution, "latent": latent_src,
        "control_strength": control_strength, "control_start": control_start,
        "control_end": control_end, "seed": seed, "steps": steps, "cfg": cfg,
        "sampler": sampler, "scheduler": scheduler, "cache": cache,
        "cache_dtype": cache_dtype, "prompt": prompt, "negative": negative,
    }
    return g, meta


def schema_check(graph, host, verbose=False):
    """Check node classes and required inputs against /object_info. Raises on mismatch."""
    base = host.rstrip("/") + "/object_info/"
    cache = {}
    problems = []
    for nid, n in graph.items():
        ct = n["class_type"]
        if ct not in cache:
            try:
                with urllib.request.urlopen(base + ct, timeout=20) as r:
                    cache[ct] = json.load(r)
            except Exception as e:
                problems.append("%s (%s): cannot fetch schema: %s" % (nid, ct, e))
                continue
        info = cache[ct][ct]
        req = info.get("input", {}).get("required", {})
        for key in req:
            if key not in n["inputs"]:
                # COMFY_AUTOGROW_V3 expands to dotted keys (images.image_1) in
                # the API; the container itself is not sent in that form.
                if any(k.startswith(key + ".") for k in n["inputs"]):
                    continue
                problems.append("%s (%s): missing required input %r" % (nid, ct, key))
        for key in n["inputs"]:
            # dynamic autogrow keys look like images.image_3; accept them if the
            # prefix is declared.
            basekey = key.split(".")[0]
            if key not in req and basekey not in req and key not in info.get("input", {}).get("optional", {}):
                problems.append("%s (%s): unknown input %r" % (nid, ct, key))
        if verbose:
            print("  %-3s %-32s ok" % (nid, ct))
    if problems:
        raise SystemExit("schema check failed:\n  " + "\n  ".join(problems))
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--negative", default=NEG_DEFAULT)
    ap.add_argument("--depth", help="depth/control image (optional)")
    ap.add_argument("--ref", action="append", default=[], help="reference image (repeat, max 16)")
    ap.add_argument("--width", type=int, default=1024)
    ap.add_argument("--height", type=int, default=1024)
    ap.add_argument("--resolution", type=int, default=None, help="text-encoder reference resolution")
    ap.add_argument("--unet", default=DEFAULT_UNET)
    ap.add_argument("--clip", default=DEFAULT_CLIP)
    ap.add_argument("--vae", default=DEFAULT_VAE)
    ap.add_argument("--patch", default=DEFAULT_PATCH)
    ap.add_argument("--control-strength", type=float, default=0.75)
    ap.add_argument("--control-start", type=float, default=0.0)
    ap.add_argument("--control-end", type=float, default=1.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--steps", type=int, default=30)
    ap.add_argument("--cfg", type=float, default=4.0)
    ap.add_argument("--sampler", default="euler")
    ap.add_argument("--scheduler", default="simple")
    ap.add_argument("--cache", default="auto", choices=["auto", "gpu", "cpu", "off"])
    ap.add_argument("--cache-dtype", default="int8", choices=["default", "int8", "int4"])
    ap.add_argument("--latent", default="auto", choices=["auto", "text", "empty"])
    ap.add_argument("--prefix", default="qwen21")
    ap.add_argument("--out", help="download the result here")
    ap.add_argument("--manifest", help="write the run metadata here")
    ap.add_argument("--comfy", default=os.environ.get("COMFY_HOST", "http://10.0.0.72:8188"))
    ap.add_argument("--print-graph", action="store_true")
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args(argv)

    depth_name = None
    ref_names = []
    if not args.dry_run and not args.print_graph:
        if comfy is None:
            raise SystemExit("cannot import comfy helper from blender/tools/comfy.py")
        comfy.HOST = args.comfy.rstrip("/")
        if args.depth:
            depth_name = comfy.upload(args.depth)
        ref_names = [comfy.upload(p) for p in args.ref]

    graph, meta = build_graph(
        args.prompt, negative=args.negative, depth=args.depth, refs=args.ref,
        width=args.width, height=args.height, resolution=args.resolution,
        unet=args.unet, clip=args.clip, vae=args.vae, patch=args.patch,
        control_strength=args.control_strength, control_start=args.control_start,
        control_end=args.control_end, seed=args.seed, steps=args.steps, cfg=args.cfg,
        sampler=args.sampler, scheduler=args.scheduler, cache=args.cache,
        cache_dtype=args.cache_dtype, latent=args.latent, prefix=args.prefix,
        depth_image_name=depth_name, ref_image_names=ref_names,
    )
    if args.validate or args.print_graph:
        schema_check(graph, args.comfy, verbose=args.print_graph)
    if args.print_graph:
        print(json.dumps(graph, indent=2))
        return 0
    if args.dry_run:
        print(json.dumps(meta, indent=2))
        return 0

    t0 = time.time()
    img, secs = comfy.run(graph, timeout=args.timeout)
    out = args.out or os.path.join("out", os.path.basename(img["filename"]))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    comfy.download(img, out)
    meta.update({"out": out, "seconds": secs, "wall": round(time.time() - t0, 1),
                 "comfy": args.comfy, "graph_sha256": hashlib.sha256(
                     json.dumps(graph, sort_keys=True).encode()).hexdigest()})
    if args.manifest:
        with open(args.manifest, "w") as f:
            json.dump(meta, f, indent=2)
    print(json.dumps({"out": out, "seconds": secs, "latent": meta["latent"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
