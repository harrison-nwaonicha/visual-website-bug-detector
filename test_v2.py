"""Tests for v2: capture code, ignore areas, pass/fail, projects, history,
batch, tester decisions and bug-report export. No internet is used: website
capture is tested with a fake browser runner."""
import base64
import csv
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

import qa_features
from qa_features import (batch_check, capture_website, find_browser, history,
                         set_decision, validate_public_url, write_meta)
from visual_qa_detector import IgnoreArea, compare_images, parse_ignore_area, save_report

ROOT = Path(__file__).parent


def picture(path, rectangles=(), size=(300, 200)):
    image = Image.new("RGB", size, "white")
    for rectangle, colour in rectangles:
        ImageDraw.Draw(image).rectangle(rectangle, fill=colour)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


class DetectorV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.before = picture(self.folder / "before.png")
        self.after = picture(self.folder / "after.png",
                             [((0, 0, 299, 39), "red"), ((60, 100, 119, 159), "blue")])

    def tearDown(self):
        self.temp.cleanup()

    def test_ignore_area_skips_banner_and_overlaps_once(self):
        result, *_ = compare_images(
            self.before, self.after,
            ignore_areas=[parse_ignore_area("0,0,300,40:Banner"),
                          IgnoreArea.from_xywh(0, 0, 100, 40, "Date")])
        self.assertEqual(len(result.boxes), 1)
        self.assertGreaterEqual(result.boxes[0].top, 90)
        self.assertEqual(result.ignored_pixels, 300 * 40)
        self.assertEqual(result.checked_pixels, 300 * 160)

    def test_pass_fail_limit(self):
        failed, *_ = compare_images(self.before, self.after, max_change_percent=1)
        passed, *_ = compare_images(self.before, self.after, max_change_percent=90)
        no_limit, *_ = compare_images(self.before, self.after)
        self.assertFalse(failed.passed)
        self.assertTrue(passed.passed)
        self.assertIsNone(no_limit.passed)
        with self.assertRaises(ValueError):
            compare_images(self.before, self.after, max_change_percent=101)


class CaptureTests(unittest.TestCase):
    def test_public_url_rules(self):
        self.assertEqual(validate_public_url("example.com"), "https://example.com")
        for bad in ("http://localhost:8000", "http://192.168.1.5/", "file:///etc/passwd",
                    "https://user:secret@example.com", "https://intranet"):
            with self.assertRaises(ValueError):
                validate_public_url(bad)

    def test_find_existing_browser_only(self):
        with tempfile.TemporaryDirectory() as folder:
            fake = Path(folder) / "msedge.exe"; fake.touch()
            self.assertEqual(find_browser({"VISUAL_QA_BROWSER": str(fake)}), fake)
            self.assertEqual(find_browser({}, which=lambda n: str(fake) if n == "msedge" else None), fake)

    def test_capture_command_desktop_and_phone(self):
        with tempfile.TemporaryDirectory() as folder:
            commands = []
            def runner(command, **_):
                commands.append(command)
                output = Path(next(x.split("=", 1)[1] for x in command if x.startswith("--screenshot=")))
                picture(output)
                return subprocess.CompletedProcess(command, 0, "", "")
            for size, expected in (("desktop", "1366,768"), ("phone", "390,844")):
                out = capture_website("https://example.com", Path(folder) / f"{size}.png",
                                      size, browser=Path("msedge"), runner=runner)
                self.assertTrue(out.exists())
                self.assertIn(f"--window-size={expected}", commands[-1])
                self.assertIn("--headless", commands[-1])
                self.assertEqual(commands[-1][-1], "https://example.com")

    def test_friendly_fallback_when_no_browser(self):
        with patch.object(qa_features, "find_browser", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Nothing was installed"):
                capture_website("https://example.com", "x.png")


class ProjectHistoryBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.runs = self.root / "runs"; self.runs.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def make_run(self, name="check-1", project="Shop", label="Home", meta=True):
        before = picture(self.root / "b.png")
        after = picture(self.root / "a.png", [((20, 20, 90, 80), "blue")])
        folder = self.runs / name
        save_report(before, after, folder, max_change_percent=1)
        if meta:
            write_meta(folder, project, label)
        return folder

    def test_history_projects_and_old_runs(self):
        self.make_run()
        self.make_run("old-check", meta=False)
        rows = history(self.runs, self.root)
        self.assertEqual({r["project"] for r in rows}, {"Shop", "Old runs"})
        shop = next(r for r in rows if r["project"] == "Shop")
        self.assertEqual((shop["name"], shop["status"]), ("Home", "FAIL"))
        self.assertTrue(shop["report"].endswith("/report.html"))

    def test_decision_note_and_exports(self):
        folder = self.make_run()
        md, csv_file = set_decision(folder, "bug", "Button moved, check checkout")
        text = md.read_text(encoding="utf-8")
        self.assertIn("Tester decision: Bug", text)
        self.assertIn("Button moved", text)
        rows = list(csv.DictReader(csv_file.read_text(encoding="utf-8").splitlines()))
        self.assertEqual(rows[0]["decision"], "Bug")
        self.assertEqual(rows[0]["project"], "Shop")
        with self.assertRaises(ValueError):
            set_decision(folder, "maybe")

    def test_batch_matching_names_and_missing(self):
        base, current = self.root / "base", self.root / "current"
        picture(base / "home.png"); picture(current / "home.png")
        picture(base / "pay.png")
        picture(current / "pay.png", [((10, 10, 150, 100), "red")])
        picture(base / "gone.png"); picture(current / "new.png")
        summary = batch_check(base, current, self.runs, self.root, "Shop",
                              max_change=1)
        self.assertEqual((summary["checked"], summary["passed"], summary["failed"]), (2, 1, 1))
        self.assertEqual(summary["only_in_baseline"], ["gone.png"])
        self.assertEqual(summary["only_in_current"], ["new.png"])
        self.assertTrue((self.root / summary["summary"].lstrip("/")).exists())
        self.assertEqual(len(history(self.runs, self.root)), 2)


BASE = "http://127.0.0.1:18766"


def upload(path):
    return {"name": path.name,
            "data": "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()}


def post(path, body=None):
    request = urllib.request.Request(BASE + path, json.dumps(body or {}).encode(),
                                     {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(request, timeout=20))


class AppV2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = dict(os.environ, VISUAL_QA_PORT="18766", VISUAL_QA_NO_BROWSER="1")
        cls.proc = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT, env=env)
        for _ in range(50):
            try:
                cls.page = urllib.request.urlopen(BASE + "/", timeout=1).read().decode(); break
            except Exception:
                time.sleep(.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate(); cls.proc.wait(timeout=5)

    def test_compare_history_decision_and_batch_apis(self):
        self.assertLess(self.page.index("Check two screenshots"), self.page.index("More tools"))
        for words in ("Website capture", "Ignore areas", "Batch check", "History", "Project name"):
            self.assertIn(words, self.page)
        before, after = ROOT / "demo/before.png", ROOT / "demo/after.png"
        result = post("/api/compare", {
            "before": upload(before), "after": upload(after), "threshold": 30,
            "project": "Test shop", "name": "API home", "max_change": 1,
            "ignore_areas": ["0,0,9999,10:Top"]})
        self.assertEqual(result["status"], "FAIL")
        rows = json.load(urllib.request.urlopen(BASE + "/api/history"))
        self.assertTrue(any(r["id"] == result["id"] and r["project"] == "Test shop" for r in rows))
        exported = post("/api/decision", {"id": result["id"], "decision": "normal",
                                          "note": "Planned redesign"})
        self.assertIn("Normal change",
                      urllib.request.urlopen(BASE + exported["markdown"]).read().decode())
        batch = post("/api/batch", {"project": "Test shop", "threshold": 30, "max_change": 1,
                                    "baseline": [upload(before)], "current": [upload(before)]})
        # Same file name on both sides is the matching pair.
        self.assertEqual((batch["checked"], batch["passed"]), (1, 1))
        browser = json.load(urllib.request.urlopen(BASE + "/api/browser"))
        self.assertIn("found", browser)


if __name__ == "__main__":
    unittest.main()
