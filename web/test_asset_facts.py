"""Tests for asset_facts — the UV island raster's V orientation (th-8b7).

The bug this pins: glTF TEXCOORD_0 v=0 is the TOP row of the atlas, and the
bake/views sample row = v*H. _raster flipped it to (1-v)*H, which was invisible
on full-atlas UV layouts. A part whose UVs pack into the lower half of the atlas
(v 0.47..1.0; job c66c239ba9db, part_a11c91966fce.glb) had its mask land on the
unpainted top half: island_black_fraction 0.980 (max 0.95) on a clean bake.
"""
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import asset_facts


def make_glb(atlas, uv_rect=(0.05, 0.52, 0.95, 0.98)):
    """Minimal GLB: one unit quad whose UVs sit in uv_rect, with `atlas` (HxWx3)."""
    u0, v0, u1, v1 = uv_rect
    pos = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], dtype=np.float32)
    uv = np.array([[u0, v0], [u1, v0], [u1, v1], [u0, v1]], dtype=np.float32)
    idx = np.array([0, 1, 2, 0, 2, 3], dtype=np.uint16)
    buf = io.BytesIO()
    Image.fromarray(atlas).save(buf, format="PNG")
    png = buf.getvalue()

    chunks = [pos.tobytes(), uv.tobytes(), idx.tobytes(), png]
    views, blob, off = [], b"", 0
    for c in chunks:
        views.append({"buffer": 0, "byteOffset": off, "byteLength": len(c)})
        blob += c
        pad = (-len(c)) % 4
        blob += b"\x00" * pad
        off += len(c) + pad
    doc = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1},
                                    "indices": 2, "material": 0}]}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
        "textures": [{"source": 0}],
        "images": [{"bufferView": 3, "mimeType": "image/png"}],
        "buffers": [{"byteLength": len(blob)}],
        "bufferViews": views,
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 4, "type": "VEC3",
             "min": [0, 0, 0], "max": [1, 1, 0]},
            {"bufferView": 1, "componentType": 5126, "count": 4, "type": "VEC2"},
            {"bufferView": 2, "componentType": 5123, "count": 6, "type": "SCALAR"},
        ],
    }
    js = json.dumps(doc, separators=(",", ":")).encode()
    js += b" " * ((-len(js)) % 4)
    total = 12 + 8 + len(js) + 8 + len(blob)
    return (struct.pack("<4sII", b"glTF", 2, total) + struct.pack("<II", len(js), 0x4E4F534A)
            + js + struct.pack("<II", len(blob), 0x004E4942) + blob)


class IslandRasterOrientationTest(unittest.TestCase):
    def test_islands_measure_the_atlas_rows_their_v_names(self):
        # Paint only the rows the UVs name: top-down v in [0.52, 0.98] -> rows 33..62.
        H = W = 64
        atlas = np.zeros((H, W, 3), dtype=np.uint8)
        atlas[int(0.52 * H):int(0.98 * H), :] = (200, 100, 50)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "quad.glb"
            p.write_bytes(make_glb(atlas))
            f = asset_facts.facts(p)
        self.assertGreater(f["island_area_fraction"], 0.30)
        self.assertLess(f["island_area_fraction"], 0.50)
        # With the old (1-v) flip the mask landed on rows 1..30 (all black) -> 1.0.
        self.assertLess(f["island_black_fraction"], 0.05,
                        "island mask must read the painted rows (top-down v*H)")
        self.assertGreater(f["outside_black_fraction"], 0.90)


if __name__ == "__main__":
    unittest.main()
