"""postflight.py — does the bake correspond to the image MOSS handed us?

The service must not report success for a render it has not compared to anything.
This module measures:

  * per MOSS panel, the silhouette IoU against the depth render made from the SAME
    camera (`depth.png` + `cams.json` rects). The sheet MOSS returns is conditioned on
    the depth sheet, so this is the correspondence that actually matters: same camera,
    same panel, no angle search. (th-5eh, 2026-12-22: the finished stills sit at fixed
    az 45/135/225/315 el 18 while the adaptive planner puts the sheet cameras wherever
    texel coverage is best — 36-46° away for the sparse el_helm_1 sheet — and a sparse
    multi-piece silhouette is not angle-invariant. Its finished views scored
    0.190-0.197 against the best unrelated-angle panel and failed the 0.20 floor while
    their own panels matched the depth render at 0.66-0.95. Cross-asset bbox-cropped
    silhouettes score 0.17-0.39 — the same range — so the old best-panel floor could
    not tell that sheet from another asset's sheet.)
  * per finished view, the object's coverage: a broken or out-of-frame finish render
    is empty. The view's silhouette IoU against the best-matching MOSS panel is still
    reported, as a diagnostic only (same angle mismatch as above).
  * the atlas it baked (asset_facts).

The floors below are declared once; a job that misses them fails with the numbers in
its message.

Measured 2026-12-14 on real artifacts, for the record:
  empty render (672 m object, nothing in frame): coverage 0.000, IoU 0.000, island area 0.6 %, island black 0.98
  chair:  coverage 0.20-0.30, IoU 0.41-0.52, island area 61 %, island black 0.30
  ship:   coverage 0.04-0.06, IoU 0.30-0.47, island area 10 %, island black 0.91
  knob:   coverage 0.17-0.18, IoU 0.68-0.73, island area 59 %, island black 0.39
Same-camera panel IoU (depth vs MOSS) measured 2026-12-22 over 119 stored runs with
artifacts: min panel 0.235-0.940, median 0.38-0.97; el_helm_1 (th-5eh) 0.661-0.952.
"""
from __future__ import annotations

import json

from pathlib import Path

import asset_facts
import numpy as np
from PIL import Image

GREEN = np.array([0, 177, 64], dtype=np.int16)
LABEL_BAND = 48
# Our renders and MOSS sheets have flat backgrounds (border noise measured 0-1
# levels); a 25-level key erased a worn grey fabric chair whose lit pixels sit
# within ~20 levels of the grey backdrop, fragmenting its silhouette to IoU
# 0.199/0.192 on views 045/135 while the same views score 0.44/0.62 at 8.
NEUTRAL_TOL = 8
FLOORS = {
    "view_bg_fraction_min": 0.005,   # object pixels / frame pixels
    "panel_iou_min": 0.20,           # same-camera depth-vs-MOSS panel silhouette IoU
    "views_required": 3,             # of the finished views
    "island_area_min": 0.01,         # rasterised UV-island area / atlas area
    "island_black_max": 0.95,        # black share inside the islands
}


def _rgb(path: Path) -> np.ndarray:
    return np.asarray(Image.open(path).convert("RGB")).astype(np.int16)


def _mask_from_bg(arr: np.ndarray, bg: np.ndarray, tol: int) -> np.ndarray:
    return np.abs(arr - bg).max(axis=2) > tol


def _drop_specks(mask: np.ndarray, min_pixels: int = 4) -> np.ndarray:
    """Drop tiny 8-connected noise clusters (measured 1-px MOSS edge noise) before bbox crop.

    th-e5s (el_comms_2): one stray pixel at the panel corner (value (9,3,4) against a
    flat black background, just over the 8-level key) stretched panel 09's bbox from
    the object (43..468 x 170..341) to the whole tile (0..468 x 168..511); the crop
    resize then compared mismatched crops and scored IoU 0.137 where the same-pixel
    masks overlap at 0.854. A bbox that one noise pixel can move is not a measurement.
    """
    if not mask.any():
        return mask
    h, _ = mask.shape
    runs = []  # (row, x0, x1) horizontal True runs; union adjacent rows' overlapping runs
    for y in range(h):
        row = mask[y]
        if not row.any():
            continue
        d = np.diff(np.concatenate(([False], row, [False])).astype(np.int8))
        for x0, x1 in zip(np.where(d == 1)[0].tolist(), np.where(d == -1)[0].tolist()):
            runs.append((y, x0, x1))
    parent = list(range(len(runs)))
    size = [x1 - x0 for _, x0, x1 in runs]

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    byrow = {}
    for i, (y, _, _) in enumerate(runs):
        byrow.setdefault(y, []).append(i)
    for y, idxs in byrow.items():
        prev = byrow.get(y - 1) or []
        for i in idxs:
            _, a0, a1 = runs[i]
            for j in prev:
                _, b0, b1 = runs[j]
                if a0 <= b1 and b0 <= a1:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj
                        size[rj] += size[ri]
    out = np.zeros_like(mask, dtype=bool)
    for i, (y, x0, x1) in enumerate(runs):
        if size[find(i)] >= min_pixels:
            out[y, x0:x1] = True
    return out


def _crop_resize(mask: np.ndarray, size: int = 128) -> tuple[np.ndarray, int]:
    clean = _drop_specks(mask)
    ys, xs = np.where(clean)
    if len(ys) == 0:
        return np.zeros((size, size), dtype=bool), 0
    crop = clean[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    img = Image.fromarray((crop * 255).astype(np.uint8)).resize((size, size), Image.BILINEAR)
    return (np.asarray(img) > 127), int(clean.sum())


def _panel_mask(pan: np.ndarray, band: int = LABEL_BAND) -> np.ndarray:
    """Key one MOSS panel against its OWN flat background.

    MOSS's background follows the prompt: the older green key (#00B140), flat black
    (the current default prefix), or white when the model ignores the prefix. Reading
    the background from the panel's body border keeps the silhouette check honest for
    all of them. The top label band is excluded — generated AZ/EL text is not part of
    the object. A green key keeps the wider 60-level tolerance for key spill; neutral
    backgrounds use NEUTRAL_TOL (flat borders, 0-1 levels of noise).
    """
    body = pan[band:, :, :]
    border = np.concatenate([body[0, :, :], body[-1, :, :],
                             body[:, 0, :], body[:, -1, :]])
    bg = np.median(border, axis=0)
    tol = 60 if np.abs(bg - GREEN).max() < 60 else NEUTRAL_TOL
    mask = _mask_from_bg(pan, bg, tol)
    mask[:band, :] = False
    return mask


def _panels(moss: np.ndarray) -> list[tuple[int, int, np.ndarray]]:
    h, w, _ = moss.shape
    cols = 4
    tile = w // cols
    rows = h // tile
    out = []
    for row in range(rows):
        for col in range(cols):
            pan = moss[row * tile:(row + 1) * tile, col * tile:(col + 1) * tile].copy()
            out.append((row, col, _crop_resize(_panel_mask(pan))[0]))
    return out


def _cams_rects(out: Path) -> list[list[int]] | None:
    """Per-view pixel rects from cams.json when the run used variable tiles
    (manifest entries carry `rect: [x, y, w, h]`); None for the legacy 4-column grid."""
    try:
        doc = json.loads((out / "cams.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, list) or not doc:
        return None
    rects = []
    for entry in doc:
        r = entry.get("rect") if isinstance(entry, dict) else None
        if not (isinstance(r, list) and len(r) == 4 and all(isinstance(v, int) and v >= 0 for v in r)):
            return None
        rects.append(r)
    return rects


def _panels_from_rects(moss: np.ndarray, rects: list[list[int]]) -> list[tuple[int, int, np.ndarray]]:
    h, w, _ = moss.shape
    out = []
    for i, (x, y, rw, rh) in enumerate(rects):
        if rw <= 0 or rh <= 0 or x + rw > w or y + rh > h:
            continue
        pan = moss[y:y + rh, x:x + rw].copy()
        band = max(LABEL_BAND, rh // 12)
        out.append((i, 0, _crop_resize(_panel_mask(pan, band))[0]))
    return out


def _depth_panels(out: Path, moss: np.ndarray, rects: list[list[int]] | None):
    """Same-camera correspondence: depth-sheet silhouette vs MOSS panel silhouette.

    Both come from the same camera (MOSS is conditioned on the depth sheet at these
    rects), so a panel that does not overlap its depth render is a generator/sheet
    mismatch, not an angle artefact. Panels are cropped to their bounding boxes and
    compared at 128x128 like the view metric, with the MOSS label band cleared on
    both sides. Returns (rows, error).
    """
    depth_path = out / "depth.png"
    if not depth_path.is_file():
        return None, "no depth.png: there is nothing to compare the MOSS sheet to"
    dep = np.asarray(Image.open(depth_path))
    if dep.ndim == 3:
        dep = dep[..., 0]
    h, w, _ = moss.shape
    if rects is None:
        cols = 4
        tile = w // cols
        rows = h // tile
        rects = [[c * tile, r * tile, tile, tile] for r in range(rows) for c in range(cols)]
    if dep.shape[0] < h or dep.shape[1] < w:
        return None, "depth.png is %dx%d but the MOSS sheet is %dx%d" % (dep.shape[1], dep.shape[0], w, h)
    out_rows = []
    for i, (x, y, rw, rh) in enumerate(rects):
        if rw <= 0 or rh <= 0 or x + rw > w or y + rh > h:
            continue
        pan = moss[y:y + rh, x:x + rw].copy()
        band = max(LABEL_BAND, rh // 12)
        mmask = _panel_mask(pan, band)
        dmask = dep[y:y + rh, x:x + rw] > 0
        dmask[:band] = False
        d_crop, _ = _crop_resize(dmask)
        m_crop, _ = _crop_resize(mmask)
        union = np.logical_or(d_crop, m_crop).sum()
        iou = float(np.logical_and(d_crop, m_crop).sum() / union) if union else 1.0
        out_rows.append({
            "panel": i,
            "depth_fraction": round(float(dmask.mean()), 4),
            "moss_fraction": round(float(mmask.mean()), 4),
            "iou": round(iou, 3),
        })
    if not out_rows:
        return None, "no panels found in moss.png"
    return out_rows, None


def _atlas_metrics(glb: Path) -> dict:
    """The two atlas numbers this gate floors — measured by asset_facts (one implementation).

    asset_facts.facts() returns None where there is nothing to divide by; this gate keeps
    its sentinel defaults (area 0.0 / black 1.0) so a GLB with no atlas still fails the
    floors, and its returned shape is unchanged.
    """
    f = asset_facts.facts(glb)
    if f.get("atlas_px") is None:
        return {"atlas_px": None, "island_area_fraction": 0.0, "island_black_fraction": 1.0}
    area = f.get("island_area_fraction")
    black = f.get("island_black_fraction")
    return {
        "atlas_px": f["atlas_px"],
        "island_area_fraction": 0.0 if area is None else area,
        "island_black_fraction": 1.0 if black is None else black,
    }


def correspondence(out: Path) -> dict:
    """Measure whether the finished views and atlas correspond to the MOSS sheet."""
    out = Path(out)
    moss_path = out / "moss.png"
    if not moss_path.is_file():
        return {"ok": False, "failures": ["no moss.png: there is nothing to compare the bake to"],
                "views": [], "panels": [], "atlas": {}}
    moss = _rgb(moss_path)
    rects = _cams_rects(out)
    panels = _panels_from_rects(moss, rects) if rects else _panels(moss)
    panel_rows, panel_error = _depth_panels(out, moss, rects)
    views = sorted(p for p in out.glob("view_*.png"))
    rows = []
    for path in views:
        arr = _rgb(path)
        border = np.concatenate([arr[0, :, :].reshape(-1, 3), arr[-1, :, :].reshape(-1, 3),
                                 arr[:, 0, :].reshape(-1, 3), arr[:, -1, :].reshape(-1, 3)])
        bg = np.median(border, axis=0)
        mask = _mask_from_bg(arr, bg, NEUTRAL_TOL)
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
    if panel_error:
        failures.append(panel_error)
    for row in panel_rows or []:
        if row["iou"] < FLOORS["panel_iou_min"]:
            failures.append("panel %02d does not correspond: same-camera IoU %.3f (floor %.2f)"
                            % (row["panel"], row["iou"], FLOORS["panel_iou_min"]))
    if atlas:
        if atlas.get("island_area_fraction", 0) < FLOORS["island_area_min"]:
            failures.append("atlas carries almost no UV: island area %.2f%% (floor %.0f%%)"
                            % (atlas["island_area_fraction"] * 100, FLOORS["island_area_min"] * 100))
        if atlas.get("island_black_fraction", 1) > FLOORS["island_black_max"]:
            failures.append("atlas is mostly black inside its islands: %.1f%% (max %.0f%%)"
                            % (atlas["island_black_fraction"] * 100, FLOORS["island_black_max"] * 100))
    return {"ok": not failures, "failures": failures, "views": rows,
            "panels": panel_rows or [], "atlas": atlas}
