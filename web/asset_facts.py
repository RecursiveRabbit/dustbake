"""asset_facts.py — measured facts about a baked asset, no verdicts (ticket #1161, the facts leg).

Written 2026-12-13 for #1150 as `deliverables/lark-end-to-end-1150/asset_facts.py`; served
here so POST /grade CALLS this leg rather than re-implementing it. One module, no new
dependencies (numpy + PIL, both already used by postflight.py and present in the service's
interpreter).

Public API
----------
    facts(glb_path) -> dict        measured facts for one GLB. The atlas measured is the image
                                   the GLB itself embeds (what actually ships), decoded from
                                   its bufferView.
    bundle_facts(run_dir) -> dict  the facts block for one finished run directory (or for the
                                   `out/` directory itself): picks out/model_textured.glb.
    NoAtlas                        raised by bundle_facts when the GLB embeds no atlas image;
                                   the message names why — "refused by name", not a null.

THE RULES THIS MODULE KEEPS
---------------------------
* No verdict field. No quality, ok, usable, score, grade, band. Every number is a measurement
  with its denominator; the reader decides.
* No thresholds here. (postflight.py holds the job-failure floors; this module holds none.)
* Every fraction names what it divides: island_area_fraction is rasterised UV-triangle
  texels / atlas texels; island_black_fraction is black texels INSIDE that mask; and
  outside_black_fraction is black texels OUTSIDE it. The two are printed side by side and
  are allowed to disagree — that disagreement is the finding.

Field names (the block the row asks for):
    uv_coverage_fraction, island_area_fraction, island_black_fraction,
    outside_black_fraction, texel_density_per_cm, world_area_m2, triangles, materials
plus measured extras kept for the record: file, atlas_px, atlas_black_fraction, normal_map,
meshes, images, uv_bbox.

Notes on the arithmetic, so nobody has to reverse it:
* atlas_black_fraction = fraction of atlas pixels whose max(R,G,B) == 0 (pure black).
* texel_density_per_cm = atlas_width_px * sqrt(uv_area / world_area_m2) / 100
  (atlas px per UV unit x sqrt(UV per m^2) -> texels per metre -> per cm).
* world_area_m2 is the sum of triangle areas in the GLB's own units, read as metres.
* empty denominators come back None, never 0 and never a band.
"""
from __future__ import annotations

import io
import json
import struct
from pathlib import Path

import numpy as np
from PIL import Image

GLB_CANDIDATES = ("out/model_textured.glb", "model_textured.glb", "out/model.glb", "model.glb")


class NoAtlas(Exception):
    """A GLB with no embedded atlas image cannot have the atlas facts measured."""


def _load_glb(path):
    b = Path(path).read_bytes()
    magic, ver, length = struct.unpack("<4sII", b[:12])
    assert magic == b"glTF", path
    jlen, jtype = struct.unpack("<II", b[12:20])
    doc = json.loads(b[20:20 + jlen])
    binchunk = b""
    p = 20 + jlen
    if p < len(b):
        blen, btype = struct.unpack("<II", b[p:p + 8])
        binchunk = b[p + 8:p + 8 + blen]
    return doc, binchunk


def _accessor(doc, binchunk, idx):
    a = doc["accessors"][idx]
    bv = doc["bufferViews"][a["bufferView"]]
    start = bv.get("byteOffset", 0) + a.get("byteOffset", 0)
    ncomp = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}[a["type"]]
    ctype = {5126: np.float32, 5125: np.uint32, 5123: np.uint16, 5121: np.uint8}[a["componentType"]]
    itemsize = np.dtype(ctype).itemsize * ncomp
    stride = bv.get("byteStride", itemsize)
    count = a["count"]
    if stride == itemsize:
        return np.frombuffer(binchunk, dtype=ctype, count=count * ncomp, offset=start).reshape(count, ncomp)
    return np.array([np.frombuffer(binchunk, dtype=ctype, count=ncomp, offset=start + i * stride) for i in range(count)])


def _raster(islands, W, H):
    """Mask of texels covered by UV triangles; input Nx3x2 uv in [0,1].

    glTF TEXCOORD_0 v runs top-down: v=0 is the top image row, so the row is v*H.
    (The bake writes the atlas with that convention and views.rs samples ty = v*a;
    the old (1-v) flip was the same mistake th-1er fixed in views.rs, and with a
    half-atlas UV layout it read the unpainted half as islands — th-8b7 / c66c239ba9db.)
    """
    mask = np.zeros((H, W), dtype=bool)
    for tri in islands:
        xs = tri[:, 0] * W
        ys = tri[:, 1] * H
        x0, x1 = int(np.floor(xs.min())), int(np.ceil(xs.max()))
        y0, y1 = int(np.floor(ys.min())), int(np.ceil(ys.max()))
        x0 = max(x0, 0)
        y0 = max(y0, 0)
        x1 = min(x1, W - 1)
        y1 = min(y1, H - 1)
        if x1 < x0 or y1 < y0:
            continue
        px, py = np.meshgrid(np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5)
        ax, ay = xs[0], ys[0]
        bx, by = xs[1], ys[1]
        cx, cy = xs[2], ys[2]
        d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(d) < 1e-12:
            continue
        l1 = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / d
        l2 = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / d
        l3 = 1.0 - l1 - l2
        inside = (l1 >= -1e-9) & (l2 >= -1e-9) & (l3 >= -1e-9)
        mask[y0:y1 + 1, x0:x1 + 1] |= inside
    return mask


def facts(path):
    """Measured facts for one GLB (see module docstring). No verdicts, no thresholds."""
    path = Path(path)
    doc, binchunk = _load_glb(path)
    tris = 0
    uv_area = 0.0
    world_area = 0.0
    uv_tris = []
    uv_min = np.array([1e9, 1e9])
    uv_max = np.array([-1e9, -1e9])
    for m in doc.get("meshes", []):
        for pr in m.get("primitives", []):
            attrs = pr.get("attributes", {})
            pos = _accessor(doc, binchunk, attrs["POSITION"]).astype(np.float64)
            if "TEXCOORD_0" not in attrs:
                continue
            uv = _accessor(doc, binchunk, attrs["TEXCOORD_0"]).astype(np.float64)
            idx = (_accessor(doc, binchunk, pr["indices"]).astype(np.int64).ravel()
                   if "indices" in pr else np.arange(len(pos)))
            idx = idx.reshape(-1, 3)
            tris += len(idx)
            p0, p1, p2 = pos[idx[:, 0]], pos[idx[:, 1]], pos[idx[:, 2]]
            world_area += float((0.5 * np.linalg.norm(np.cross(p1 - p0, p2 - p0), axis=1)).sum())
            u0, u1, u2 = uv[idx[:, 0]], uv[idx[:, 1]], uv[idx[:, 2]]
            ua = 0.5 * np.abs((u1[:, 0] - u0[:, 0]) * (u2[:, 1] - u0[:, 1])
                              - (u2[:, 0] - u0[:, 0]) * (u1[:, 1] - u0[:, 1]))
            uv_area += float(ua.sum())
            uv_tris.append(np.stack([u0, u1, u2], axis=1))
            uv_min = np.minimum(uv_min, uv.min(axis=0))
            uv_max = np.maximum(uv_max, uv.max(axis=0))
    mats = doc.get("materials", [])
    has_normal = any("normalTexture" in mat for mat in mats)
    atlas = None
    for img in doc.get("images", []):
        if "bufferView" in img:
            bv = doc["bufferViews"][img["bufferView"]]
            raw = binchunk[bv.get("byteOffset", 0):bv.get("byteOffset", 0) + bv["byteLength"]]
            try:
                atlas = Image.open(io.BytesIO(raw)).convert("RGB")
            except Exception:
                atlas = None
            break
    out = {
        "file": path.name,
        "triangles": int(tris),
        "materials": len(mats),
        "meshes": len(doc.get("meshes", [])),
        "images": len(doc.get("images", [])),
        "normal_map": has_normal,
    }
    if uv_tris:
        out["uv_bbox"] = [round(float(uv_min[0]), 3), round(float(uv_max[0]), 3),
                          round(float(uv_min[1]), 3), round(float(uv_max[1]), 3)]
    else:
        out["uv_bbox"] = None
    if atlas is not None:
        arr = np.asarray(atlas).astype(np.int16)
        black = (arr.max(axis=2) == 0)
        W, H = atlas.size
        mask = _raster(np.concatenate(uv_tris, axis=0), W, H) if uv_tris else np.zeros((H, W), bool)
        out["atlas_px"] = [W, H]
        out["atlas_black_fraction"] = round(float(black.mean()), 4)
        out["island_area_fraction"] = round(float(mask.mean()), 4)
        out["island_black_fraction"] = round(float(black[mask].mean()), 4) if mask.any() else None
        out["outside_black_fraction"] = round(float(black[~mask].mean()), 4) if (~mask).any() else None
    else:
        out["atlas_px"] = None
        out["atlas_black_fraction"] = None
        out["island_area_fraction"] = None
        out["island_black_fraction"] = None
        out["outside_black_fraction"] = None
    out["uv_coverage_fraction"] = round(float(min(uv_area, 1.0)), 4)
    if world_area > 0 and atlas is not None and uv_area > 0:
        out["texel_density_per_cm"] = round(float(atlas.size[0] * (uv_area / world_area) ** 0.5 / 100.0), 2)
    else:
        out["texel_density_per_cm"] = None
    out["world_area_m2"] = round(world_area, 6)
    return out


def bundle_facts(run_dir):
    """The facts block for one run directory (or its `out/`).

    Picks out/model_textured.glb (falling back to the untextured model only if no textured
    one exists — and then NoAtlas is raised, because an asset without an atlas cannot
    report atlas facts). Raises NoAtlas, by name, when the GLB embeds no atlas image.
    """
    run_dir = Path(run_dir)
    for rel in GLB_CANDIDATES:
        p = run_dir / rel
        if p.exists():
            break
    else:
        raise FileNotFoundError(
            "no GLB in %s (looked for %s)" % (run_dir, ", ".join(GLB_CANDIDATES)))
    f = facts(p)
    if f.get("atlas_px") is None:
        raise NoAtlas(
            "%s embeds no atlas image: island_area_fraction, island_black_fraction, "
            "outside_black_fraction and texel_density_per_cm are unmeasured without one "
            "(the facts block is refused rather than filled with nulls)" % p.name)
    return f


if __name__ == "__main__":
    import sys
    print(json.dumps([facts(p) for p in sys.argv[1:]], indent=1))
