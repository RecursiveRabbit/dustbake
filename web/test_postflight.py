"""Tests for the postflight correspondence check (ticket #1160 / #1222).

The bug this pins: MOSS moved its default background from green to flat black
(commit 4b636d4), while postflight kept keying every panel against GREEN. On a
black sheet the mask became the entire panel, best_panel was always [0,0], and
the IoU check silently degenerated (th-zl3 / 2e04197524ba).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import postflight


def sheet(panels, bg, tile=512, cols=4):
    """MOSS sheet with each panel's object mask as a white rect (labels in the top band)."""
    rows = (len(panels) + cols - 1) // cols
    out = np.zeros((rows * tile, cols * tile, 3), dtype=np.uint8)
    out[:, :] = bg
    for i, (x0, y0, x1, y1) in enumerate(panels):
        row, col = divmod(i, cols)
        out[row * tile + y0:row * tile + y1, col * tile + x0:col * tile + x1] = (120, 120, 120)
        out[row * tile + 8:row * tile + 28, col * tile + 16:col * tile + 180] = (255, 255, 255)
    return out


def depth_for(panels, tile=512, cols=4):
    """Same-camera depth sheet: bright (depth > 0) on each panel's object rect."""
    rows = (len(panels) + cols - 1) // cols
    out = np.zeros((rows * tile, cols * tile), dtype=np.uint8)
    for i, (x0, y0, x1, y1) in enumerate(panels):
        row, col = divmod(i, cols)
        out[row * tile + y0:row * tile + y1, col * tile + x0:col * tile + x1] = 200
    return out


class PostflightPanelsTest(unittest.TestCase):
    def test_black_background_mask_keeps_only_the_object(self):
        panel = np.zeros((512, 512, 3), dtype=np.uint8)
        panel[:, :] = (7, 9, 12)
        panel[100:400, 100:400] = (120, 120, 120)
        panel[8:28, 16:180] = (255, 255, 255)  # label is not object
        mask = postflight._panel_mask(panel.astype(np.int16))
        frac = float(mask.mean())
        self.assertGreater(frac, 0.30)
        self.assertLess(frac, 0.38, "background leaked into the panel mask")
        self.assertFalse(mask[:postflight.LABEL_BAND].any())

    def test_green_key_still_works(self):
        panel = np.zeros((512, 512, 3), dtype=np.uint8)
        panel[:, :] = (0, 177, 64)
        panel[100:400, 100:400] = (120, 120, 120)
        panel[8:28, 16:180] = (255, 255, 255)
        mask = postflight._panel_mask(panel.astype(np.int16))
        frac = float(mask.mean())
        self.assertGreater(frac, 0.30)
        self.assertLess(frac, 0.38, "green background leaked into the panel mask")
        self.assertFalse(mask[:postflight.LABEL_BAND].any())

    def test_label_band_is_excluded(self):
        img = np.full((512, 2048, 3), (7, 9, 12), dtype=np.uint8)
        img[8:28, 16:180] = (255, 255, 255)  # label only; no object in panel 0
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "moss.png"
            Image.fromarray(img).save(p)
            panels = postflight._panels(postflight._rgb(p))
        self.assertEqual(int(panels[0][2].sum()), 0)

    def test_correspondence_passes_a_matching_black_sheet(self):
        panels = [(100, 100, 400, 400), (120, 80, 380, 420),
                  (80, 120, 420, 380), (110, 110, 400, 400)]
        img = sheet(panels, (7, 9, 12))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
            Image.fromarray(depth_for(panels)).save(out / "depth.png")
            view = np.full((300, 400, 3), (69, 69, 75), dtype=np.uint8)
            view[50:250, 100:300] = (120, 120, 120)
            for name in ("view_045.png", "view_135.png", "view_225.png"):
                Image.fromarray(view).save(out / name)
            metrics = postflight.correspondence(out)
        self.assertTrue(metrics["ok"], metrics["failures"])
        self.assertEqual(len(metrics["views"]), 3)

    def test_low_contrast_view_is_keyed_against_the_flat_background(self):
        """th-2j7: a worn grey chair lit within 25 levels of the grey backdrop.

        The 25-level key erased the object and scored IoU 0.199/0.192 on views
        045/135 (floor 0.20); the flat border has 0-1 levels of noise, so the
        key must separate a diff-20 object and pass.
        """
        img = sheet([(100, 100, 400, 400)] * 4, (7, 9, 12))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
            Image.fromarray(depth_for([(100, 100, 400, 400)] * 4)).save(out / "depth.png")
            view = np.full((300, 400, 3), (69, 69, 75), dtype=np.uint8)
            view[50:250, 100:300] = (50, 50, 55)   # diff 20 from bg: inside the old 25 key
            for name in ("view_045.png", "view_135.png", "view_225.png"):
                Image.fromarray(view).save(out / name)
            metrics = postflight.correspondence(out)
        self.assertTrue(metrics["ok"], metrics["failures"])
        for row in metrics["views"]:
            self.assertGreater(row["iou"], 0.9)
            self.assertGreater(row["bg_fraction"], 0.05)


    def test_correspondence_reads_rect_manifests_for_variable_tiles(self):
        """3-column 1536x1024 sheet (six.json shape): postflight must read rects from
        cams.json instead of assuming a 4-column grid over the 2048x512 budget."""
        import json as _json
        img = np.zeros((1024, 1536, 3), dtype=np.uint8)
        img[:, :] = (7, 9, 12)
        rects = [[col * 512, row * 512, 512, 512] for row in range(2) for col in range(3)]
        dep = np.zeros((1024, 1536), dtype=np.uint8)
        for x, y, w, h in rects:
            img[y + 100:y + 400, x + 100:x + 400] = (120, 120, 120)
            img[y + 8:y + 28, x + 16:x + 180] = (255, 255, 255)
            dep[y + 100:y + 400, x + 100:x + 400] = 200
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
            Image.fromarray(dep).save(out / "depth.png")
            (out / "cams.json").write_text(_json.dumps([{"rect": r} for r in rects]), encoding="utf-8")
            view = np.full((300, 400, 3), (69, 69, 75), dtype=np.uint8)
            view[50:250, 100:300] = (120, 120, 120)
            for name in ("view_045.png", "view_135.png", "view_225.png"):
                Image.fromarray(view).save(out / name)
            metrics = postflight.correspondence(out)
        self.assertTrue(metrics["ok"], metrics["failures"])
        self.assertEqual(len(metrics["views"]), 3)
        for row in metrics["views"]:
            self.assertGreater(row["iou"], 0.9)


    def test_sparse_multi_piece_sheet_passes_on_same_camera_panels_not_still_angle(self):
        """th-5eh (el_helm_1): the finished stills are fixed az 45/135/225/315 el 18 while
        the adaptive planner can place every MOSS panel 36-46° away; a sparse kit of small
        pieces is not angle-invariant, so the best unrelated-angle panel scores 0.19
        (< floor 0.20) while each panel matches its own depth render. The gate keys on
        the same-camera depth panels, and the still IoU stays a diagnostic."""
        squares = [(20, 20, 60, 60), (130, 170, 170, 210), (240, 80, 280, 120)]
        img = np.zeros((512, 3 * 512, 3), dtype=np.uint8)
        img[:, :] = (7, 9, 12)
        dep = np.zeros((512, 3 * 512), dtype=np.uint8)
        for col in range(3):
            for (x0, y0, x1, y1) in squares:
                img[y0:y1, col * 512 + x0:col * 512 + x1] = (120, 120, 120)
                dep[y0:y1, col * 512 + x0:col * 512 + x1] = 200
            img[8:28, col * 512 + 16:col * 512 + 180] = (255, 255, 255)
        # A still from another angle: same kind of scatter, mirrored in the bbox.
        view = np.full((400, 400, 3), (69, 69, 75), dtype=np.uint8)
        for (x0, y0, x1, y1) in [(150, 40, 190, 80), (40, 200, 80, 240), (170, 280, 210, 320)]:
            view[y0:y1, x0:x1] = (120, 120, 120)
        rects = [[col * 512, 0, 512, 512] for col in range(3)]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
            Image.fromarray(dep).save(out / "depth.png")
            (out / "cams.json").write_text(json.dumps([{"rect": r} for r in rects]), encoding="utf-8")
            for name in ("view_045.png", "view_135.png", "view_225.png"):
                Image.fromarray(view).save(out / name)
            metrics = postflight.correspondence(out)
        self.assertTrue(metrics["ok"], metrics["failures"])
        self.assertLess(metrics["views"][0]["iou"], postflight.FLOORS["panel_iou_min"],
                        "fixture must keep the unrelated-angle still IoU under the floor")
        self.assertEqual(len(metrics["panels"]), 3)
        for row in metrics["panels"]:
            self.assertGreater(row["iou"], 0.9)

    def test_panel_that_does_not_correspond_fails_with_its_number(self):
        panels = [(100, 100, 400, 400)] * 4
        img = sheet(panels, (7, 9, 12))
        dep = depth_for(panels)
        # panel 1's depth render is a diagonal scatter (sparse) where MOSS drew a
        # solid square: bbox-cropped silhouettes differ in shape, not framing
        dep[100:400, 512:1024] = 0
        for (x0, y0, x1, y1) in [(100, 100, 140, 140), (200, 200, 240, 240),
                                 (300, 300, 340, 340), (360, 360, 400, 400)]:
            dep[y0:y1, 512 + x0:512 + x1] = 200
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
            Image.fromarray(dep).save(out / "depth.png")
            view = np.full((300, 400, 3), (69, 69, 75), dtype=np.uint8)
            view[50:250, 100:300] = (120, 120, 120)
            for name in ("view_045.png", "view_135.png", "view_225.png"):
                Image.fromarray(view).save(out / name)
            metrics = postflight.correspondence(out)
        self.assertFalse(metrics["ok"])
        self.assertTrue(any(f.startswith("panel 01 does not correspond: same-camera IoU")
                            for f in metrics["failures"]), metrics["failures"])
        self.assertEqual(len(metrics["failures"]), 1, metrics["failures"])

    def test_stray_edge_pixel_does_not_stretch_the_panel_bbox(self):
        """th-e5s (el_comms_2 panel 09): a 1-px MOSS edge noise pixel (9,3,4) on a flat
        black background stretched the bbox to the whole tile while the object masks
        overlapped at 0.85; the crop-resize scored 0.137 and failed a good sheet."""
        panels = [(100, 100, 400, 400)] * 4
        img = sheet(panels, (0, 0, 0))
        row, col = divmod(3, 4)
        img[row * 512 + 511, col * 512 + 0] = (9, 3, 4)  # just over the 8-level key
        img[row * 512 + 511, col * 512 + 1] = (0, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
            Image.fromarray(depth_for(panels)).save(out / "depth.png")
            view = np.full((300, 400, 3), (69, 69, 75), dtype=np.uint8)
            view[50:250, 100:300] = (120, 120, 120)
            for name in ("view_045.png", "view_135.png", "view_225.png"):
                Image.fromarray(view).save(out / name)
            raw_panel = postflight._panel_mask(img[0:512, 1536:2048].astype(np.int16), 48)
            metrics = postflight.correspondence(out)
        self.assertGreater(raw_panel.sum(), 0)
        self.assertTrue(raw_panel[511, 0], "fixture must make the stray pixel part of the raw mask")
        self.assertTrue(metrics["ok"], metrics["failures"])
        p3 = [r for r in metrics["panels"] if r["panel"] == 3][0]
        self.assertGreater(p3["iou"], 0.9)

    def test_missing_depth_sheet_fails_the_correspondence_check(self):
        panels = [(100, 100, 400, 400)] * 4
        img = sheet(panels, (7, 9, 12))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
            view = np.full((300, 400, 3), (69, 69, 75), dtype=np.uint8)
            view[50:250, 100:300] = (120, 120, 120)
            for name in ("view_045.png", "view_135.png", "view_225.png"):
                Image.fromarray(view).save(out / name)
            metrics = postflight.correspondence(out)
        self.assertFalse(metrics["ok"])
        self.assertTrue(any("no depth.png" in f for f in metrics["failures"]), metrics["failures"])

if __name__ == "__main__":
    unittest.main()
