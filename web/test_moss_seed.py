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
