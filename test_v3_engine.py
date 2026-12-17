"""Tests for the v3 engine: alignment, SSIM, pHash, anti-alias cleanup,
per-area evidence, JUnit XML, config files, exit codes and the size cap.

Run with: python -m unittest test_v3_engine -v
Everything is drawn locally with Pillow. No internet, no huge pictures.
"""

import contextlib
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

import visual_qa_detector
from visual_qa_detector import compare_images, load_config, main, save_report

ROOT = Path(__file__).parent


def page(size=(400, 300)):
    """A simple page with real structure: header, lines of 'text', a button."""
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 30, 360, 70), fill=(20, 30, 90))
    for i in range(6):
        draw.rectangle((50, 100 + i * 24, 230 + i * 15, 112 + i * 24), fill=(40, 40, 40))
    draw.rectangle((280, 200, 360, 260), fill=(200, 40, 40))
    return image


class V3Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def save(self, name, image):
        path = self.folder / name
        image.save(path)
        return path

    def blank(self, name="before.png", size=(300, 200)):
        return self.save(name, Image.new("RGB", size, "white"))

    # ------------------------------------------------------------ alignment
    def test_alignment_finds_exact_shift_and_removes_the_false_diff(self):
        before = self.save("before.png", page())
        for shift_x, shift_y in ((6, 4), (-9, -7), (16, 0)):
            with self.subTest(shift=(shift_x, shift_y)):
                moved = Image.new("RGB", (400, 300), "white")
                moved.paste(page(), (shift_x, shift_y))
                after = self.save("after.png", moved)
                raw, *_ = compare_images(before, after)
                aligned, *_ = compare_images(before, after, align=True)
                self.assertFalse(raw.alignment_used)
                self.assertEqual((raw.shift_x, raw.shift_y), (0, 0))
                self.assertGreater(raw.change_percent, 3)
                self.assertTrue(aligned.alignment_used)
                self.assertEqual((aligned.shift_x, aligned.shift_y), (shift_x, shift_y))
                # Materially reduced: the same page, so nothing is left, and
                # the uncovered edge strip is skipped rather than counted.
                self.assertEqual(aligned.changed_pixels, 0)
                self.assertEqual(aligned.boxes, [])
                self.assertGreater(aligned.alignment_border_pixels, 0)
                self.assertEqual(aligned.checked_pixels,
                                 aligned.total_pixels - aligned.alignment_border_pixels)

    def test_alignment_of_unchanged_page_is_zero(self):
        before = self.save("before.png", page())
        result, *_ = compare_images(before, before, align=True)
        self.assertEqual((result.shift_x, result.shift_y), (0, 0))
        self.assertEqual(result.alignment_border_pixels, 0)

    def test_alignment_still_finds_a_real_change(self):
        before = self.save("before.png", page())
        moved = Image.new("RGB", (400, 300), "white")
        moved.paste(page(), (5, 5))
        ImageDraw.Draw(moved).rectangle((100, 240, 180, 280), fill="blue")
        result, *_ = compare_images(before, self.save("after.png", moved), align=True)
        self.assertEqual((result.shift_x, result.shift_y), (5, 5))
        self.assertEqual(len(result.boxes), 1)

    # ---------------------------------------------------------- SSIM / pHash
    def test_ssim_and_phash_same_vs_different(self):
        before = self.save("before.png", page())
        same, *_ = compare_images(before, before)
        self.assertAlmostEqual(same.ssim, 1.0, places=6)
        self.assertEqual(same.phash_distance, 0)
        self.assertEqual(same.phash_before, same.phash_after)
        self.assertEqual(len(same.phash_before), 16)
        int(same.phash_before, 16)  # real hex

        other = Image.new("RGB", (400, 300), "white")
        draw = ImageDraw.Draw(other)
        draw.rectangle((0, 180, 400, 300), fill="black")
        draw.ellipse((40, 20, 180, 160), fill=(10, 10, 10))
        different, *_ = compare_images(before, self.save("other.png", other))
        self.assertLess(different.ssim, 0.8)
        self.assertGreaterEqual(different.phash_distance, 8)
        self.assertLessEqual(different.phash_distance, 64)

    def test_ssim_drops_a_little_for_a_small_change(self):
        before = self.save("before.png", page())
        changed = page()
        ImageDraw.Draw(changed).rectangle((280, 200, 360, 260), fill="white")
        result, *_ = compare_images(before, self.save("after.png", changed))
        self.assertLess(result.ssim, 1.0)
        self.assertGreater(result.ssim, 0.8)

    # ------------------------------------------------------------ anti-alias
    def test_isolated_moderate_pixels_skipped_strong_pixel_kept(self):
        before = self.blank()
        after = Image.new("RGB", (300, 200), "white")
        pixels = after.load()
        spots = [(30 + 30 * i, 40) for i in range(8)] + [(30 + 30 * i, 120) for i in range(8)]
        for x, y in spots:
            pixels[x, y] = (200, 200, 200)   # moderate: 55 away from white
        pixels[150, 180] = (0, 0, 0)         # strong, so it must stay
        path = self.save("after.png", after)

        cleaned, *_ = compare_images(before, path)
        self.assertEqual(cleaned.anti_alias_pixels, len(spots))
        self.assertEqual(cleaned.changed_pixels, 1)
        raw, *_ = compare_images(before, path, anti_alias=False)
        self.assertEqual(raw.anti_alias_pixels, 0)
        self.assertEqual(raw.changed_pixels, len(spots) + 1)

    def test_anti_alias_never_eats_a_solid_moderate_area(self):
        before = self.blank()
        after = Image.new("RGB", (300, 200), "white")
        ImageDraw.Draw(after).rectangle((60, 40, 159, 119), fill=(200, 200, 200))
        result, *_ = compare_images(before, self.save("after.png", after))
        self.assertEqual(result.anti_alias_pixels, 0)
        self.assertEqual(result.changed_pixels, 100 * 80)
        self.assertEqual(len(result.boxes), 1)

    # ------------------------------------------------------- region evidence
    def test_exact_bounds_count_density_and_colour_delta(self):
        before = self.blank()
        after = Image.new("RGB", (300, 200), "white")
        ImageDraw.Draw(after).rectangle((60, 40, 159, 119), fill="blue")
        result, *_ = compare_images(before, self.save("after.png", after))
        box = result.boxes[0]
        # Tightened to the real changed pixels, not the 12px grouping cells.
        self.assertEqual((box.left, box.top, box.right, box.bottom), (60, 40, 160, 120))
        self.assertEqual(box.changed_pixels, 8000)
        self.assertEqual(box.density, 1.0)
        self.assertEqual(box.colour_delta, 255)
        self.assertEqual(box.likely_type, "likely solid area/colour change")
        self.assertIn("100% of the 100 x 80px box changed", box.evidence)
        self.assertIn("255/255", box.evidence)

    def test_likely_banner_and_likely_fine_detail(self):
        before = self.blank(size=(400, 300))
        after = Image.new("RGB", (400, 300), "white")
        draw = ImageDraw.Draw(after)
        draw.rectangle((0, 0, 399, 39), fill="red")            # full-width bar
        for y in (150, 162, 174):                               # thin sparse lines
            draw.rectangle((50, y, 150, y + 1), fill="black")
        result, *_ = compare_images(before, self.save("after.png", after))
        self.assertEqual([box.likely_type for box in result.boxes],
                         ["likely bar/banner area", "likely text/fine detail"])
        self.assertLessEqual(result.boxes[1].density, 0.35)
        for box in result.boxes:  # a guess is never worded as proof
            self.assertNotIn("bug", (box.likely_type + box.evidence).lower())

    def test_demo_still_finds_three_boxes(self):
        result, *_ = compare_images(ROOT / "demo/before.png", ROOT / "demo/after.png")
        self.assertEqual(len(result.boxes), 3)
        self.assertGreater(result.ssim, 0.5)
        self.assertLess(result.ssim, 1.0)
        self.assertTrue(all(box.evidence for box in result.boxes))

    # ------------------------------------------------------------- reports
    def test_reports_and_junit_pass_fail_and_no_limit(self):
        before = self.blank()
        after = Image.new("RGB", (300, 200), "white")
        ImageDraw.Draw(after).rectangle((60, 40, 159, 119), fill="blue")
        path = self.save("after.png", after)

        for name, limit, failures in (("fail", 1, "1"), ("pass", 90, "0"),
                                      ("nolimit", None, "0")):
            with self.subTest(name=name):
                out = self.folder / name
                _, report = save_report(before, path, out, max_change_percent=limit)
                suite = ET.parse(out / "junit.xml").getroot()
                self.assertEqual(suite.tag, "testsuite")
                self.assertEqual((suite.get("tests"), suite.get("failures")), ("1", failures))
                case = suite.find("testcase")
                self.assertEqual(case.find("failure") is not None, failures == "1")
                if failures == "1":
                    self.assertIn("over the 1% limit", case.find("failure").get("message"))

        page_html = (self.folder / "fail/report.html").read_text(encoding="utf-8")
        for words in ("scanline", "compareSlider", "Heatmap", "not AI", "SSIM",
                      "pHash", "likely solid area/colour change", "Density"):
            self.assertIn(words, page_html)
        text = (self.folder / "fail/report.txt").read_text(encoding="utf-8")
        for words in ("SSIM:", "pHash before:", "pHash distance:", "Alignment:",
                      "Anti-alias cleanup:", "does not prove there is a bug"):
            self.assertIn(words, text)
        data = json.loads((self.folder / "fail/result.json").read_text(encoding="utf-8"))
        for key in ("ssim", "phash_before", "phash_after", "phash_distance", "shift_x",
                    "shift_y", "alignment_used", "anti_alias_pixels"):
            self.assertIn(key, data)
        for key in ("density", "colour_delta", "likely_type", "evidence"):
            self.assertIn(key, data["boxes"][0])

    # ------------------------------------------------------------------ CLI
    def run_cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            return main([str(arg) for arg in args])

    def test_cli_exit_codes(self):
        before = self.blank()
        after = Image.new("RGB", (300, 200), "white")
        ImageDraw.Draw(after).rectangle((60, 40, 159, 119), fill="blue")
        path = self.save("after.png", after)
        out = self.folder / "out"
        self.assertEqual(self.run_cli(before, path, "--out", out), 0)          # no limit
        self.assertEqual(self.run_cli(before, path, "--out", out,
                                      "--max-change", 90), 0)                   # pass
        self.assertEqual(self.run_cli(before, path, "--out", out,
                                      "--max-change", 1), 1)                    # fail
        self.assertEqual(self.run_cli(self.folder / "missing.png", path), 2)   # file
        self.assertEqual(self.run_cli(), 2)                                     # usage
        self.assertEqual(self.run_cli(before, path, "--nope"), 2)              # usage
        self.assertEqual(self.run_cli(before, path, "--threshold", 999), 2)    # bad value
        self.assertEqual(self.run_cli("--help"), 0)

    def test_cli_toml_and_json_config_and_command_line_wins(self):
        before = self.save("before.png", page())
        moved = Image.new("RGB", (400, 300), "white")
        moved.paste(page(), (6, 4))
        ImageDraw.Draw(moved).rectangle((0, 0, 399, 19), fill="red")  # ignored banner
        after = self.save("after.png", moved)

        toml = self.folder / "qa.toml"
        toml.write_text('threshold = 30\nmax_change = 1.0\nalign = true\n'
                        'ignore = ["0,0,400,20:Banner"]\n', encoding="utf-8")
        out = self.folder / "toml-out"
        # Without the config's alignment and ignore area this would fail.
        self.assertEqual(self.run_cli(before, after, "--out", out,
                                      "--config", toml), 0)
        data = json.loads((out / "result.json").read_text(encoding="utf-8"))
        self.assertEqual((data["shift_x"], data["shift_y"]), (6, 4))
        self.assertEqual(data["ignore_areas"][0]["label"], "Banner")
        self.assertTrue((out / "junit.xml").exists())

        config = self.folder / "qa.json"
        config.write_text(json.dumps({
            "threshold": 30, "max_change": 0, "anti_alias": False,
            "ignore": [{"x": 0, "y": 0, "width": 400, "height": 20, "label": "Top"}],
        }), encoding="utf-8")
        loaded = load_config(config)
        self.assertEqual(loaded["ignore"][0].label, "Top")
        self.assertFalse(loaded["anti_alias"])
        self.assertEqual(self.run_cli(before, after, "--out", self.folder / "j",
                                      "--config", config), 1)
        # The command line wins over the file.
        self.assertEqual(self.run_cli(before, after, "--out", self.folder / "j2",
                                      "--config", config, "--max-change", 90), 0)

    def test_cli_bad_config_is_a_clean_error(self):
        before = self.blank()
        for name, text in (("typo.toml", "treshold = 30\n"),
                           ("broken.json", "{not json"),
                           ("wrong.json", json.dumps({"align": "yes"})),
                           ("notes.txt", "threshold = 30\n")):
            with self.subTest(name=name):
                config = self.folder / name
                config.write_text(text, encoding="utf-8")
                self.assertEqual(self.run_cli(before, before, "--config", config), 2)

    # ------------------------------------------------------------- size cap
    def test_pixel_cap_without_a_huge_picture(self):
        # The real cap is 30 megapixels; the test just lowers it for a moment.
        self.assertEqual(visual_qa_detector.MAX_IMAGE_PIXELS, 30_000_000)
        before = self.blank()  # 300 x 200 = 60,000 pixels
        with patch.object(visual_qa_detector, "MAX_IMAGE_PIXELS", 10_000):
            with self.assertRaisesRegex(ValueError, "megapixels"):
                compare_images(before, before)
        # Two allowed pictures whose shared canvas is far too big.
        wide = self.blank("wide.png", size=(1000, 90))
        tall = self.blank("tall.png", size=(90, 1000))
        with patch.object(visual_qa_detector, "MAX_IMAGE_PIXELS", 100_000):
            with self.assertRaisesRegex(ValueError, "canvas"):
                compare_images(wide, tall)


if __name__ == "__main__":
    unittest.main()
