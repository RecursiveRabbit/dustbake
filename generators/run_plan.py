#!/usr/bin/env python3
"""run_plan.py — execute a layered capture/generation plan.

Plan shape (see plans/chair_layered.json):
  model, prompt, negative, passes[]
  pass: name, cols, rows, tile, pad?, views[], refs? (earlier pass names)
        prompt? control? control_strength? seed? steps? cfg? latent?

Stages per plan:
  1. dustbake capture  -> <pass>_depth.png and <pass>_depth_labels.png + groups.json
  2. qwen21 per pass   -> <pass>_paint.png, with earlier passes as references
  3. dustbake bake-groups -> atlas.png (optional --bake)

The camera is the contract: every pass carries its own tile size, grid and
cameras, and bake-groups consumes them without re-deriving anything.
"""
import argparse, hashlib, json, os, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import qwen21  # noqa: E402

try:
    import comfy  # noqa: E402
except Exception:
    comfy = None


def run(cmd, dry=False):
    print("+", " ".join(cmd))
    if dry:
        return 0
    return subprocess.run(cmd, check=False).returncode


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", required=True)
    ap.add_argument("--out", help="output directory (default: plan.out or out/<plan name>)")
    ap.add_argument("--model", help="override plan.model")
    ap.add_argument("--dustbake", default=os.environ.get("DUSTBAKE_BIN", "dustbake/target/release/dustbake"))
    ap.add_argument("--comfy", default=os.environ.get("COMFY_HOST", "http://10.0.0.72:8188"))
    ap.add_argument("--capture", dest="capture", action="store_true", default=True)
    ap.add_argument("--no-capture", dest="capture", action="store_false")
    ap.add_argument("--only", action="append", default=[], help="run only this pass name (repeat)")
    ap.add_argument("--force", action="store_true", help="regenerate even if paint exists")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--print-graph", action="store_true")
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--mock", action="store_true", help="copy depth to paint; test plumbing only")
    ap.add_argument("--bake", action="store_true")
    ap.add_argument("--atlas", type=int, default=2048)
    ap.add_argument("--vote", default="median")
    ap.add_argument("--seed", type=int, help="override every pass seed")
    ap.add_argument("--steps", type=int, help="override every pass steps")
    ap.add_argument("--cfg", type=float, help="override every pass cfg")
    ap.add_argument("--control-strength", type=float, help="override every pass control strength")
    ap.add_argument("--timeout", type=int, default=900)
    args = ap.parse_args(argv)

    plan = json.load(open(args.plan))
    out = args.out or plan.get("out") or os.path.join("out", plan.get("name", "plan"))
    model = args.model or plan.get("model")
    os.makedirs(out, exist_ok=True)

    if args.capture and model and not args.dry_run:
        rc = run([args.dustbake, "capture", model, args.plan, out])
        if rc != 0:
            raise SystemExit("capture failed")

    if comfy is not None:
        comfy.HOST = args.comfy.rstrip("/")

    results = []
    wanted = set(args.only)
    for p in plan["passes"]:
        name = p["name"]
        if wanted and name not in wanted:
            continue
        tile = int(p["tile"])
        cols = int(p["cols"])
        rows = int(p.get("rows", 1))
        width, height = cols * tile, rows * tile
        # Labels are a MOSS-era aid. With an explicit ControlNet they are white
        # geometry the model can paint, so the clean depth sheet is the default.
        use_labels = bool(p.get("labels", plan.get("labels", False)))
        depth = os.path.join(out, f"{name}_depth{'_labels' if use_labels else ''}.png")
        if not os.path.exists(depth):
            depth = os.path.join(out, f"{name}_depth.png")
        paint = os.path.join(out, f"{name}_paint.png")
        refs = [os.path.join(out, f"{r}_paint.png") for r in p.get("refs", [])]
        missing = [r for r in refs if not os.path.exists(r)]
        if missing and not args.dry_run and not args.mock:
            raise SystemExit(f"pass {name}: missing reference(s): {missing}")
        if os.path.exists(paint) and not args.force and not args.dry_run:
            print(f"skip {name}: {paint} exists (use --force)")
            results.append({"name": name, "paint": paint, "skipped": True})
            continue

        if args.mock:
            from PIL import Image
            Image.open(depth).convert("RGB").save(paint)
            print(f"== pass {name}: mock paint {paint} (no model)")
            results.append({"name": name, "paint": paint, "mock": True})
            continue

        prompt = p.get("prompt") or plan.get("prompt", "")
        negative = p.get("negative") or plan.get("negative") or qwen21.NEG_DEFAULT
        seed = args.seed if args.seed is not None else int(p.get("seed", 7))
        steps = args.steps if args.steps is not None else int(p.get("steps", 30))
        cfg = args.cfg if args.cfg is not None else float(p.get("cfg", 4.0))
        strength = args.control_strength if args.control_strength is not None else float(p.get("control_strength", 0.75))
        want_control = bool(p.get("control", True))
        use_control = want_control and os.path.exists(depth)
        if want_control and not os.path.exists(depth) and not args.dry_run:
            raise SystemExit(f"pass {name}: control requested but {depth} is missing")
        resolution = max(width, height)
        latent = p.get("latent", "auto")

        print(f"\n== pass {name}: {cols}x{rows} x {tile}px -> {width}x{height}, "
              f"control={use_control}, refs={len(refs)}", flush=True)
        depth_name = None
        ref_names = []
        if not args.dry_run and not args.print_graph:
            if comfy is None:
                raise SystemExit("cannot import comfy helper")
            if use_control:
                depth_name = comfy.upload(depth)
            ref_names = [comfy.upload(r) for r in refs]

        graph, meta = qwen21.build_graph(
            prompt, negative=negative, depth=depth if use_control else None, refs=refs,
            width=width, height=height, resolution=resolution, seed=seed, steps=steps, cfg=cfg,
            control_strength=strength, latent=latent, prefix=f"dustbake/{name}",
            depth_image_name=depth_name, ref_image_names=ref_names,
        )
        if args.validate or args.print_graph:
            qwen21.schema_check(graph, args.comfy, verbose=args.print_graph)
        if args.print_graph:
            print(json.dumps(graph, indent=2))
            return 0
        if args.dry_run:
            print(json.dumps(meta, indent=2))
            results.append({"name": name, **meta})
            continue

        t0 = time.time()
        img, secs = comfy.run(graph, timeout=args.timeout)
        comfy.download(img, paint)
        meta.update({"paint": paint, "seconds": secs, "wall": round(time.time() - t0, 1),
                     "depth": depth if use_control else None, "refs": refs,
                     "graph_sha256": hashlib.sha256(
                         json.dumps(graph, sort_keys=True).encode()).hexdigest()})
        with open(os.path.join(out, f"{name}_paint.json"), "w") as f:
            json.dump(meta, f, indent=2)
        print(f"== pass {name}: {paint} in {secs}s")
        results.append(meta)

    with open(os.path.join(out, "plan_run.json"), "w") as f:
        json.dump({"plan": args.plan, "model": model, "results": results}, f, indent=2)

    if args.bake and model:
        groups = os.path.join(out, "groups.json")
        atlas = os.path.join(out, "atlas.png")
        rc = run([args.dustbake, "bake-groups", model, groups, atlas,
                  "--atlas", str(args.atlas), "--vote", args.vote], dry=args.dry_run)
        if rc != 0:
            raise SystemExit("bake-groups failed")
    print("\ndone:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
