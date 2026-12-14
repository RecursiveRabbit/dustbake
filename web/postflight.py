"""postflight.py — does the bake correspond to the image MOSS handed us?

The service must not report success for a render it has not compared to anything.
This module measures, per finished view, the object's coverage and its silhouette
IoU against the best-matching MOSS panel (both cropped to their bounding boxes, so
framing is not the question), and measures the atlas it baked. The floors below are
declared once; a job that misses them fails with the numbers in its message.

Measured 2026-12-14 on real artifacts, for the record:
  empty render (672 m object, nothing in frame): coverage 0.000, IoU 0.000, island area 0.6 %, island black 0.98
  chair:  coverage 0.20-0.30, IoU 0.41-0.52, island area 61 %, island black 0.30
  ship:   coverage 0.04-0.06, IoU 0.30-0.47, island area 10 %, island black 0.91
  knob:   coverage 0.17-0.18, IoU 0.68-0.73, island area 59 %, island black 0.39
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

import numpy as np
from PIL import Image

GREEN = np.array([0, 177, 64], dtype=np.int16)
LABEL_BAND = 48
FLOORS = {
    "view_bg_fraction_min": 0.005,   # object pixels / frame pixels
    "view_iou_min": 0.20,            # silhouette IoU vs the best MOSS panel
    "views_required": 3,             # of the finished views
    "island_area_min": 0.01,         # rasterised UV-island area / atlas area
    "island_black_max": 0.95,        # black share inside the islands
}


def _rgb(path: Path) -> np.ndarray:
    return np.asarray(Image.open(path).convert("RGB")).astype(np.int16)


def _mask_from_bg(arr: np.ndarray, bg: np.ndarray, tol: int) -> np.ndarray:
    return np.abs(arr - bg).max(axis=2) > tol


def _crop_resize(mask: np.ndarray, size: int = 128) -> tuple[np.ndarray, int]:
    ys, xs = np.where(mask)
    if len(ys) == 0:
        return np.zeros((size, size), dtype=bool), 0
    crop = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    img = Image.fromarray((crop * 255).astype(np.uint8)).resize((size, size), Image.BILINEAR)
    return (np.asarray(img) > 127), int(mask.sum())


def _panels(moss: np.ndarray) -> list[tuple[int, int, np.ndarray]]:
    h, w, _ = moss.shape
    cols = 4
    tile = w // cols
    rows = h // tile
    out = []
    for row in range(rows):
        for col in range(cols):
            pan = moss[row * tile:(row + 1) * tile, col * tile:(col + 1) * tile].copy()
            pan[:LABEL_BAND, :] = GREEN          # the AZ/EL label band is not the object
            out.append((row, col, _crop_resize(_mask_from_bg(pan, GREEN, 60))[0]))
    return out


def _glb_parts(path: Path) -> tuple[dict, bytes]:
    b = path.read_bytes()
    magic, _ver, _length = struct.unpack("<4sII", b[:12])
    if magic != b"glTF":
        raise ValueError("not a GLB")
    jlen, _jtype = struct.unpack("<II", b[12:20])
    doc = json.loads(b[20:20 + jlen])
    binchunk = b""
    p = 20 + jlen
    if p < len(b):
        blen, _btype = struct.unpack("<II", b[p:p + 8])
        binchunk = b[p + 8:p + 8 + blen]
    return doc, binchunk


def _accessor(doc: dict, binchunk: bytes, idx: int) -> np.ndarray:
    a = doc["accessors"][idx]
    bv = doc["bufferViews"][a["bufferView"]]
    start = bv.get("byteOffset", 0) + a.get("byteOffset", 0)
    ncomp = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}[a["type"]]
    ctype = {5126: np.float32, 5125: np.uint32, 5123: np.uint16, 5121: np.uint8}[a["componentType"]]
    return np.frombuffer(binchunk, dtype=ctype, count=a["count"] * ncomp, offset=start).reshape(a["count"], ncomp)


def _raster(uv_tris: np.ndarray, w: int, h: int) -> np.ndarray:
    mask = np.zeros((h, w), dtype=bool)
    for tri in uv_tris:
        xs, ys = tri[:, 0] * w, (1.0 - tri[:, 1]) * h
        x0, x1 = max(int(np.floor(xs.min())), 0), min(int(np.ceil(xs.max())), w - 1)
        y0, y1 = max(int(np.floor(ys.min())), 0), min(int(np.ceil(ys.max())), h - 1)
        if x1 < x0 or y1 < y0:
            continue
        px, py = np.meshgrid(np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5)
        ax, ay, bx, by, cx, cy = (*xs, *ys) if False else (xs[0], ys[0], xs[1], ys[1], xs[2], ys[2])
        d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(d) < 1e-12:
            continue
        l1 = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / d
        l2 = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / d
        inside = (l1 >= -1e-9) & (l2 >= -1e-9) & (1.0 - l1 - l2 >= -1e-9)
        mask[y0:y1 + 1, x0:x1 + 1] |= inside
    return mask


def _atlas_metrics(glb: Path) -> dict:
    doc, binchunk = _glb_parts(glb)
    uv_tris, image = [], None
    for mesh in doc.get("meshes", []):
        for prim in mesh.get("primitives", []):
            attrs = prim.get("attributes", {})
            if "TEXCOORD_0" not in attrs:
                continue
            uv = _accessor(doc, binchunk, attrs["TEXCOORD_0"]).astype(np.float64)
            idx = (_accessor(doc, binchunk, prim["indices"]).astype(np.int64).ravel()
                   if "indices" in prim else np.arange(len(uv)))
            idx = idx.reshape(-1, 3)
            uv_tris.append(np.stack([uv[idx[:, 0]], uv[idx[:, 1]], uv[idx[:, 2]]], axis=1))
    for img in doc.get("images", []):
        if "bufferView" in img:
            bv = doc["bufferViews"][img["bufferView"]]
            raw = binchunk[bv.get("byteOffset", 0):bv.get("byteOffset", 0) + bv["byteLength"]]
            try:
                image = np.asarray(Image.open(__import__("io").BytesIO(raw)).convert("RGB")).astype(np.int16)
            except Exception:
                image = None
            break
    if image is None or not uv_tris:
        return {"atlas_px": None, "island_area_fraction": 0.0, "island_black_fraction": 1.0}
    h, w, _ = image.shape
    mask = _raster(np.concatenate(uv_tris, axis=0), w, h)
    black = (image.max(axis=2) == 0)
    return {
        "atlas_px": [w, h],
        "island_area_fraction": round(float(mask.mean()), 4),
        "island_black_fraction": round(float(black[mask].mean()), 4) if mask.any() else 1.0,
    }


def correspondence(out: Path) -> dict:
    """Measure whether the finished views and atlas correspond to the MOSS sheet."""
    out = Path(out)
    moss_path = out / "moss.png"
    if not moss_path.is_file():
        return {"ok": False, "failures": ["no moss.png: there is nothing to compare the bake to"], "views": [], "atlas": {}}
    moss = _rgb(moss_path)
    panels = _panels(moss)
    views = sorted(p for p in out.glob("view_*.png"))
    rows = []
    for path in views:
        arr = _rgb(path)
        border = np.concatenate([arr[0, :, :].reshape(-1, 3), arr[-1, :, :].reshape(-1, 3),
                                 arr[:, 0, :].reshape(-1, 3), arr[:, -1, :].reshape(-1, 3)])
        bg = np.median(border, axis=0)
        mask = _mask_from_bg(arr, bg, 25)
        vmask, pixels = _crop_resize(mask)
        best_iou, best_panel = 0.0, None
        for row, col, pmask in panels:
            union = np.logical_or(vmask, pmask).sum()
            iou = float(np.logical_and(vmask, pmask).sum() / union) if union else 0.0
            if iou > best_iou:
                best_iou, best_panel = iou, (row, col)
        rows.append({
            "view": path.name,
            "bg_fraction": round(float(mask.mean()), 4),
            "best_panel": list(best_panel) if best_panel else None,
            "iou": round(best_iou, 3),
            "mean_rgb": [int(v) for v in (arr[mask].mean(axis=0) if mask.any() else bg)],
        })
    atlas = _atlas_metrics(out / "model_textured.glb") if (out / "model_textured.glb").is_file() else {}
    failures = []
    if len(rows) < FLOORS["views_required"]:
        failures.append("only %d finished view(s); at least %d required" % (len(rows), FLOORS["views_required"]))
    for row in rows:
        if row["bg_fraction"] < FLOORS["view_bg_fraction_min"]:
            failures.append("%s is empty: object covers %.2f%% of the frame (floor %.2f%%)"
                            % (row["view"], row["bg_fraction"] * 100, FLOORS["view_bg_fraction_min"] * 100))
        elif row["iou"] < FLOORS["view_iou_min"]:
            failures.append("%s does not correspond: best-panel IoU %.3f (floor %.2f)"
                            % (row["view"], row["iou"], FLOORS["view_iou_min"]))
    if atlas:
        if atlas.get("island_area_fraction", 0) < FLOORS["island_area_min"]:
            failures.append("atlas carries almost no UV: island area %.2f%% (floor %.0f%%)"
                            % (atlas["island_area_fraction"] * 100, FLOORS["island_area_min"] * 100))
        if atlas.get("island_black_fraction", 1) > FLOORS["island_black_max"]:
            failures.append("atlas is mostly black inside its islands: %.1f%% (max %.0f%%)"
                            % (atlas["island_black_fraction"] * 100, FLOORS["island_black_max"] * 100))
    return {"ok": not failures, "failures": failures, "views": rows, "atlas": atlas}
