"""Tests for v3 integration: app APIs, company security, CLI.

No public internet. The website checker is patched in-process with a fake
result in the real shape, so the queue, worker, reports, database and
polling endpoints are all real; only the network fetch is not. The private
address rules themselves are tested in test_v3_engine/test_v3_platform and
again here through the CLI refusal. Every class gets a temp data dir and a
free port (port 0), so nothing here touches Harry's real runs.
"""
import base64
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw

import app
import qa_cli
from platform_core import load_config

ROOT = Path(__file__).parent


def picture(path, rectangles=(), size=(300, 200)):
    image = Image.new("RGB", size, "white")
    for rectangle, colour in rectangles:
        ImageDraw.Draw(image).rectangle(rectangle, fill=colour)
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return path


def upload(path):
    return {"name": path.name, "data": "data:image/png;base64,"
            + base64.b64encode(path.read_bytes()).decode()}


def fake_website(url):
    """A website_checks result in the real shape, without the network."""
    return {"kind": "website-check", "url": url, "final_url": url, "status": 200,
            "elapsed_ms": 12, "checked_at": "2026-12-16T06:00:00",
            "title": "Example", "meta_description": "", "viewport": "",
            "lang": "en", "charset": "utf-8", "content_type": "text/html",
            "heading_counts": {"h1": 1}, "headings": [], "images": 1,
            "images_missing_alt": 1, "images_empty_alt": 0,
            "missing_alt_sources": [], "forms": 0, "inputs": 0,
            "unlabelled_inputs": [], "security_headers": {}, "html_bytes": 500,
            "truncated": False, "assets_found": 0, "assets": [],
            "known_asset_bytes": 0, "unknown_assets": 0,
            "known_page_weight_bytes": 500, "links_found": 1,
            "internal_links": 1, "external_links": 0, "links_checked": [],
            "broken_links": [], "duplicate_ids": [],
            "checks": [{"name": "Title", "status": "pass", "detail": "Example"},
                       {"name": "Image alt text", "status": "fail",
                        "detail": "1 image missing alt"}],
            "score": 50, "passed": False,
            "note": "HTML as served. JavaScript was not run."}


class ServerCase(unittest.TestCase):
    mode = "local"
    extra_env = {}

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls.temp.name)
        cls.data = cls.folder / "data"
        env = {"VISUAL_QA_MODE": cls.mode, "VISUAL_QA_DATA_DIR": str(cls.data),
               "VISUAL_QA_NO_BROWSER": "1", **cls.extra_env}
        app.configure(load_config(ROOT, env))
        cls.before = picture(cls.folder / "before.png")
        cls.after = picture(cls.folder / "after.png", [((20, 20, 140, 110), "red")])
        cls.server = app.make_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        app.stop_worker()
        app.watch_stop.set()
        cls.server.shutdown()
        cls.server.server_close()
        cls.temp.cleanup()

    @classmethod
    def request(cls, method, path, body=None, headers=None, csrf=True):
        sent = {"Content-Type": "application/json"}
        if csrf and method != "GET":
            sent["X-Visual-QA"] = "1"
        sent.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=20)
        conn.request(method, path,
                     json.dumps(body).encode() if body is not None else None, sent)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw.decode(errors="replace")
        return response.status, data, dict(response.getheaders())

    def compare(self, project="Shop", name="Home", headers=None, after=None, **more):
        return self.request("POST", "/api/compare", {
            "project": project, "name": name, "threshold": 30, "max_change": 1,
            "before": upload(self.before), "after": upload(after or self.after),
            **more}, headers)


class LocalAppTests(ServerCase):
    extra_env = {"VISUAL_QA_MAX_UPLOAD_MB": "1"}

    def test_page_simple_first_and_public_health(self):
        status, page, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("REAL TOOL", page)
        self.assertNotIn("planted", page.lower())
        self.assertLess(page.index("Check two screenshots"), page.index("More tools"))
        for words in ("Website capture", "Ignore areas", "Batch check", "History",
                      "Project name", "Website QA check", "Dashboard", "Schedules",
                      "tall 4,000-pixel", "not true full-page stitching",
                      "only runs while this app is open", "prefers-reduced-motion"):
            self.assertIn(words, page)
        status, health, _ = self.request("GET", "/health")
        self.assertEqual((status, health["ok"], health["mode"]), (200, True, "local"))
        self.assertEqual(self.request("GET", "/api/auth/me")[1]["user"], None)
        self.assertIn("runs", self.request("GET", "/metrics")[1])
        self.assertEqual(self.request("GET", "/api/status")[1]["max_upload_mb"], 1)

    def test_compare_dashboard_history_filters_and_upload_cap(self):
        status, result, _ = self.compare(project="Filter shop", name="Checkout",
                                         align=True)
        self.assertEqual((status, result["status"]), (200, "FAIL"))
        self.assertIsNotNone(result["ssim"])
        self.compare(project="Filter blog", name="Post", after=self.before)
        rows = self.request("GET", "/api/history?search=Checkout")[1]
        self.assertEqual([r["id"] for r in rows], [result["id"]])
        self.assertNotIn("folder", rows[0])  # server paths stay on the server
        failed = self.request("GET", "/api/history?project=Filter%20shop&status=FAIL&kind=check")[1]
        self.assertTrue(failed and all(r["status"] == "FAIL" for r in failed))
        dash = self.request("GET", "/api/dashboard")[1]
        self.assertGreaterEqual(dash["totals"]["runs"], 2)
        self.assertTrue(dash["trends"])
        big = {"name": "big.png", "data": base64.b64encode(b"x" * 1_200_000).decode()}
        status, error, _ = self.request("POST", "/api/compare", {
            "project": "Filter shop", "before": big, "after": upload(self.after)})
        self.assertEqual(status, 400)
        self.assertIn("bigger than 1 MB", error["error"])
        self.assertGreater(app.max_request_bytes(), app.CONFIG.max_upload_bytes * 2)

    def test_website_check_job_without_internet(self):
        original = app.check_website
        app.check_website = fake_website
        app.start_worker()
        try:
            status, queued, _ = self.request("POST", "/api/website-check", {
                "project": "Job shop", "name": "Home HTML",
                "url": "https://example.com"})
            self.assertEqual((status, queued["status"]), (200, "queued"))
            job = None
            for _ in range(60):
                job = self.request("GET", f"/api/jobs/{queued['job_id']}")[1]
                if job["status"] in ("done", "failed"):
                    break
                time.sleep(0.1)
            self.assertEqual(job["status"], "done", job)
            self.assertEqual(job["result"]["score"], 50)
            rows = self.request("GET", "/api/history?kind=website-check&project=Job%20shop")[1]
            self.assertEqual(rows[0]["score"], 50)
            self.assertIsNone(rows[0]["change_percent"])  # never a fake percent
            status, decided, _ = self.request("POST", "/api/decision", {
                "id": rows[0]["id"], "decision": "bug", "note": "Alt text"})
            self.assertEqual(status, 200)
            self.assertTrue(decided["markdown"].endswith("website-report.md"))
            self.assertTrue(any(j["id"] == queued["job_id"]
                                for j in self.request("GET", "/api/jobs")[1]))
            status, error, _ = self.request("POST", "/api/website-check", {
                "project": "Job shop", "url": "http://127.0.0.1:8765/"})
            self.assertEqual(status, 400)  # private stays refused, no flag
        finally:
            app.stop_worker()
            app.check_website = original

    def test_schedules_baseline_versions_and_backup(self):
        app.stop_worker()
        status, schedule, _ = self.request("POST", "/api/schedules", {
            "project": "Plan shop", "name": "Daily", "url": "https://example.com",
            "interval_minutes": 1440})
        self.assertEqual(status, 200)
        self.assertTrue(any(s["id"] == schedule["id"]
                            for s in self.request("GET", "/api/schedules")[1]))
        self.assertEqual(self.request("DELETE", f"/api/schedules/{schedule['id']}")[0], 200)
        self.assertFalse(any(s["id"] == schedule["id"]
                             for s in self.request("GET", "/api/schedules")[1]))

        folder = app.new_run("website")
        (folder / "inputs").mkdir()
        shutil.copy(self.after, folder / "inputs" / "current-desktop.png")
        app.run_compare(self.before, self.after, folder, 30, "Plan shop",
                        "Home page (desktop)", "website", None, 1,
                        {"url": "https://example.com", "size": "desktop",
                         "page": "Home page"})
        status, approved, _ = self.request("POST", "/api/baseline/approve", {
            "project": "Plan shop", "name": "Home page", "size": "desktop"})
        self.assertEqual((status, approved["version"]), (200, 1))
        again = self.request("POST", "/api/baseline/approve", {"run_id": folder.name})[1]
        self.assertEqual(again["version"], 2)
        versions = self.request(
            "GET", "/api/baselines?project=Plan%20shop&name=Home%20page")[1]
        self.assertEqual([v["version"] for v in versions], [1, 2])
        rolled = self.request("POST", "/api/baseline/approve", {
            "project": "Plan shop", "name": "Home page", "size": "desktop",
            "version": 1})[1]
        self.assertEqual(rolled["version"], 1)

        status, backup, _ = self.request("POST", "/api/backup", {})
        self.assertEqual(status, 200)
        with zipfile.ZipFile(backup["path"]) as archive:
            names = archive.namelist()
        self.assertIn("visual-qa.db", names)
        self.assertTrue(any(n.startswith("runs/") for n in names))
        logs = (self.data / "logs" / "visual-qa.jsonl").read_text(encoding="utf-8")
        self.assertIn("backup.created", logs)


class CompanyAppTests(ServerCase):
    mode = "company"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.empty = cls.request("GET", "/api/auth/me")
        for name, role in (("boss", "admin"), ("edd", "editor"),
                           ("viv", "viewer"), ("out", "viewer")):
            app.STORE.create_user(name, f"{name}-password-1", role)
        users = {u["username"]: u for u in app.STORE.list_users()}
        app.STORE.grant_project(users["edd"]["id"], "Shop", "editor")
        app.STORE.grant_project(users["viv"]["id"], "Shop", "viewer")
        cls.users = users

    def login(self, name):
        status, body, headers = self.request("POST", "/api/auth/login", {
            "username": name, "password": f"{name}-password-1"})
        self.assertEqual(status, 200, body)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)  # plain http test, no proxy header
        return {"Cookie": cookie.split(";")[0]}

    def test_no_users_message_and_unauthenticated_blocked(self):
        status, body, _ = self.empty
        self.assertEqual((status, body["has_users"]), (401, False))
        self.assertIn("qa_cli.py create-user", body["error"])
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/health")[0], 200)
        for path in ("/api/history", "/api/dashboard", "/api/status", "/metrics",
                     "/api/jobs", "/api/schedules", "/api/users", "/api/audit",
                     "/runs/anything/report.html"):
            self.assertEqual(self.request("GET", path)[0], 401, path)
        self.assertEqual(self.request("POST", "/api/compare", {})[0], 401)
        self.assertEqual(self.request("POST", "/api/auth/login", {
            "username": "boss", "password": "wrong-password"})[0], 401)

    def test_permissions_csrf_api_key_and_audit(self):
        boss, ed, vi, out = (self.login(n) for n in ("boss", "edd", "viv", "out"))
        status, run, _ = self.compare(headers=boss)
        self.assertEqual(status, 200)
        # Cookie write without the CSRF header is refused before anything runs.
        self.assertEqual(self.request("POST", "/api/decision", {
            "id": run["id"], "decision": "bug"}, boss, csrf=False)[0], 403)
        # Viewer reads the granted project, writes nothing.
        self.assertTrue(any(r["id"] == run["id"] for r in
                            self.request("GET", "/api/history", headers=vi)[1]))
        self.assertEqual(self.request("GET", run["report"], headers=vi)[0], 200)
        self.assertEqual(self.compare(headers=vi)[0], 403)
        self.assertEqual(self.request("POST", "/api/decision", {
            "id": run["id"], "decision": "bug"}, vi)[0], 403)
        self.assertEqual(self.request("GET", "/api/audit", headers=vi)[0], 403)
        self.assertEqual(self.request("GET", "/api/users", headers=vi)[0], 403)
        self.assertEqual(self.request("POST", "/api/backup", {}, vi)[0], 403)
        self.assertEqual(self.request("GET", "/metrics", headers=vi)[0], 403)
        # No grant, no project at all.
        self.assertEqual(self.request("GET", "/api/history", headers=out)[1], [])
        self.assertEqual(self.request("GET", run["report"], headers=out)[0], 403)
        self.assertEqual(self.request("GET", "/api/dashboard", headers=out)[1]
                         ["totals"]["runs"], 0)
        # Editor writes in Shop, not in a project they were never granted.
        self.assertEqual(self.compare(headers=ed, name="Editor run")[0], 200)
        self.assertEqual(self.compare(project="Secret", headers=ed)[0], 403)
        # Admin makes a user and a grant; a viewer cannot.
        self.assertEqual(self.request("POST", "/api/users", {
            "username": "newbie", "password": "newbie-password",
            "role": "viewer"}, vi)[0], 403)
        self.assertEqual(self.request("POST", "/api/users", {
            "username": "newbie", "password": "newbie-password",
            "role": "viewer"}, boss)[0], 200)
        self.assertEqual(self.request("POST", "/api/users/grant", {
            "username": "newbie", "project": "Shop", "role": "viewer"}, boss)[0], 200)
        # API key for CI: shown once, Bearer works with no cookie and no CSRF.
        status, key, _ = self.request("POST", "/api/api-keys", {"name": "CI"}, ed)
        self.assertEqual(status, 200)
        bearer = {"Authorization": f"Bearer {key['key']}"}
        self.assertEqual(self.request("GET", "/api/history", headers=bearer)[0], 200)
        ci = self.request("POST", "/api/compare", {
            "project": "Shop", "name": "CI run", "max_change": 1,
            "before": upload(self.before), "after": upload(self.before)},
            bearer, csrf=False)
        self.assertEqual(ci[0], 200)
        listed = self.request("GET", "/api/api-keys", headers=ed)[1]
        self.assertNotIn(key["key"], json.dumps(listed))  # hash only, never again
        self.assertEqual(self.request("POST", "/api/api-keys/revoke",
                                      {"id": key["id"]}, ed)[0], 200)
        self.assertEqual(self.request("GET", "/api/history", headers=bearer)[0], 401)
        audit = self.request("GET", "/api/audit", headers=boss)[1]
        actions = {row["action"] for row in audit}
        self.assertTrue({"login.ok", "login.failed", "user.created_by",
                         "project.granted_by", "api_key.revoked"} <= actions)
        logs = (self.data / "logs" / "visual-qa.jsonl").read_text(encoding="utf-8")
        for secret in ("boss-password-1", key["key"], boss["Cookie"].split("=")[1]):
            self.assertNotIn(secret, logs + json.dumps(audit))

    def test_login_rate_limit(self):
        for _ in range(app.LOGIN_LIMIT):
            self.request("POST", "/api/auth/login",
                         {"username": "ghost", "password": "ghost-password"})
        self.assertEqual(self.request("POST", "/api/auth/login", {
            "username": "ghost", "password": "ghost-password"})[0], 429)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.before = picture(self.folder / "before.png")
        self.after = picture(self.folder / "after.png", [((20, 20, 140, 110), "red")])
        self.env = dict(os.environ, VISUAL_QA_DATA_DIR=str(self.folder / "data"),
                        VISUAL_QA_MODE="company")

    def tearDown(self):
        self.temp.cleanup()

    def cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, "qa_cli.py", *args], cwd=ROOT,
                              env=self.env, input=stdin, capture_output=True,
                              text=True, timeout=60)

    def test_compare_config_align_and_exit_codes(self):
        config = self.folder / "qa.json"
        config.write_text(json.dumps({"threshold": 30, "max_change": 1,
                                      "align": True}), encoding="utf-8")
        failed = self.cli("compare", str(self.before), str(self.after),
                          "--config", str(config), "--out", str(self.folder / "r1"))
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertTrue((self.folder / "r1" / "junit.xml").exists())
        passed = self.cli("compare", str(self.before), str(self.before),
                          "--align", "--max-change", "1",
                          "--out", str(self.folder / "r2"))
        self.assertEqual(passed.returncode, 0)
        self.assertEqual(self.cli("compare", "nope.png", str(self.after)).returncode, 2)
        self.assertEqual(self.cli("website", "http://localhost:8765/").returncode, 2)
        result, folder = qa_cli.run_website("https://example.com",
                                            self.folder / "web",
                                            checker=fake_website)
        self.assertEqual(result["score"], 50)
        self.assertTrue((folder / "junit.xml").exists())

    def test_users_key_health_backup_restore(self):
        made = self.cli("create-user", "harry", "--role", "admin",
                        "--password-stdin", stdin="harry-password-1\n")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertNotIn("harry-password-1", made.stdout + made.stderr)
        self.cli("create-user", "sam", "--password-stdin", stdin="sam-password-1\n")
        self.assertEqual(self.cli("grant", "sam", "Shop", "editor").returncode, 0)
        key = self.cli("api-key", "sam", "--name", "CI")
        self.assertEqual(key.returncode, 0)
        self.assertIn("vqa_", key.stdout)
        self.assertEqual(json.loads(self.cli("health").stdout)["mode"], "company")
        status = json.loads(self.cli("status").stdout)
        self.assertEqual(status["counts"]["users"], 2)
        self.assertNotIn("password", json.dumps(status).lower().replace(
            "password hashes", ""))
        archive = self.folder / "backup.zip"
        self.assertEqual(self.cli("backup", "--out", str(archive)).returncode, 0)
        target = self.folder / "restored"
        self.assertEqual(self.cli("restore", str(archive),
                                  "--target", str(target)).returncode, 0)
        self.assertTrue((target / "visual-qa.db").exists())
        # Existing data is refused until --force is said on purpose.
        self.assertEqual(self.cli("restore", str(archive),
                                  "--target", str(target)).returncode, 2)
        self.assertEqual(self.cli("restore", str(archive), "--target",
                                  str(target), "--force").returncode, 0)


if __name__ == "__main__":
    unittest.main()
