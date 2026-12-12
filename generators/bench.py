#!/usr/bin/env python3
"""bench.py — score a generated plan output against its depth sheets.

For each pass in groups.json: per-panel silhouette IoU (raw and bbox-normalised),
border key and its uniformity, foreground fraction, and cross-panel mean-RGB spread.
Use this before comparing candidates or retiring MOSS.

  python3 generators/bench.py --dir out/chair_layered_qwen
  python3 generators/bench.py --dir out/chair_layered_qwen --json out/bench.json --min-iou 0.90
"""
import argparse, json, os, sys
import numpy as np
from PIL import Image


def panels(im, cols, rows):
    w, h = im.size
    cw, ch = w // cols, h // rows
    for r in range(rows):
        for c in range(cols):
            yield im.crop((c * cw, r * ch, (c + 1) * cw, (r + 1) * ch))


def fgmask(im, tol=42):
    a = np.asarray(im.convert("RGB")).astype(np.int16)
    h, w, _ = a.shape
    border = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])
    key = np.median(border, axis=0)
    m = np.sqrt(((a - key) ** 2).sum(2)) > tol
    return m, key, float(border.std(axis=0).mean())


def bbox(m):
    ys, xs = np.where(m)
    if len(xs) == 0:
        return None
    return int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())


def crop_resize(m, b, n=128):
    x0, x1, y0, y1 = b
    im = Image.fromarray((m[y0:y1 + 1, x0:x1 + 1] * 255).astype("uint8")).resize((n, n), Image.NEAREST)
    return np.asarray(im) > 127


def score_pass(base, name, cols, rows):
    d = Image.open(os.path.join(base, f"{name}_depth.png")).convert("L")
    p = Image.open(os.path.join(base, f"{name}_paint.png")).convert("RGB")
    raw, bbiou, fills, keys, stds, means = [], [], [], [], [], []
    for dp, pp in zip(panels(d, cols, rows), panels(p, cols, rows)):
        dm = np.asarray(dp) > 40
        pm, k, bs = fgmask(pp)
        bd, bp = bbox(dm), bbox(pm)
        u = (dm | pm).sum()
        raw.append(float((dm & pm).sum() / u) if u else 0.0)
        if bd and bp:
            a, b = crop_resize(dm, bd), crop_resize(pm, bp)
            u = (a | b).sum()
            bbiou.append(float((a & b).sum() / u) if u else 0.0)
        fills.append(float(pm.mean()))
        keys.append(k)
        stds.append(bs)
        if pm.any():
            means.append(np.asarray(pp).astype(float)[pm].mean(axis=0))
    means = np.array(means)
    return {
        "pass": name, "size": list(p.size), "panels": cols * rows,
        "raw_iou_mean": round(float(np.mean(raw)), 4),
        "raw_iou_min": round(float(np.min(raw)), 4),
        "bbox_iou_mean": round(float(np.mean(bbiou)), 4) if bbiou else None,
        "bbox_iou_min": round(float(np.min(bbiou)), 4) if bbiou else None,
        "key": [int(v) for v in np.median(np.array(keys), axis=0)],
        "border_std_mean": round(float(np.mean(stds)), 2),
        "fg_fraction_mean": round(float(np.mean(fills)), 4),
        "palette_spread": [round(float(v), 3) for v in (means.std(0) / (means.mean(0) + 1e-6))] if len(means) > 1 else None,
        "per_panel_raw": [round(v, 3) for v in raw],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--json", help="write the scores here")
    ap.add_argument("--min-iou", type=float, default=None, help="exit non-zero if any pass mean is below this")
    args = ap.parse_args(argv)
    manifest = json.load(open(os.path.join(args.dir, "groups.json")))
    rows = []
    for p in manifest["passes"]:
        if not os.path.exists(os.path.join(args.dir, p["name"] + "_paint.png")):
            print(f"skip {p['name']}: no paint")
            continue
        r = score_pass(args.dir, p["name"], p["cols"], p["rows"])
        rows.append(r)
        print(f"{r['pass']:14s} {r['size'][0]}x{r['size'][1]}  raw {r['raw_iou_mean']:.3f} "
              f"(min {r['raw_iou_min']:.3f})  bbox {r['bbox_iou_mean']:.3f}  "
              f"key {r['key']} std {r['border_std_mean']:.1f}  fill {r['fg_fraction_mean']:.3f}")
        if r["palette_spread"]:
            print(f"{'':14s} palette spread {r['palette_spread']}")
    out = {"dir": args.dir, "passes": rows}
    if args.json:
        json.dump(out, open(args.json, "w"), indent=2)
        print("wrote", args.json)
    if args.min_iou is not None:
        bad = [r["pass"] for r in rows if r["raw_iou_mean"] < args.min_iou]
        if bad:
            print("below min IoU:", ", ".join(bad))
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
