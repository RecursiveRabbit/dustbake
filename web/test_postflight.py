"""Tests for the postflight correspondence check (ticket #1160 / #1222).

The bug this pins: MOSS moved its default background from green to flat black
(commit 4b636d4), while postflight kept keying every panel against GREEN. On a
black sheet the mask became the entire panel, best_panel was always [0,0], and
the IoU check silently degenerated (th-zl3 / 2e04197524ba).
"""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import postflight


def sheet(panels, bg):
    """2048x512 four-panel MOSS sheet with each panel's object mask as a white rect."""
    out = np.zeros((512, 2048, 3), dtype=np.uint8)
    out[:, :] = bg
    for col, (x0, y0, x1, y1) in enumerate(panels):
        out[y0:y1, col * 512 + x0:col * 512 + x1] = (120, 120, 120)
        out[8:28, col * 512 + 16:col * 512 + 180] = (255, 255, 255)  # AZ/EL label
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
        img = sheet([(100, 100, 400, 400), (120, 80, 380, 420),
                     (80, 120, 420, 380), (110, 110, 400, 400)], (7, 9, 12))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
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
        for x, y, w, h in rects:
            img[y + 100:y + 400, x + 100:x + 400] = (120, 120, 120)
            img[y + 8:y + 28, x + 16:x + 180] = (255, 255, 255)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            Image.fromarray(img).save(out / "moss.png")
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

if __name__ == "__main__":
    unittest.main()
