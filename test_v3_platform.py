"""Tests for v3 website_checks.py and platform_core.py.

Everything is local and deterministic: a fixture HTTP server on 127.0.0.1
(through the tests-only private flag), temporary folders, explicit `now`
values instead of sleeps. No internet, no real accounts, no deployment.
Run: python -m unittest test_v3_platform -v
"""
import json
import sqlite3
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import platform_core as pc
import website_checks as wc

GOOD = """<!doctype html><html lang="en"><head><title>A proper page title</title>
<meta name="description" content="A test page.">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/style.css"></head><body>
<h1>Main heading</h1><h2>Section</h2>
<img src="/logo.png" alt="Company logo">
<form><label for="email">Email</label><input id="email" name="email" type="email">
<label>Notes <textarea name="notes"></textarea></label>
<input type="submit" value="Send"></form>
<a href="/good">Home</a> <a href="/head-refused">Odd server</a>
<a href="mailto:x@example.com">Mail</a> <a href="#top">Top</a>
</body></html>"""

BAD = """<html><head></head><body><h1>One</h1><h1>Two</h1>
<img src="/logo.png"><img src="/logo.png" alt="">
<form><input name="q"><select name="pick"></select></form>
<div id="same"></div><p id="same"></p>
<a href="/good">Fine</a><a href="/missing-page">Broken</a>
</body></html>"""


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _send(self, status, body=b"", kind="text/html; charset=utf-8", headers=None,
              length=True):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if length:
            self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _route(self):
        path = self.path.split("?")[0]
        secure = {"Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
                  "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
        if path == "/good":
            self._send(200, GOOD.encode(), headers=secure)
        elif path == "/bad":
            self._send(200, BAD.encode())
        elif path == "/style.css":
            self._send(200, b"body{color:#111}" * 10, "text/css")
        elif path == "/logo.png":
            self._send(200, b"\x89PNG" + b"0" * 100, "image/png", length=False)
        elif path == "/head-refused":
            if self.command == "HEAD":
                self._send(405)
            else:
                self._send(200, b"<html><title>GET works here</title></html>")
        elif path == "/redirect":
            self._send(302, headers={"Location": "/good"})
        elif path == "/redirect-login":
            self._send(302, headers={"Location": "http://user:secret@127.0.0.1:9/"})
        elif path == "/many-links":
            links = "".join(f"<a href='/good?n={n}'>{n}</a>" for n in range(40))
            self._send(200, f"<html lang='en'><title>Many links here</title>{links}".encode())
        elif path == "/binary":
            self._send(200, b"\x89PNG123", "image/png")
        else:
            self._send(404, b"<html><title>Not found page</title><h1>Gone</h1></html>")

    do_GET = do_HEAD = _route


class WebsiteChecksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def check(self, path, **kwargs):
        kwargs.setdefault("delay", 0)
        return wc.check_website(self.base + path, _allow_private_for_tests=True, **kwargs)

    def statuses(self, result):
        return {c["name"]: c["status"] for c in result["checks"]}

    def test_good_page(self):
        r = self.check("/good")
        self.assertEqual((r["status"], r["title"], r["lang"]), (200, "A proper page title", "en"))
        self.assertEqual(r["meta_description"], "A test page.")
        self.assertIn("width=device-width", r["viewport"])
        self.assertEqual((r["heading_counts"]["h1"], r["heading_counts"]["h2"]), (1, 1))
        self.assertEqual((r["images"], r["images_missing_alt"], r["forms"]), (1, 0, 1))
        self.assertEqual(r["unlabelled_inputs"], [])
        self.assertEqual(r["broken_links"], [])          # HEAD 405 fell back to small GET
        self.assertEqual(r["links_found"], 2)            # mailto and #top dropped
        self.assertGreater(r["known_asset_bytes"], 0)    # stylesheet size known
        self.assertEqual(r["unknown_assets"], 1)         # logo sent no Content-Length
        self.assertEqual(r["known_page_weight_bytes"], r["html_bytes"] + r["known_asset_bytes"])
        s = self.statuses(r)
        self.assertEqual(s["Security headers"], "pass")  # frame-ancestors counts
        self.assertEqual(s["HTTPS"], "warn")             # fixture is http, said plainly
        self.assertTrue(r["passed"])
        self.assertIn("JavaScript was not run", r["note"])
        self.assertIsInstance(r["elapsed_ms"], int)

    def test_bad_page_fails_honestly(self):
        r = self.check("/bad")
        s = self.statuses(r)
        self.assertEqual((r["images_missing_alt"], r["images_empty_alt"]), (1, 1))
        self.assertEqual(len(r["unlabelled_inputs"]), 2)
        self.assertEqual(r["duplicate_ids"], ["same"])
        self.assertEqual(len(r["broken_links"]), 1)
        self.assertEqual(r["broken_links"][0]["status"], 404)
        for name in ("Title", "Image alt text", "Form labels", "Security headers",
                     "Broken links"):
            self.assertEqual(s[name], "fail", name)
        self.assertFalse(r["passed"])
        self.assertLess(r["score"], 60)

    def test_private_link_is_skipped_not_fetched(self):
        # In public mode the validator rejects it; prove that directly too.
        with self.assertRaises(ValueError):
            wc._validate_target("https://127.0.0.1:9/private")
        skipped = wc._small_request(wc._opener(False), "https://127.0.0.1:9/private", 2, False)
        self.assertIsNone(skipped["status"])
        self.assertIn("private", skipped["skipped"].lower())

    def test_redirect_followed_and_login_redirect_refused(self):
        r = self.check("/redirect")
        self.assertTrue(r["final_url"].endswith("/good"))
        with self.assertRaises(ValueError):
            self.check("/redirect-login")

    def test_link_hard_cap(self):
        r = self.check("/many-links", link_cap=500)
        self.assertEqual(r["links_found"], 40)
        self.assertEqual(len(r["links_checked"]), 20)

    def test_404_page_is_a_result_not_a_crash(self):
        r = self.check("/missing-page")
        self.assertEqual(r["status"], 404)
        self.assertEqual(self.statuses(r)["Page answers"], "fail")

    def test_non_html_refused(self):
        with self.assertRaises(ValueError):
            self.check("/binary")

    def test_public_mode_rejects_private_and_credentials(self):
        for url in ("http://127.0.0.1:8765/", "http://localhost:8765/",
                    "https://user:pw@example.com/", "file:///etc/passwd",
                    "https://192.168.1.1/"):
            with self.assertRaises(ValueError, msg=url):
                wc.check_website(url, delay=0)

    def test_dns_pointing_private_is_rejected(self):
        answer = [(2, 1, 6, "", ("10.0.0.5", 443))]
        with mock.patch("website_checks.socket.getaddrinfo", return_value=answer):
            with self.assertRaises(ValueError):
                wc._validate_target("https://sneaky.example.com/")
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("website_checks.socket.getaddrinfo", return_value=public):
            self.assertEqual(wc._validate_target("https://example.com/"),
                             "https://example.com/")

    def test_reports_all_five_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = wc.save_website_report(self.check("/bad"), Path(tmp) / "run")
            self.assertEqual(set(files), {"html", "json", "markdown", "csv", "junit"})
            page = files["html"].read_text()
            self.assertIn("Website check", page)
            self.assertIn("JavaScript was not run", page)
            self.assertEqual(json.loads(files["json"].read_text())["kind"], "website-check")
            self.assertIn("Broken links", files["markdown"].read_text())
            self.assertIn("Image alt text,fail", files["csv"].read_text())
            suite = ET.parse(files["junit"]).getroot()
            self.assertGreater(int(suite.get("failures")), 0)
            self.assertEqual(int(suite.get("tests")), len(list(suite)))


def make_run(root, name, project="Shop", kind="check", change=2.5, passed=True,
             created=None, url=""):
    created = created or datetime.now().isoformat(timespec="seconds")
    folder = Path(root) / "runs" / name
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(
        {"change_percent": change, "boxes": [{"left": 1}], "passed": passed,
         "max_change_percent": 5.0}))
    (folder / "meta.json").write_text(json.dumps(
        {"project": project, "name": name, "kind": kind, "created": created,
         "decision": "needs_look", "note": "", "url": url}))
    (folder / "report.html").write_text("<h1>report</h1>")
    return folder


class PlatformTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = pc.Store(self.root / "visual-qa.db")

    def tearDown(self):
        self.tmp.cleanup()

    # ---------------------------------------------------------------- config
    def test_config_local_default_and_company(self):
        local = pc.load_config(self.root, env={})
        self.assertEqual((local.mode, local.host, local.port), ("local", "127.0.0.1", 8765))
        self.assertEqual(local.runs_dir, self.root / "runs")
        company = pc.load_config(self.root, env={
            "VISUAL_QA_MODE": "company", "VISUAL_QA_PORT": "9000",
            "VISUAL_QA_DATA_DIR": "data", "VISUAL_QA_WORKERS": "99",
            "VISUAL_QA_MAX_UPLOAD_MB": "10"})
        self.assertEqual((company.host, company.port, company.workers), ("0.0.0.0", 9000, 8))
        self.assertEqual(company.db_path, self.root / "data" / "visual-qa.db")
        self.assertEqual(company.max_upload_bytes, 10 * 1024 * 1024)
        with self.assertRaises(ValueError):
            pc.load_config(self.root, env={"VISUAL_QA_MODE": "cloud"})
        with self.assertRaises(ValueError):
            pc.load_config(self.root, env={"VISUAL_QA_PORT": "abc"})

    def test_structured_log(self):
        path = self.root / "logs" / "x.jsonl"
        pc.log_event(path, "run.done", run="r1", ms=12)
        row = json.loads(path.read_text())
        self.assertEqual((row["event"], row["run"], row["ms"]), ("run.done", "r1", 12))

    # ------------------------------------------------------------------ runs
    def test_sync_idempotent_search_dashboard_decision(self):
        make_run(self.root, "check-1", passed=True)
        make_run(self.root, "check-2", project="Blog", passed=False, change=9.0)
        (self.root / "runs" / "inputs-only").mkdir()     # no result: skipped
        first = self.store.sync_runs(self.root / "runs", self.root)
        second = self.store.sync_runs(self.root / "runs", self.root)
        self.assertEqual(first, {"seen": 3, "recorded": 2})
        self.assertEqual(second, first)
        self.assertEqual(len(self.store.list_runs()), 2)  # no duplicates
        row = self.store.list_runs(project="Blog")[0]
        for key in ("id", "created", "project", "name", "kind", "url",
                    "change_percent", "boxes", "max_change_percent", "status",
                    "decision", "decision_label", "note", "report"):
            self.assertIn(key, row)                       # history() keys kept
        self.assertEqual((row["status"], row["report"]),
                         ("FAIL", "/runs/check-2/report.html"))
        self.assertEqual(len(self.store.list_runs(search="check-1")), 1)
        self.assertEqual(len(self.store.list_runs(status="PASS")), 1)
        dash = self.store.dashboard()
        self.assertEqual(dash["totals"]["runs"], 2)
        self.assertEqual((dash["totals"]["passed"], dash["totals"]["failed"]), (1, 1))
        self.assertEqual(len(dash["projects"]), 2)
        self.assertTrue(dash["trends"] and dash["recent"])
        updated = self.store.update_run_decision("check-2", "bug", "Button moved")
        self.assertEqual((updated["decision"], updated["decision_label"]), ("bug", "Bug"))
        meta = json.loads((self.root / "runs/check-2/meta.json").read_text())
        self.assertEqual(meta["decision"], "bug")         # DB and folder agree
        with self.assertRaises(ValueError):
            self.store.update_run_decision("check-2", "maybe")

    def test_website_run_keeps_score_not_fake_zero_percent(self):
        folder = self.root / "runs" / "website-1"
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps(
            {"kind": "website-check", "score": 82, "passed": True,
             "checks": [{"name": "Title", "status": "pass", "detail": "x"}]}))
        (folder / "meta.json").write_text(json.dumps(
            {"project": "Shop", "name": "Home", "kind": "website-check",
             "created": "2026-12-16T12:00:00", "decision": "needs_look",
             "url": "https://example.com"}))
        row = self.store.record_run(folder, self.root)
        self.assertEqual((row["score"], row["change_percent"], row["status"]),
                         (82, None, "PASS"))

    # ------------------------------------------------------------------ auth
    def test_users_passwords_sessions(self):
        admin = self.store.create_user("harry", "correct horse", "admin")
        self.assertNotIn("password_hash", admin)
        raw = sqlite3.connect(self.root / "visual-qa.db").execute(
            "SELECT password_hash FROM users").fetchone()[0]
        self.assertTrue(raw.startswith("pbkdf2_sha256$"))
        self.assertNotIn("correct", raw)
        self.assertEqual(self.store.verify_user("HARRY", "correct horse")["id"], admin["id"])
        self.assertIsNone(self.store.verify_user("harry", "wrong password"))
        self.assertIsNone(self.store.verify_user("nobody", "correct horse"))
        with self.assertRaises(ValueError):
            self.store.create_user("harry", "another password")
        with self.assertRaises(ValueError):
            self.store.create_user("shorty", "tiny")
        start = datetime(2026, 12, 16, 9, 0, 0)
        token = self.store.create_session(admin["id"], hours=2, now=start)
        stored = sqlite3.connect(self.root / "visual-qa.db").execute(
            "SELECT token_hash FROM sessions").fetchone()[0]
        self.assertNotEqual(stored, token)                # hashed at rest
        self.assertEqual(self.store.verify_session(token, now=start)["username"], "harry")
        self.assertIsNone(self.store.verify_session(
            token, now=start + timedelta(hours=3)))       # expired
        self.assertTrue(self.store.revoke_session(token))
        self.assertIsNone(self.store.verify_session(token, now=start))

    def test_project_permissions_and_audit(self):
        admin = self.store.create_user("boss", "password one", "admin")
        editor = self.store.create_user("editor1", "password two", "editor")
        viewer = self.store.create_user("viewer1", "password three", "viewer")
        self.assertTrue(self.store.check_permission(admin["id"], "Anything", write=True))
        self.assertFalse(self.store.check_permission(editor["id"], "Shop"))  # no grant yet
        self.store.grant_project(editor["id"], "Shop", "editor")
        self.store.grant_project(viewer["id"], "Shop", "viewer")
        self.assertTrue(self.store.check_permission(editor["id"], "Shop", write=True))
        self.assertTrue(self.store.check_permission(viewer["id"], "Shop"))
        self.assertFalse(self.store.check_permission(viewer["id"], "Shop", write=True))
        self.assertFalse(self.store.check_permission(viewer["id"], "Blog"))
        self.assertFalse(self.store.check_permission(None, "Shop"))
        actions = [a["action"] for a in self.store.list_audit()]
        self.assertIn("project.granted", actions)
        self.assertIn("user.created", actions)

    def test_api_keys_shown_once_hashed_revocable(self):
        user = self.store.create_user("ci-user", "password four", "editor")
        made = self.store.create_api_key(user["id"], "CI")
        self.assertTrue(made["key"].startswith("vqa_"))
        listed = self.store.list_api_keys(user["id"])[0]
        self.assertEqual(listed["prefix"], made["key"][:12])
        self.assertNotIn("key", listed)
        self.assertNotIn("key_hash", listed)
        self.assertEqual(self.store.verify_api_key(made["key"])["id"], user["id"])
        self.assertIsNone(self.store.verify_api_key("vqa_wrong"))
        self.assertTrue(self.store.revoke_api_key(made["id"], user_id=user["id"]))
        self.assertIsNone(self.store.verify_api_key(made["key"]))

    # ------------------------------------------------------------------ jobs
    def test_jobs_success_retry_backoff_failure(self):
        now = datetime(2026, 12, 16, 9, 0, 0)
        ok = self.store.enqueue_job("echo", {"n": 1}, run_after=now)
        done = self.store.run_once({"echo": lambda p: {"n": p["n"] + 1}}, now=now)
        self.assertEqual((done["id"], done["status"], done["result"]), (ok, "done", {"n": 2}))
        self.assertIsNone(self.store.run_once({}, now=now))   # nothing due

        flaky = self.store.enqueue_job("flaky", {}, max_attempts=2, run_after=now)
        def boom(_):
            raise RuntimeError("site timed out")
        first = self.store.run_once({"flaky": boom}, now=now)
        self.assertEqual((first["status"], first["attempts"]), ("queued", 1))
        self.assertEqual(first["run_after"], (now + timedelta(seconds=10)).isoformat(timespec="seconds"))
        self.assertIsNone(self.store.run_once({"flaky": boom}, now=now))  # backoff respected
        second = self.store.run_once({"flaky": boom}, now=now + timedelta(seconds=10))
        self.assertEqual(second["status"], "failed")
        self.assertIn("site timed out", second["error"])

        unknown = self.store.enqueue_job("mystery", {}, run_after=now)
        self.assertEqual(self.store.run_once({}, now=now)["status"], "failed")
        self.assertEqual(len(self.store.list_jobs(status="failed")), 2)
        self.assertEqual(self.store.get_job(unknown)["attempts"], 1)

    def test_worker_thread_runs_and_stops(self):
        seen = threading.Event()
        self.store.enqueue_job("ping", {})
        worker = pc.JobWorker(self.store, {"ping": lambda p: seen.set() or {}},
                              poll_seconds=0.05).start()
        try:
            self.assertTrue(seen.wait(5))
        finally:
            worker.stop()
        self.assertFalse(worker.running)
        self.assertEqual(self.store.list_jobs()[0]["status"], "done")

    # -------------------------------------------------------------- schedules
    def test_schedules_due_and_enqueue(self):
        now = datetime(2026, 12, 16, 9, 0, 0)
        row = self.store.create_schedule("Home daily", "https://example.com",
                                         project="Shop", interval_minutes=1, start=now)
        self.assertEqual(row["interval_minutes"], 5)      # polite minimum
        self.assertEqual(len(self.store.due_schedules(now=now)), 1)
        made = self.store.enqueue_due_schedules(now=now)
        self.assertEqual(len(made), 1)
        job = self.store.get_job(made[0])
        self.assertEqual((job["kind"], job["payload"]["url"]),
                         ("website-check", "https://example.com"))
        self.assertEqual(self.store.due_schedules(now=now), [])   # next run moved
        self.assertEqual(len(self.store.due_schedules(now=now + timedelta(minutes=5))), 1)
        self.store.set_schedule_enabled(row["id"], False)
        self.assertEqual(self.store.due_schedules(now=now + timedelta(days=1)), [])
        self.assertTrue(self.store.delete_schedule(row["id"]))
        with self.assertRaises(ValueError):
            self.store.create_schedule("Bad", "http://127.0.0.1/")

    # -------------------------------------------------------------- baselines
    def test_baseline_versions_keep_history_and_current_file(self):
        folder = self.root / "website-baselines" / "shop-home"
        folder.mkdir(parents=True)
        (folder / "desktop.png").write_bytes(b"old-baseline")     # pre-v3 file
        new = self.root / "new.png"; new.write_bytes(b"new-baseline")
        row = self.store.save_baseline_version("shop-home", "desktop", new, note="Redesign")
        self.assertEqual(row["version"], 2)                       # v1 = archived old
        self.assertEqual((folder / "desktop.png").read_bytes(), b"new-baseline")
        self.assertEqual((folder / "versions/desktop-v1.png").read_bytes(), b"old-baseline")
        back = self.store.approve_baseline_version("shop-home", "desktop", 1)
        self.assertEqual(back["version"], 1)
        self.assertEqual((folder / "desktop.png").read_bytes(), b"old-baseline")
        self.assertEqual(len(self.store.list_baseline_versions("shop-home")), 2)
        with self.assertRaises(ValueError):
            self.store.save_baseline_version("shop-home", "desktop", self.root / "nope.png")

    # ----------------------------------------------------------- backup/health
    def test_backup_restore_and_zip_slip(self):
        make_run(self.root, "check-1")
        self.store.sync_runs(self.root / "runs", self.root)
        (self.root / "logs").mkdir(); (self.root / "logs/x.jsonl").write_text("secret-ish")
        backup = pc.create_backup(self.root, self.root / "backup.zip")
        self.assertGreater(backup["files"], 2)
        names = zipfile.ZipFile(self.root / "backup.zip").namelist()
        self.assertIn("visual-qa.db", names)
        self.assertFalse(any(n.startswith("logs/") for n in names))
        target = self.root / "restored"
        pc.restore_backup(self.root / "backup.zip", target)
        self.assertTrue((target / "runs/check-1/result.json").exists())
        self.assertEqual(len(pc.Store(target / "visual-qa.db").list_runs()), 1)
        with self.assertRaises(ValueError):               # refuses to overwrite
            pc.restore_backup(self.root / "backup.zip", target)
        pc.restore_backup(self.root / "backup.zip", target, force=True)

        evil = self.root / "evil.zip"
        with zipfile.ZipFile(evil, "w") as archive:
            archive.writestr("../escape.txt", "x")
            archive.writestr("runs/ok.txt", "x")
        with self.assertRaises(ValueError):
            pc.restore_backup(evil, self.root / "victim")
        self.assertFalse((self.root / "escape.txt").exists())
        self.assertFalse((self.root / "victim").exists())  # nothing written at all

    def test_health_metrics_schema(self):
        self.assertEqual(self.store.schema_version(), pc.SCHEMA_VERSION)
        health = pc.health_data(self.store, pc.load_config(self.root, env={}))
        self.assertEqual((health["ok"], health["mode"]), (True, "local"))
        metrics = pc.metrics_data(self.store)
        self.assertEqual(metrics["runs"], 0)
        self.assertGreater(metrics["database_bytes"], 0)
        tables = {r[0] for r in sqlite3.connect(self.root / "visual-qa.db").execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"projects", "runs", "users", "sessions", "project_members",
                         "api_keys", "audit_log", "jobs", "schedules", "baselines",
                         "schema_meta"} <= tables)

    def test_thread_safety_smoke(self):
        def work(n):
            for i in range(10):
                self.store.enqueue_job("echo", {"n": n, "i": i})
                self.store.list_jobs(limit=5)
        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(self.store.list_jobs(limit=100)), 40)


if __name__ == "__main__":
    unittest.main()
