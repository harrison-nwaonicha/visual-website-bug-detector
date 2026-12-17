"""Small tests. Run with: python -m unittest -v"""

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from visual_qa_detector import compare_images, save_report


class DetectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def save_picture(self, name, size=(300, 200), rectangle=None):
        image = Image.new("RGB", size, "white")
        if rectangle:
            ImageDraw.Draw(image).rectangle(rectangle, fill="blue")
        path = self.folder / name
        image.save(path)
        return path

    def test_same_picture_has_no_change(self):
        before = self.save_picture("before.png")
        after = self.save_picture("after.png")
        result, *_ = compare_images(before, after)
        self.assertEqual(result.change_percent, 0)
        self.assertEqual(result.boxes, [])

    def test_new_blue_box_is_found(self):
        before = self.save_picture("before.png")
        after = self.save_picture("after.png", rectangle=(60, 40, 159, 119))
        result, *_ = compare_images(before, after)
        self.assertGreater(result.change_percent, 10)
        self.assertEqual(len(result.boxes), 1)
        self.assertLessEqual(result.boxes[0].left, 60)
        self.assertLessEqual(result.boxes[0].top, 40)

    def test_size_change_is_reported(self):
        before = self.save_picture("before.png", size=(300, 200))
        after = self.save_picture("after.png", size=(320, 200))
        result, *_ = compare_images(before, after)
        self.assertTrue(result.size_changed)
        self.assertEqual(result.canvas_size, (320, 200))

    def test_report_files_are_made(self):
        before = self.save_picture("before.png")
        after = self.save_picture("after.png", rectangle=(20, 20, 100, 80))
        _, report = save_report(before, after, self.folder / "out")
        self.assertTrue(report.exists())
        self.assertTrue((self.folder / "out" / "report.txt").exists())
        self.assertTrue((self.folder / "out" / "marked-changes.png").exists())
        self.assertIn("not AI", report.read_text(encoding="utf-8"))
        self.assertTrue((self.folder / "out" / "heatmap.png").exists())
        page = report.read_text(encoding="utf-8")
        self.assertIn("compareSlider", page)
        self.assertIn("scanline", page)
        self.assertIn("Heatmap", page)

    def test_ignore_noise_threshold(self):
        before = self.save_picture("before.png")
        image = Image.new("RGB", (300, 200), "white")
        # Very pale grey: only 10 away from white, so threshold 30 ignores it.
        ImageDraw.Draw(image).rectangle((20, 20, 150, 120), fill=(245, 245, 245))
        after = self.folder / "after.png"
        image.save(after)
        quiet, *_ = compare_images(before, after, threshold=30)
        strict, *_ = compare_images(before, after, threshold=5)
        self.assertEqual(quiet.boxes, [])
        self.assertEqual(len(strict.boxes), 1)
        self.assertIn(strict.boxes[0].severity, {"Low", "Medium", "High"})


if __name__ == "__main__":
    unittest.main()
