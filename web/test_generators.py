#!/usr/bin/env python3
"""Tests for generators/qwen21.py — graph wiring, latent choice, refs and depth.

No ComfyUI or network access is needed: build_graph is pure and --dry-run only prints
the metadata. These lock the API-graph contract described in generators/README.md.
"""
import contextlib
import io
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "generators"))
import qwen21  # noqa: E402


class BuildGraphTests(unittest.TestCase):
    def graph(self, **kw):
        return qwen21.build_graph("worn red leather", **kw)

    def test_square_uses_text_encoder_latent(self):
        g, meta = self.graph(width=1024, height=1024)
        self.assertEqual(meta["latent"], "text-encoder")
        self.assertNotIn("12", g)
        self.assertEqual(g["9"]["inputs"]["latent_image"], ["7", 2])
        self.assertEqual(g["9"]["inputs"]["positive"], ["7", 0])
        self.assertEqual(g["9"]["inputs"]["negative"], ["7", 1])

    def test_non_square_uses_empty_latent(self):
        g, meta = self.graph(width=1024, height=512)
        self.assertEqual(meta["latent"], "empty")
        self.assertEqual(g["12"]["class_type"], "EmptyLatentImage")
        self.assertEqual(g["12"]["inputs"]["width"], 1024)
        self.assertEqual(g["12"]["inputs"]["height"], 512)
        self.assertEqual(g["9"]["inputs"]["latent_image"], ["12", 0])

    def test_latent_override(self):
        g, meta = self.graph(width=1024, height=1024, latent="empty")
        self.assertEqual(meta["latent"], "empty")
        self.assertEqual(g["9"]["inputs"]["latent_image"], ["12", 0])

        g, meta = self.graph(width=768, height=1024, latent="text")
        self.assertEqual(meta["latent"], "text-encoder")
        self.assertNotIn("12", g)
        self.assertEqual(g["9"]["inputs"]["latent_image"], ["7", 2])

    def test_depth_wires_controlnet(self):
        g, meta = self.graph(depth="depth.png", depth_image_name="uploaded_depth.png",
                             patch="union.safetensors", control_strength=0.8)
        self.assertEqual(g["4"]["class_type"], "ModelPatchLoader")
        self.assertEqual(g["4"]["inputs"]["name"], "union.safetensors")
        self.assertEqual(g["5"]["inputs"]["image"], "uploaded_depth.png")
        ctl = g["6"]["inputs"]
        self.assertEqual(g["6"]["class_type"], "QwenImageDiffsynthControlnet")
        self.assertEqual(ctl["model"], ["1", 0])
        self.assertEqual(ctl["model_patch"], ["4", 0])
        self.assertEqual(ctl["vae"], ["3", 0])
        self.assertEqual(ctl["image"], ["5", 0])
        self.assertEqual(ctl["strength"], 0.8)
        self.assertEqual(g["8"]["inputs"]["model"], ["6", 0])
        self.assertEqual(meta["patch"], "union.safetensors")

    def test_no_depth_has_no_controlnet(self):
        g, meta = self.graph()
        self.assertNotIn("4", g)
        self.assertNotIn("6", g)
        self.assertEqual(g["8"]["inputs"]["model"], ["1", 0])
        self.assertIsNone(meta["patch"])

    def test_zero_refs_sends_empty_images_list(self):
        g, meta = self.graph()
        enc = g["7"]["inputs"]
        self.assertEqual(enc["images"], [])
        self.assertFalse(any(k.startswith("images.") for k in enc))
        self.assertEqual(meta["refs"], [])

    def test_refs_wire_loadimage_nodes_and_dotted_slots(self):
        g, meta = self.graph(refs=["a.png", "b.png"], ref_image_names=["up_a.png", "up_b.png"])
        self.assertEqual(g["20"]["class_type"], "LoadImage")
        self.assertEqual(g["20"]["inputs"]["image"], "up_a.png")
        self.assertEqual(g["21"]["inputs"]["image"], "up_b.png")
        enc = g["7"]["inputs"]
        self.assertNotIn("images", enc)
        self.assertEqual(enc["images.image_1"], ["20", 0])
        self.assertEqual(enc["images.image_2"], ["21", 0])
        self.assertEqual(meta["refs"], ["a.png", "b.png"])

    def test_more_than_16_refs_is_refused(self):
        with self.assertRaises(ValueError):
            self.graph(refs=["x.png"] * 17)

    def test_prompt_is_prefixed_and_negative_is_passed(self):
        g, meta = self.graph(negative="bad things")
        enc = g["7"]["inputs"]
        self.assertEqual(enc["prompt"], qwen21.POS_PREFIX + "worn red leather")
        self.assertEqual(enc["negative_prompt"], "bad things")
        self.assertEqual(meta["prompt"], "worn red leather")
        self.assertEqual(meta["negative"], "bad things")

    def test_cli_dry_run_prints_meta_without_comfy(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = qwen21.main(["--prompt", "a matte ceramic mug", "--width", "512", "--height", "512",
                              "--dry-run"])
        self.assertEqual(rc, 0)
        import json
        meta = json.loads(out.getvalue())
        self.assertEqual(meta["width"], 512)
        self.assertEqual(meta["height"], 512)
        self.assertEqual(meta["prompt"], "a matte ceramic mug")


if __name__ == "__main__":
    unittest.main()
