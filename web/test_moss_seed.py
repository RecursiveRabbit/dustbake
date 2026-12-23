"""Tests for the MOSS seed helpers in blender/moss_one.py (ticket #1233)."""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BLENDER = ROOT / "blender"
if str(BLENDER / "tools") not in sys.path:
    sys.path.insert(0, str(BLENDER / "tools"))
if str(BLENDER) not in sys.path:
    sys.path.insert(0, str(BLENDER))


def load_moss_one():
    spec = importlib.util.spec_from_file_location("moss_one", BLENDER / "moss_one.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MossSeedTest(unittest.TestCase):
    def test_moss_seed_pins_the_seed_and_sets_the_flag(self):
        m = load_moss_one()
        self.assertEqual(m.choose_seed({"MOSS_SEED": "42"}), (42, True))
        self.assertEqual(m.choose_seed({"MOSS_SEED": " 42 "}), (42, True))

    def test_default_seed_is_random_and_not_pinned(self):
        m = load_moss_one()
        seed, pinned = m.choose_seed({})
        self.assertIsInstance(seed, int)
        self.assertGreaterEqual(seed, 0)
        self.assertLess(seed, 2 ** 31)
        self.assertIs(pinned, False)

    def test_moss_prompt_text_uses_settled_template_and_pos_fallback(self):
        m = load_moss_one()
        prompt, source = m.moss_prompt_text("a worn grey fabric office chair", {})
        self.assertEqual(prompt, m.PROMPT_TEMPLATE % "a worn grey fabric office chair")
        self.assertIn("Materials Available:\nWood\nMetal\nCeramic\nTile\nPainted Surfaces\nPolymer\nGlass\nFabric", prompt)
        self.assertIn("Asset Description: a worn grey fabric office chair", prompt)
        self.assertEqual(source, "moss_one.py:template")
        # the settled template is the whole prompt; the legacy MOSS_PREFIX does not wrap it
        prompt2, source2 = m.moss_prompt_text("a chair", {"MOSS_PREFIX": "X "})
        self.assertEqual(prompt2, m.PROMPT_TEMPLATE % "a chair")
        self.assertEqual(source2, "moss_one.py:template")
        self.assertEqual(m.moss_prompt_text("Preview of unlit textured game asset, plain", {})[0],
                         "Preview of unlit textured game asset, plain")
        for empty in (None, "", "-", "   "):
            prompt3, source3 = m.moss_prompt_text(empty, {})
            self.assertEqual(prompt3, m.POS)
            self.assertEqual(source3, "moss_depth.POS")

    def test_camera_projection_prompt_variant_is_opt_in(self):
        m = load_moss_one()
        prompt, source = m.moss_prompt_text("a worn grey fabric office chair", {}, mode="camera")
        self.assertEqual(prompt, m.PROMPT_TEMPLATE_CAMERA % "a worn grey fabric office chair")
        self.assertIn("Orthographic camera projections of one low poly game asset", prompt)
        self.assertIn("low poly", prompt)
        self.assertNotIn("detailed", prompt)
        self.assertIn("Asset Description: a worn grey fabric office chair", prompt)
        self.assertEqual(source, "moss_one.py:camera_template")
        via_env, src_env = m.moss_prompt_text("a chair", {"MOSS_ENRICH": "camera"})
        self.assertEqual((via_env, src_env), (m.PROMPT_TEMPLATE_CAMERA % "a chair", "moss_one.py:camera_template"))
        # default stays the settled template
        default, _ = m.moss_prompt_text("a chair", {})
        self.assertEqual(default, m.PROMPT_TEMPLATE % "a chair")
        self.assertIn("Multiple angles of a detailed textured game asset", default)
        # a full prompt is passed through untouched; empty description still falls back to POS
        full = m.PROMPT_TEMPLATE_CAMERA % "a chair"
        self.assertEqual(m.moss_prompt_text(full, {}, mode="camera"), (full, "moss_one.py"))
        self.assertEqual(m.moss_prompt_text("", {}, mode="camera")[0], m.POS)

    def test_graph_uses_optional_neg_override_and_defaults_unchanged(self):
        m = load_moss_one()
        g_default = m.graph("depth.png")
        self.assertEqual(g_default["7"]["inputs"]["prompt"], m.NEG)
        self.assertEqual(g_default["6"]["inputs"]["prompt"], m.POS)
        g_neg = m.graph("depth.png", neg="photo, purple, colour cast")
        self.assertEqual(g_neg["7"]["inputs"]["prompt"], "photo, purple, colour cast")
        g_prompt = m.graph("depth.png", prompt="PREFIX + a chair")
        self.assertEqual(g_prompt["6"]["inputs"]["prompt"], "PREFIX + a chair")

    def test_camera_label_matches_views_rs_format(self):
        m = load_moss_one()
        self.assertEqual(m.camera_label([-0.790235, -0.612804, 0.0]), "AZ 0 EL +38")
        self.assertEqual(m.camera_label([-0.085717, 0.195266, 0.976997]), "AZ 275 EL -11")
        self.assertEqual(m.camera_label([0.0, -0.996195, 0.0]), "TOP-DOWN")

    def test_build_camera_boxes_from_cams_manifest(self):
        m = load_moss_one()
        cams = [
            {"rect": [0, 0, 512, 512], "fwd": [-0.790235, -0.612804, 0.0]},
            {"rect": [512, 0, 512, 512], "fwd": [-0.085717, 0.195266, 0.976997]},
        ]
        boxes = m.build_camera_boxes(cams, 1024, 512)
        self.assertEqual(len(boxes), 2)
        self.assertEqual(boxes[0]["x"], 0); self.assertEqual(boxes[1]["x"], 512)
        import json as _json
        d0 = _json.loads(boxes[0]["metadata"]["desc"])
        self.assertEqual(d0["type"], "camera_view")
        self.assertEqual(d0["projection"], "orthographic")
        self.assertAlmostEqual(d0["azimuth_deg"], 0.0, places=1)
        self.assertAlmostEqual(d0["elevation_deg"], 38.0, places=0)
        d1 = _json.loads(boxes[1]["metadata"]["desc"])
        self.assertAlmostEqual(d1["azimuth_deg"], 275.0, places=0)
        self.assertAlmostEqual(d1["elevation_deg"], -11.0, places=0)
        self.assertEqual(boxes[0]["metadata"]["type"], "obj")
        self.assertIsNone(m.build_camera_boxes([{"rect": [0, 0, 512, 512]}], 1024, 512))
        self.assertIsNone(m.build_camera_boxes(cams, 512, 512))

    def test_load_extra_boxes_validates_and_builds_metadata(self):
        m = load_moss_one()
        import tempfile, os
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "boxes.json")
            open(p, "w").write('[{"x":150,"y":180,"width":215,"height":193,"desc":"engine"}, {"x":0,"y":0,"width":9000,"height":10,"desc":"bad"}]')
            boxes = m.load_extra_boxes(p, 512, 512)
        self.assertEqual(len(boxes), 1)
        self.assertEqual(boxes[0]["metadata"]["desc"], "engine")
        self.assertEqual(boxes[0]["metadata"]["type"], "obj")

    def test_graph_bbox_wires_layout_prompt_and_depth_image(self):
        m = load_moss_one()
        from moss_depth import graph_bbox
        boxes = [{"x": 0, "y": 0, "width": 512, "height": 512,
                  "metadata": {"type": "obj", "text": "", "desc": "AZ 0 EL +38", "palette": []}}]
        g = graph_bbox("depth.png", boxes, 512, 512, "Materials Available:\n...Asset Description: chair", seed=7)
        self.assertEqual(g["16"]["class_type"], "SaveImage")
        self.assertEqual(g["36"]["class_type"], "MOSSImageLayoutPrompt")
        self.assertEqual(g["8"]["inputs"]["prompt"], ["36", 0])
        self.assertEqual(g["8"]["inputs"]["images.image_0"], ["1", 0])
        self.assertEqual(g["34"]["inputs"]["editor_state"], "[]")
        self.assertIn("AZ 0 EL +38", g["34"]["inputs"]["bboxes"])
        self.assertEqual(g["17"]["inputs"]["sampler_name"], "er_sde")
        self.assertEqual(g["17"]["inputs"]["cfg"], 5.1)

    def test_bare_object_description_gets_concrete_material_defaults(self):
        m = load_moss_one()
        chair, added = m.expand_object_description("a worn office chair")
        self.assertEqual(chair, "a worn office chair, worn wood frame, padded fabric upholstery, scuffed metal base")
        self.assertEqual(added, "worn wood frame, padded fabric upholstery, scuffed metal base")
        chairs, src = m.moss_prompt_text("a worn office chair", {})
        self.assertEqual(chairs, m.PROMPT_TEMPLATE % "a worn office chair")
        self.assertEqual(src, "moss_one.py:template")
        scissors, added2 = m.expand_object_description("a pair of scissors")
        self.assertEqual(scissors, "a pair of scissors, brushed steel blades, worn painted or rubber handles")
        self.assertIsNotNone(added2)
        self.assertIn("steel", added2)
        # a bare object with no known noun still gets a concrete fallback, not grey air
        mystery, mystery_added = m.expand_object_description("a strange artifact")
        self.assertEqual(mystery, "a strange artifact, " + m.FALLBACK_MATERIAL_DEFAULT)
        self.assertIn("wood", mystery_added)

    def test_named_materials_and_full_prompts_are_untouched(self):
        m = load_moss_one()
        for text in ("a worn grey fabric office chair",
                     "a red leather armchair with brass studs, dark oak legs",
                     "a worn stone office chair",
                     "a machined brass control knob",
                     "a white ceramic cube with a black QR code"):
            self.assertEqual(m.expand_object_description(text), (text, None), text)
        full = "Preview of unlit textured game asset, a chair"
        self.assertEqual(m.expand_object_description(full), (full, None))
        self.assertEqual(m.moss_prompt_text(full, {}), (full, "moss_one.py"))

    def test_material_defaults_can_be_disabled_for_ab(self):
        m = load_moss_one()
        self.assertEqual(m.expand_object_description("a worn office chair", {"MOSS_MATERIAL_DEFAULTS": "0"}),
                         ("a worn office chair", None))
        prompt, source = m.moss_prompt_text("a worn office chair", {"MOSS_MATERIAL_DEFAULTS": "0"})
        self.assertEqual(prompt, m.PROMPT_TEMPLATE % "a worn office chair")
        self.assertEqual(source, "moss_one.py:template")

    def test_enrich_clause_appends_to_named_material_and_records_source(self):
        m = load_moss_one()
        text, source = m.moss_prompt_text("a worn grey fabric office chair", {}, mode="clause")
        self.assertTrue(text.startswith(m.DEFAULT_PREFIX + "a worn grey fabric office chair"))
        self.assertIn(m.ENRICH_CLAUSE, text)
        self.assertEqual(source, "moss_one.py:enrich")
        # idempotent: the marker is not appended twice
        again, _ = m.moss_prompt_text(text.split(m.DEFAULT_PREFIX, 1)[1], {}, mode="clause")
        self.assertEqual(again.count(m.ENRICH_MARKER), 1)

    def test_enrich_parts_adds_missing_frame_base_but_not_duplicate_fabric(self):
        m = load_moss_one()
        text, source = m.moss_prompt_text("a worn grey fabric office chair", {}, mode="parts")
        self.assertIn("worn wood frame", text)
        self.assertIn("scuffed metal base", text)
        self.assertNotIn("padded fabric upholstery", text)  # fabric already named
        self.assertIn(m.ENRICH_CLAUSE, text)
        self.assertIn("parts", source); self.assertIn("enrich", source)
        # a bare chair still gets the full object material clause plus the clause
        bare, source2 = m.moss_prompt_text("a chair", {}, mode="parts")
        self.assertIn("worn wood frame, padded fabric upholstery, scuffed metal base", bare)
        self.assertIn("materials", source2)
        # user colour/material words stay leading and are not contradicted by a colour
        cube, _ = m.moss_prompt_text("a white ceramic cube", {}, mode="parts")
        self.assertTrue(cube.startswith(m.DEFAULT_PREFIX + "a white ceramic cube"))
        self.assertNotIn("white", m.ENRICH_CLAUSE.lower())
        # default mode (off) is the settled template, not the legacy prefix
        off, src_off = m.moss_prompt_text("a worn grey fabric office chair", {})
        self.assertEqual(off, m.PROMPT_TEMPLATE % "a worn grey fabric office chair")
        self.assertEqual(src_off, "moss_one.py:template")

    def test_parts_never_contradict_named_material_or_colour(self):
        m = load_moss_one()
        # fabric chair keeps wood+metal defaults and never duplicates fabric
        self.assertEqual(m.missing_material_parts("a worn grey fabric office chair"),
                         "worn wood frame, scuffed metal base")
        # a stone chair gets NO wood/fabric/metal parts
        self.assertIsNone(m.missing_material_parts("a worn stone office chair"))
        stone, _ = m.moss_prompt_text("a worn stone office chair", {}, mode="parts")
        for frag in ("worn wood frame", "padded fabric upholstery", "scuffed metal base"):
            self.assertNotIn(frag, stone)
        self.assertIn(m.ENRICH_CLAUSE, stone)
        # leather armchair with brass studs + oak legs: all categories already named
        self.assertIsNone(m.missing_material_parts("a red leather armchair with brass studs, dark oak legs"))
        arm, _ = m.moss_prompt_text("a red leather armchair with brass studs, dark oak legs", {}, mode="parts")
        for frag in ("worn wood frame", "padded fabric upholstery", "scuffed metal base"):
            self.assertNotIn(frag, arm)
        # brass knob does not gain a duplicate generic metal/plastic housing clause
        self.assertIsNone(m.missing_material_parts("a machined brass control knob"))
        # bare chair keeps the full default
        self.assertEqual(m.missing_material_parts("a chair"),
                         "worn wood frame, padded fabric upholstery, scuffed metal base")

    def test_settled_template_brass_knob_and_legacy_modes_opt_in(self):
        m = load_moss_one()
        prompt, source = m.moss_prompt_text("A machined brass control knob", {})
        self.assertEqual(prompt, m.PROMPT_TEMPLATE % "A machined brass control knob")
        self.assertTrue(prompt.endswith("Asset Description: A machined brass control knob"))
        self.assertEqual(source, "moss_one.py:template")
        # old material-menu enrichment is only applied when a legacy mode is named
        legacy, src_legacy = m.moss_prompt_text("a machined brass control knob", {}, mode="parts")
        self.assertIn(m.ENRICH_CLAUSE, legacy)
        self.assertEqual(src_legacy, "moss_one.py:enrich")

    def test_neutral_pos_mode_for_no_description(self):
        m = load_moss_one()
        old, src_old = m.moss_prompt_text("-", {})
        self.assertEqual(old, m.POS); self.assertEqual(src_old, "moss_depth.POS")
        new, src_new = m.moss_prompt_text("-", {}, mode="neutral_pos")
        self.assertEqual(new, m.NEUTRAL_POS); self.assertEqual(src_new, "moss_one.py:neutral_pos")
        # neutral base is not hull/grey/flat-specific
        for bad in ("hull", "hull plating", "no colour cast", "low contrast"):
            self.assertNotIn(bad, m.NEUTRAL_POS.lower())

    def test_prompt_record_carries_verbatim_prompt_neg_seed_and_pointers(self):
        m = load_moss_one()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "moss.png"
            path = m.write_prompt_record(str(out), "PREFIX + a chair", "moss_one.py", "photo, text", 42, True)
            self.assertEqual(Path(path), Path(tmp) / "moss.prompt.json")
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(doc["prompt"], "PREFIX + a chair")
            self.assertEqual(doc["neg"], "photo, text")
            self.assertEqual(doc["seed"], 42)
            self.assertIs(doc["seed_pinned"], True)
            self.assertEqual(doc["source"], "moss_one.py")
            for key in ("unet", "lora", "clip", "vae"):
                self.assertTrue(doc["generator"].get(key), key)

    def test_seed_record_is_written_beside_the_sheet(self):
        m = load_moss_one()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "moss.png"
            path = m.write_seed_record(str(out), 987654321, True)
            self.assertEqual(Path(path), Path(tmp) / "moss.seed.json")
            self.assertEqual(json.loads(Path(path).read_text(encoding="utf-8")),
                             {"seed": 987654321, "seed_pinned": True})
            self.assertFalse((Path(tmp) / "moss.seed.json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
