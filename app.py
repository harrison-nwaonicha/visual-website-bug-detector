"""Visual Website Bug Detector v3: simple local tool, company foundation.

Local mode is the default and stays easy: 127.0.0.1, no account, files in
this folder, double-click START-HERE.bat. The first screen is still just
"Check two screenshots".

Company mode (VISUAL_QA_MODE=company) adds accounts, project permissions,
API keys, an audit log, queued jobs, schedules, a dashboard and backups on
top of the same real checks. It is a tested foundation for one small
server, not a cloud platform: no paid hosting, no real devices, no
independent security review, no customers. See deploy/ARCHITECTURE.md.

Pixel comparison and plain maths, not AI. A person decides what is a bug.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from platform_core import (JobWorker, Store, create_backup, health_data,
                           load_config, log_event, metrics_data)
from qa_features import (SIZES, batch_check, capture_website, clean_text,
                         export_bug_report, find_browser, ignore_areas_from,
                         read_json, set_decision, slug, validate_public_url,
                         write_meta)
from visual_qa_detector import save_report, verdict
from website_checks import check_website, save_website_report

ROOT = Path(__file__).resolve().parent
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
COOKIE = "visual_qa_session"
CSRF_HEADER = "X-Visual-QA"
LOGIN_LIMIT, LOGIN_WINDOW = 8, 300  # failed logins per address+name / 5 min

CONFIG = STORE = DATA = RUNS = WATCH = CAPTURES = BASELINE_DIR = None
worker: JobWorker | None = None
watch_lock = threading.Lock()
watch_state = {"running": False, "baseline": "", "last": "Not watching yet.",
               "report": "", "count": 0, "project": ""}
watch_stop = threading.Event()
watch_thread: threading.Thread | None = None
_login_failures: dict[tuple, list[float]] = {}
_login_lock = threading.Lock()


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def log(event, **fields):
    """Structured JSON log. Never pass passwords, tokens or keys here."""
    try:
        log_event(CONFIG.log_path, event, **fields)
    except OSError:
        pass  # a full disk should fail the real work, not the log line


def configure(config=None):
    """Point the app at a config (env by default). Tests use a temp data dir."""
    global CONFIG, STORE, DATA, RUNS, WATCH, CAPTURES, BASELINE_DIR
    stop_worker()
    watch_stop.set()
    CONFIG = config or load_config(ROOT)
    DATA, RUNS, CAPTURES = CONFIG.data_dir, CONFIG.runs_dir, CONFIG.baselines_dir
    WATCH, BASELINE_DIR = DATA / "watch-folder", DATA / "baseline"
    for folder in (RUNS, CAPTURES, WATCH, BASELINE_DIR, CONFIG.log_path.parent):
        folder.mkdir(parents=True, exist_ok=True)
    STORE = Store(CONFIG.db_path, CAPTURES)
    synced = STORE.sync_runs(RUNS, DATA)  # old run folders join the database
    _login_failures.clear()
    log("app.configured", mode=CONFIG.mode, runs_seen=synced["seen"],
        runs_recorded=synced["recorded"])
    return CONFIG


def job_handlers():
    return {"website-check": run_website_check}


def start_worker():
    """Background jobs + due schedules. Only while this app is open."""
    global worker
    if worker is None or not worker.running:
        worker = JobWorker(STORE, job_handlers(), workers=CONFIG.workers).start()
        log("worker.started", workers=CONFIG.workers)
    return worker


def stop_worker():
    global worker
    if worker is not None:
        worker.stop()
        worker = None


# ------------------------------------------------------------------- helpers
def clean_name(name: str, fallback: str) -> str:
    name = Path(name or fallback).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-") or fallback
    if Path(name).suffix.lower() not in IMAGE_TYPES:
        name += ".png"
    return name


def save_upload(item: dict, folder: Path, fallback: str) -> Path:
    data = (item or {}).get("data", "")
    if "," in data:
        data = data.split(",", 1)[1]
    raw = base64.b64decode(data, validate=True)
    if not raw or len(raw) > CONFIG.max_upload_bytes:
        raise ValueError("Picture is empty or bigger than "
                         f"{CONFIG.max_upload_bytes // (1024 * 1024)} MB.")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / clean_name(item.get("name", ""), fallback)
    path.write_bytes(raw)
    return path


def max_request_bytes():
    # Pictures travel as base64 inside JSON, which is about a third bigger
    # than the picture. The per-picture cap is the config value; the whole
    # request may hold two capped pictures plus room, and no more.
    return CONFIG.max_upload_bytes * 3 + 1024 * 1024


def new_run(prefix: str) -> Path:
    folder = RUNS / f"{prefix}-{datetime.now():%Y%m%d-%H%M%S-%f}"
    folder.mkdir(parents=True)
    return folder


def settings(body):
    limit = body.get("max_change")
    return {
        "project": clean_text(body.get("project"), "My project"),
        "threshold": max(0, min(254, int(body.get("threshold", 30)))),
        "max_change": None if limit in (None, "") else float(limit),
        "ignore": ignore_areas_from(body.get("ignore_areas") or []),
        "align": bool(body.get("align")),
    }


def project_page(project, name):
    return slug(f"{slug(project)}-{slug(name, 'page')}", "page")


def actor(user):
    return user["username"] if user else "local"


def host_of(url):
    return urlparse(str(url or "")).hostname or ""


def record(folder):
    return STORE.record_run(folder, DATA)


def run_compare(before, after, folder, threshold, project="My project",
                name="Check", kind="check", ignore=None, max_change=None,
                extra=None, align=False):
    result, _report = save_report(before, after, folder, threshold, ignore,
                                  max_change, align=align)
    write_meta(folder, project, name, kind, extra)
    export_bug_report(folder)
    record(folder)
    log("run.compared", run=folder.name, kind=kind, project=project,
        change_percent=round(result.change_percent, 2), boxes=len(result.boxes))
    return {
        "ok": True, "id": folder.name, "verdict": verdict(result),
        "change_percent": round(result.change_percent, 2),
        "boxes": len(result.boxes),
        "status": "No limit" if result.passed is None else ("PASS" if result.passed else "FAIL"),
        "ssim": result.ssim, "phash_distance": result.phash_distance,
        "shift_x": result.shift_x, "shift_y": result.shift_y,
        "alignment_used": result.alignment_used,
        "report": f"/runs/{folder.name}/report.html",
    }


def run_website_check(payload, checker=None):
    """Job handler: one public page's HTML check, saved as a normal run.

    `checker` is injectable so tests never touch the public internet; the
    real checker (website_checks.check_website) refuses private addresses
    and its test-only private flag is never exposed here.
    """
    url = validate_public_url(payload.get("url"))
    project = clean_text(payload.get("project"), "My project")
    name = clean_text(payload.get("name"), "Website check")
    result = (checker or check_website)(url)
    folder = new_run("website-check")
    save_website_report(result, folder)
    write_meta(folder, project, name, "website-check", {"url": url})
    record(folder)
    log("run.website_checked", run=folder.name, project=project,
        host=host_of(url), score=result.get("score"), passed=result.get("passed"))
    return {"id": folder.name, "report": f"/runs/{folder.name}/report.html",
            "score": result.get("score"), "passed": result.get("passed"),
            "status": "PASS" if result.get("passed") else "FAIL",
            "url": url, "project": project, "name": name}


def watch_loop(baseline, options):
    seen = {p: (p.stat().st_mtime, p.stat().st_size) for p in WATCH.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_TYPES}
    while not watch_stop.wait(1.5):
        for path in sorted(WATCH.iterdir()):
            if not path.is_file() or path.suffix.lower() not in IMAGE_TYPES:
                continue
            try:
                stamp = (path.stat().st_mtime, path.stat().st_size)
                if seen.get(path) == stamp or stamp[1] == 0:
                    continue
                time.sleep(0.7)  # let Windows finish saving the screenshot
                if (path.stat().st_mtime, path.stat().st_size) != stamp:
                    continue
                seen[path] = stamp
                outcome = run_compare(baseline, path, new_run("watch"),
                                      options["threshold"], options["project"],
                                      path.stem, "watch", options["ignore"],
                                      options["max_change"], align=options["align"])
                with watch_lock:
                    watch_state.update(
                        last=f"{path.name}: {outcome['change_percent']}% changed, "
                             f"{outcome['boxes']} changed areas. {outcome['status']}.",
                        report=outcome["report"], count=watch_state["count"] + 1)
            except Exception as error:  # keep watching after one bad file
                with watch_lock:
                    watch_state["last"] = f"Could not check {path.name}: {error}"
    with watch_lock:
        watch_state["running"] = False


# ---------------------------------------------------------------- permissions
def is_admin(user):
    return CONFIG.mode == "local" or bool(user and user["role"] == "admin")


def can(user, project, write=False):
    return is_admin(user) or STORE.check_permission(user["id"], project, write)


def require(user, project, write=False):
    if not can(user, project, write):
        raise ApiError(403, f"You do not have {'editor' if write else 'viewer'} "
                            f"access to project '{project}'. Ask an admin.")


def require_admin(user, what="That"):
    if not is_admin(user):
        raise ApiError(403, f"{what} is admin only.")


def readable_projects(user):
    if is_admin(user):
        return None  # everything
    return {p["name"] for p in STORE.list_projects()
            if STORE.check_permission(user["id"], p["name"])}


def public_run(row):
    row = dict(row)
    row.pop("folder", None)  # server paths stay on the server
    return row


def visible_runs(user, search="", project="", status="", kind="", limit=200):
    allowed = readable_projects(user)
    rows = STORE.list_runs(search, project, status, kind,
                           limit=limit if allowed is None else 1000)
    if allowed is not None:
        rows = [r for r in rows if r["project"] in allowed][:limit]
    return [public_run(r) for r in rows]


def dashboard_for(user):
    if is_admin(user):
        data = STORE.dashboard()
        data["recent"] = [public_run(r) for r in data["recent"]]
        return data
    rows = visible_runs(user, limit=1000)  # only projects this person may read
    days = {}
    for row in rows:
        day = days.setdefault(str(row["created"])[:10],
                              {"day": str(row["created"])[:10], "runs": 0,
                               "passed": 0, "failed": 0})
        day["runs"] += 1
        day["passed"] += row["status"] == "PASS"
        day["failed"] += row["status"] == "FAIL"
    return {"totals": {"runs": len(rows),
                       "passed": sum(r["status"] == "PASS" for r in rows),
                       "failed": sum(r["status"] == "FAIL" for r in rows),
                       "no_limit": sum(r["status"] == "No limit" for r in rows),
                       "bugs": sum(r["decision"] == "bug" for r in rows),
                       "needs_look": sum(r["decision"] == "needs_look" for r in rows)},
            "projects": [{"name": name} for name in sorted(readable_projects(user))],
            "kinds": {}, "trends": [days[d] for d in sorted(days)][-14:],
            "jobs": {}, "recent": rows[:10]}


def job_visible(user, job):
    return is_admin(user) or can(user, (job.get("payload") or {}).get("project",
                                                                     "My project"))


def user_by_name(username):
    return next((u for u in STORE.list_users()
                 if u["username"].lower() == str(username or "").strip().lower()), None)


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Visual Website Bug Detector</title><style>
:root{--ink:#0a0c10;--panel:#131720;--panel2:#0e1118;--line:#262e3f;--text:#f2f5fa;
--muted:#9aa7bd;--cyan:#22d3ee;--green:#4ade80;--red:#f87171;--amber:#fbbf24}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{font-family:"Segoe UI",Arial,sans-serif;color:var(--text);margin:0;background:
radial-gradient(900px 420px at 85% -80px,rgba(34,211,238,.13),transparent 60%),
linear-gradient(rgba(255,255,255,.022) 1px,transparent 1px),
linear-gradient(90deg,rgba(255,255,255,.022) 1px,transparent 1px),var(--ink);
background-size:auto,44px 44px,44px 44px,auto}
main{max-width:1080px;margin:auto;padding:34px 18px 60px}
.eyebrow{font-family:Consolas,monospace;font-size:12px;letter-spacing:.18em;color:var(--green);font-weight:700}
h1{font-size:clamp(32px,5.4vw,54px);line-height:1.02;letter-spacing:-.025em;margin:10px 0 8px;max-width:760px}
h1 em{font-style:normal;color:var(--cyan)}h2{font-size:22px;letter-spacing:-.01em;margin:0 0 6px}
.sub{color:var(--muted);line-height:1.65;max-width:680px;margin:0}
.strip{display:flex;flex-wrap:wrap;gap:8px;margin:20px 0 4px}
.strip span{font-family:Consolas,monospace;font-size:11px;letter-spacing:.1em;color:var(--muted);
border:1px solid var(--line);border-radius:999px;padding:6px 11px;background:rgba(19,23,32,.8)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}
.card{background:linear-gradient(180deg,var(--panel),var(--panel2));border:1px solid var(--line);
border-radius:16px;padding:22px;margin-top:16px;box-shadow:0 18px 44px rgba(0,0,0,.28)}
.main-card{border-top:3px solid var(--cyan);padding:26px}
.kicker{font-family:Consolas,monospace;font-size:11px;letter-spacing:.18em;color:var(--cyan);margin-bottom:7px}
label{font-weight:700;display:block;margin:14px 0 7px;font-size:14px}
input,select,textarea{width:100%;padding:12px;background:#0a0d13;color:var(--text);
border:1px solid #323c52;border-radius:10px;font:inherit}
input:focus,select:focus,textarea:focus,button:focus-visible,summary:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
input[type=checkbox]{width:auto;accent-color:var(--cyan)}
button{background:var(--cyan);color:#04222b;border:0;border-radius:999px;padding:13px 20px;
font-weight:900;letter-spacing:.02em;cursor:pointer;margin:14px 8px 0 0}
button:hover{filter:brightness(1.1)}button.secondary{background:#242c3d;color:var(--text)}
button.small{padding:8px 13px;margin:6px 4px 0 0;font-size:13px;color:#04222b}
button.secondary.small{color:var(--text)}
.status{background:#0a0d13;border:1px solid var(--line);border-radius:12px;padding:14px;
min-height:24px;line-height:1.6;color:#d6deeb}
.live,.pass{color:var(--green);font-weight:900}.fail{color:var(--red);font-weight:900}.warn{color:var(--amber);font-weight:900}
iframe{width:100%;height:900px;border:1px solid var(--line);border-radius:14px;background:#10131a;display:none;margin-top:16px}
a{color:var(--cyan)}.small{font-size:14px;color:var(--muted);line-height:1.65}
details{margin-top:16px;background:rgba(10,13,19,.65);border:1px solid var(--line);border-radius:12px;padding:14px}
summary{font-weight:900;cursor:pointer}
table{width:100%;border-collapse:collapse;font-size:14px}
td,th{padding:9px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-family:Consolas,monospace;font-size:11px;letter-spacing:.1em;color:var(--muted)}
.scroll{overflow-x:auto}.note{min-width:150px;padding:8px}.decision{min-width:140px;padding:8px}
.totals{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;margin:14px 0}
.total{border:1px solid var(--line);border-radius:12px;padding:14px;background:#0a0d13}
.total b{display:block;font-size:30px;letter-spacing:-.03em}
.total span{font-family:Consolas,monospace;font-size:10px;letter-spacing:.14em;color:var(--muted)}
.hidden{display:none!important}.mono{font-family:Consolas,monospace;word-break:break-all}
.section{margin:42px 0 0;font-size:28px;letter-spacing:-.02em}
@media(max-width:560px){main{padding:22px 12px 44px}.card,.main-card{padding:17px}
button{width:100%;margin-right:0}button.small{width:auto}iframe{height:680px}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}*{transition:none!important;animation:none!important}}
</style></head><body><main>
<div class="eyebrow">● REAL TOOL · TEST LAB · V3</div>
<h1>Visual Website <em>Bug Detector</em></h1>
<p class="sub">Python checks every pixel and boxes what changed. Pixel comparison and plain maths, not AI. A person still decides if a change is a bug.</p>
<div class="strip"><span id="modeStrip">LOCAL · THIS COMPUTER</span><span>NO UPLOAD IN LOCAL MODE</span><span>REPORTS YOU CAN SEND</span></div>

<section class="card hidden" id="loginCard"><div class="kicker">COMPANY MODE</div><h2>Log in</h2>
<p class="small" id="loginNote">This copy needs an account.</p>
<div class="grid"><div><label>Username</label><input id="loginUser" autocomplete="username"></div>
<div><label>Password</label><input id="loginPass" type="password" autocomplete="current-password"></div></div>
<button id="loginBtn">LOG IN</button><p id="loginStatus" class="status">Accounts are made by an admin. There is no sign-up page.</p></section>

<div id="appSections">
<section class="card main-card"><div class="kicker">START HERE</div><h2>Check two screenshots</h2>
<div class="grid"><div><label>Project name</label><input id="project" value="My project"></div>
<div><label>Check name</label><input id="checkName" value="Home page"></div></div>
<div class="grid"><div><label>Before screenshot</label><input id="before" type="file" accept="image/*"></div>
<div><label>After screenshot</label><input id="after" type="file" accept="image/*"></div></div>
<details><summary>Check settings: pass/fail, align and ignore areas</summary>
<label>Ignore tiny colour noise: <span id="thresholdValue">30</span></label>
<input id="threshold" type="range" min="0" max="100" value="30">
<label><input id="useLimit" type="checkbox" checked> Pass if this much or less changed (%)</label>
<input id="maxChange" type="number" min="0" max="100" step="0.1" value="1">
<label><input id="align" type="checkbox"> Align first: correct one small whole-page shift</label>
<p class="small">Use align only if the page may have scrolled a few pixels (up to 16 each way). The shift found is written in the report. It cannot fix a moved button, and it is off unless you tick it.</p>
<label>Ignore areas: dates, adverts, moving banners</label>
<p class="small">One area on each line: <b>x,y,width,height:Name</b>. Example: <b>0,0,1366,90:Top banner</b>. X is from the left, Y is from the top. Blue areas are skipped.</p>
<textarea id="ignoreAreas" rows="3" placeholder="0,0,1366,90:Top banner"></textarea>
<button class="secondary small" id="ignoreTop">IGNORE TOP 90 PIXELS</button>
</details>
<button id="run">RUN THE CHECK</button><p id="status" class="status">Choose before and after.</p></section>

<iframe id="report" title="Bug detector report"></iframe>

<h2 class="section">More tools</h2>
<section class="card"><div class="kicker">PUBLIC PAGES</div><h2>Website capture</h2>
<p class="small" id="browserStatus">Checking for Edge or Chrome already on this computer...</p>
<p class="small">Public pages only. No login and no clicking. Normal sizes are the top screen. A <b>long</b> size is a tall 4,000-pixel browser window, not true full-page stitching: lazy pictures may not load and sticky bars can look odd. Window size only, not a real phone or tablet.</p>
<label>Public website address</label><input id="url" placeholder="https://example.com">
<div class="grid"><div><label>Page name</label><input id="pageName" value="Home page"></div>
<div><label>Size</label><select id="size"><option value="desktop">Desktop 1366 × 768</option>
<option value="phone">Phone 390 × 844</option><option value="tablet">Tablet 820 × 1180</option>
<option value="long-desktop">Long desktop 1366 × 4000</option><option value="long-phone">Long phone 390 × 4000</option>
<option value="both">Desktop and phone</option>
<option value="matrix">All four: desktop, phone, tablet, long</option></select></div></div>
<button id="saveBaseline">1. SAVE BASELINE</button><button id="checkWebsite" class="secondary">2. CAPTURE AGAIN AND CHECK</button>
<p id="captureStatus" class="status">Use the project name and check settings above. Every baseline version is kept.</p>
<details><summary>Baseline versions and approve</summary>
<p class="small">Nothing is overwritten. Approve the latest captured check as the new good baseline, or look at the versions kept for this project and page. Use one size above, not “all four”.</p>
<button class="secondary small" id="approveLatest">APPROVE LATEST CAPTURE AS BASELINE</button>
<button class="secondary small" id="listBaselines">SHOW VERSIONS</button>
<p id="baselineStatus" class="status">No versions shown yet.</p></details></section>

<section class="card"><div class="kicker">HTML AS SERVED</div><h2>Website QA check</h2>
<p class="small">One public page: title, meta, headings, image alt text, form labels, basic security headers, known page weight and at most 20 links. JavaScript is not run and no login is used, so this is not a Google, accessibility or security audit. It runs as a background job.</p>
<label>Public website address</label><input id="wqUrl" placeholder="https://example.com">
<label>Check name</label><input id="wqName" value="Website check">
<button id="runWebsiteQa">QUEUE WEBSITE CHECK</button>
<p id="wqStatus" class="status">The score is just these checks counted. A person decides what matters.</p></section>

<section class="card"><div class="kicker">ALL YOUR RUNS</div><h2>Dashboard</h2>
<div class="totals" id="totals"></div><div id="trend"></div>
<button id="refreshDash" class="secondary small">REFRESH DASHBOARD</button></section>

<section class="card"><h2>History</h2>
<p class="small">Every saved run. Search it, choose your tester decision, add a note, then open the report. Website checks show a score out of 100, never a made-up percent changed.</p>
<div class="grid"><div><label>Search</label><input id="hSearch" placeholder="Project, check or address"></div>
<div><label>Result</label><select id="hStatus"><option value="">All results</option><option>PASS</option><option>FAIL</option><option>No limit</option></select></div>
<div><label>Type</label><select id="hKind"><option value="">All types</option><option value="check">Two screenshots</option>
<option value="website">Website capture</option><option value="website-check">Website QA check</option>
<option value="batch">Batch</option><option value="watch">Watch</option></select></div></div>
<button id="refreshHistory" class="secondary small">SEARCH HISTORY</button>
<div class="scroll"><table><thead><tr><th>Date</th><th>Project / check</th><th>Evidence</th><th>Result</th>
<th>Tester decision</th><th>Note</th><th>Open</th></tr></thead><tbody id="history"></tbody></table></div></section>

<section class="card"><h2>Active watch mode</h2>
<p class="small">Choose one good baseline screenshot. Start watching. Then save or drop new screenshots into the <b>watch-folder</b>. Every new screenshot is checked automatically.</p>
<label>Baseline screenshot</label><input id="baseline" type="file" accept="image/*">
<button id="startWatch">START WATCHING</button><button id="stopWatch" class="secondary">STOP</button>
<button id="openFolder" class="secondary">OPEN WATCH FOLDER</button>
<p id="watchStatus" class="status">Not watching yet.</p></section>

<section class="card"><h2>Batch check: many pages</h2>
<p class="small">Choose the good screenshots, then the new screenshots. Files with the same name are paired, like <b>home.png</b> with <b>home.png</b>. Up to 30 pairs.</p>
<div class="grid"><div><label>Baseline screenshots</label><input id="batchBefore" type="file" accept="image/*" multiple></div>
<div><label>Current screenshots</label><input id="batchAfter" type="file" accept="image/*" multiple></div></div>
<button id="runBatch">RUN BATCH CHECK</button><p id="batchStatus" class="status">Same names in both groups.</p></section>

<section class="card"><div class="kicker">WHILE THE APP IS OPEN</div><h2>Schedules and jobs</h2>
<p class="small">A schedule repeats a website QA check. <b>It only runs while this app is open.</b> Laptop off means no check. The first one runs soon after you save it.</p>
<label>Public website address</label><input id="sUrl" placeholder="https://example.com">
<div class="grid"><div><label>Schedule name</label><input id="sName" value="Daily website check"></div>
<div><label>Every how many minutes?</label><input id="sMinutes" type="number" min="5" value="1440"></div></div>
<button id="addSchedule">SAVE SCHEDULE</button><button id="refreshJobs" class="secondary">REFRESH JOBS</button>
<p id="scheduleStatus" class="status">1440 minutes is once a day. Minimum 5, to stay polite to other sites.</p>
<div class="scroll"><table><thead><tr><th>Schedule</th><th>Next run</th><th></th></tr></thead><tbody id="schedules"></tbody></table></div>
<h2 style="margin-top:22px">Background jobs</h2>
<div class="scroll"><table><thead><tr><th>Job</th><th>Status</th><th>Tries</th><th>Result</th></tr></thead><tbody id="jobs"></tbody></table></div></section>

<section class="card"><div class="kicker">KEEP IT SAFE</div><h2>Backup</h2>
<p class="small">One zip with the database, runs and baselines. Logs are left out. The database holds password hashes, never plain passwords, so still keep the zip private.</p>
<button id="backupBtn" class="secondary">MAKE BACKUP ZIP</button>
<p id="backupStatus" class="status">Saved on this computer, in the data folder.</p></section>

<section class="card hidden" id="accountCard"><div class="kicker">COMPANY MODE</div><h2>Account and admin</h2>
<p class="small" id="whoami"></p><button id="logoutBtn" class="secondary small">LOG OUT</button>
<details><summary>My API keys, for CI</summary>
<p class="small">A key is shown once. Only its hash is stored, so a lost key is revoked and replaced. Never put a key in GitHub.</p>
<label>Key name</label><input id="keyName" value="CI">
<button id="makeKey" class="secondary small">MAKE API KEY</button>
<p id="keyStatus" class="status">No new key.</p><div id="keys" class="small"></div></details>
<div id="adminOnly" class="hidden">
<details><summary>People and project access (admin)</summary>
<div class="grid"><div><label>New username</label><input id="newUser"></div>
<div><label>Password, 8+ characters</label><input id="newPass" type="password"></div>
<div><label>Role</label><select id="newRole"><option>viewer</option><option>editor</option><option>admin</option></select></div></div>
<button id="addUser" class="secondary small">CREATE USER</button>
<div class="grid"><div><label>Username to grant</label><input id="grantUser"></div>
<div><label>Project</label><input id="grantProject" value="My project"></div>
<div><label>Project role</label><select id="grantRole"><option>viewer</option><option>editor</option></select></div></div>
<button id="grantBtn" class="secondary small">GRANT ACCESS</button>
<p class="small">Admin sees everything. Anyone else needs a grant for each project: viewer reads, editor reads and writes.</p>
<p id="adminStatus" class="status">No change yet.</p><div id="users" class="small"></div></details>
<details><summary>Audit log (admin)</summary><button id="loadAudit" class="secondary small">SHOW AUDIT LOG</button>
<div class="scroll"><table><thead><tr><th>When</th><th>Who</th><th>What</th><th>Detail</th></tr></thead>
<tbody id="audit"></tbody></table></div></details></div></section>

<p class="small">Best test: same page, same browser size, same zoom, scrolled to the same place. A box means pixels changed, not proof of a bug.</p>
</div>
</main><script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let ready=false,me=null;
$('threshold').oninput=()=>$('thresholdValue').textContent=$('threshold').value;
$('ignoreTop').onclick=()=>{const line='0,0,9999,90:Top banner';
$('ignoreAreas').value=($('ignoreAreas').value.trim()+'\n'+line).trim()};
function options(){return {project:$('project').value,threshold:+$('threshold').value,
max_change:$('useLimit').checked?+$('maxChange').value:null,align:$('align').checked,
ignore_areas:$('ignoreAreas').value.split('\n').map(x=>x.trim()).filter(Boolean)}}
function readOne(f){return new Promise((resolve,reject)=>{const r=new FileReader();
r.onload=()=>resolve({name:f.name,data:r.result});r.onerror=reject;r.readAsDataURL(f)})}
function readFile(input){if(!input.files[0])return Promise.reject(Error('Choose a picture first.'));return readOne(input.files[0])}
async function readMany(input){if(!input.files.length)throw Error('Choose screenshots in both groups.');
return Promise.all([...input.files].map(readOne))}
async function api(url,opts={}){const r=await fetch(url,{...opts,headers:{'Content-Type':'application/json','X-Visual-QA':'1',...(opts.headers||{})}});
let j={};try{j=await r.json()}catch(e){}
if(!r.ok){const e=Error(j.error||'Something went wrong');e.status=r.status;e.body=j;throw e}return j}
const post=(url,body={})=>api(url,{method:'POST',body:JSON.stringify(body)});
function show(report){$('report').src=report;$('report').style.display='block';
$('report').scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'})}
function resultLine(j){return `<b class="${j.status==='FAIL'?'fail':'pass'}">${esc(j.status)}</b> · <b>${j.change_percent}% changed · ${j.boxes} changed areas.</b> ${esc(j.verdict)}${j.ssim!=null?` SSIM ${Number(j.ssim).toFixed(4)} · pHash ${j.phash_distance}/64.`:''}${j.alignment_used?` Shift corrected: ${j.shift_x}px right, ${j.shift_y}px down.`:''} <a href="${j.report}" target="_blank">Full report</a>`}
$('run').onclick=async()=>{try{$('status').textContent='Python is checking every pixel...';
const j=await post('/api/compare',{...options(),name:$('checkName').value,
before:await readFile($('before')),after:await readFile($('after'))});
$('status').innerHTML=resultLine(j);show(j.report);loadHistory();loadDash()}catch(e){$('status').textContent=e.message}};
async function capture(action){try{$('captureStatus').textContent='Browser is taking the screenshot. This can take a little while...';
const j=await post('/api/capture/'+action,{...options(),url:$('url').value,name:$('pageName').value,size:$('size').value});
if(action==='baseline'){$('captureStatus').innerHTML=`<b>Baseline saved:</b> ${esc(j.saved.map(s=>s.size+' v'+s.version).join(', '))}. Come back later and press 2.`}
else{$('captureStatus').innerHTML=j.results.map(r=>`<b>${esc(r.size)}:</b> ${resultLine(r)}`).join('<br>');
show(j.results[0].report);loadHistory();loadDash()}}catch(e){$('captureStatus').textContent=e.message}}
$('saveBaseline').onclick=()=>capture('baseline');$('checkWebsite').onclick=()=>capture('check');
$('approveLatest').onclick=async()=>{try{const j=await post('/api/baseline/approve',
{project:$('project').value,name:$('pageName').value,size:$('size').value});
$('baselineStatus').textContent=`Approved. ${j.size} baseline is now version ${j.version}. Old versions are kept.`}
catch(e){$('baselineStatus').textContent=e.message}};
$('listBaselines').onclick=async()=>{try{const q=new URLSearchParams({project:$('project').value,name:$('pageName').value});
const rows=await api('/api/baselines?'+q);
$('baselineStatus').innerHTML=rows.length?rows.map(r=>`${esc(r.size)} v${r.version} · ${esc(r.created.replace('T',' '))} ${esc(r.note||'')}`).join('<br>'):'No baseline versions for this project and page yet.'}
catch(e){$('baselineStatus').textContent=e.message}};
$('runWebsiteQa').onclick=async()=>{try{const j=await post('/api/website-check',
{project:$('project').value,url:$('wqUrl').value,name:$('wqName').value});
$('wqStatus').textContent=`Job ${j.job_id} queued. Checking one public page...`;pollJob(j.job_id)}
catch(e){$('wqStatus').textContent=e.message}};
async function pollJob(id,tries=0){try{const j=await api('/api/jobs/'+id);
if(j.status==='done'){$('wqStatus').innerHTML=`<b class="${j.result.status==='FAIL'?'fail':'pass'}">${esc(j.result.status)}</b> · <b>Score ${j.result.score}/100.</b> <a href="${j.result.report}" target="_blank">Full report</a>`;
show(j.result.report);loadHistory();loadDash();loadJobs();return}
if(j.status==='failed'){$('wqStatus').textContent='Job failed: '+(j.error||'unknown error');loadJobs();return}
$('wqStatus').textContent=`Job ${id}: ${j.status}, try ${j.attempts} of ${j.max_attempts}...`;
if(tries<90)setTimeout(()=>pollJob(id,tries+1),1000);
else $('wqStatus').textContent='Still running. Press REFRESH JOBS below.'}
catch(e){$('wqStatus').textContent=e.message}}
async function loadDash(){try{const d=await api('/api/dashboard'),t=d.totals;
$('totals').innerHTML=[[t.runs,'RUNS'],[t.passed,'PASS'],[t.failed,'FAIL'],[t.bugs,'BUGS MARKED'],[t.needs_look,'NEEDS A LOOK']]
.map(x=>`<div class="total"><b>${x[0]}</b><span>${x[1]}</span></div>`).join('');
const rows=d.trends||[];if(!rows.length){$('trend').innerHTML='<p class="small">No runs yet. Your first check starts the chart.</p>';return}
const max=Math.max(...rows.map(r=>r.runs),1),w=Math.max(320,rows.length*52),bw=Math.min(34,(w-20)/rows.length-8);
$('trend').innerHTML=`<div class="scroll"><svg width="${w}" height="150" role="img" aria-label="Runs per day chart">`+
rows.map((r,i)=>{const h=Math.round(92*r.runs/max),x=12+i*((w-20)/rows.length);
return `<rect x="${x}" y="${108-h}" width="${bw}" height="${h}" rx="4" fill="${r.failed?'#f87171':'#22d3ee'}"><title>${esc(r.day)}: ${r.runs} runs, ${r.passed} pass, ${r.failed} fail</title></rect>
<text x="${x+bw/2}" y="126" fill="#9aa7bd" font-size="10" text-anchor="middle">${esc(r.day.slice(5))}</text>
<text x="${x+bw/2}" y="${100-h}" fill="#f2f5fa" font-size="11" text-anchor="middle">${r.runs}</text>`}).join('')+
'</svg></div><p class="small">Runs per day, last 14 days. Red means at least one fail that day.</p>'}catch(e){}}
async function loadHistory(){try{const q=new URLSearchParams({search:$('hSearch').value,status:$('hStatus').value,kind:$('hKind').value});
const rows=await api('/api/history?'+q);
$('history').innerHTML=rows.length?rows.map(r=>{const web=r.score!=null;
return `<tr><td>${esc(String(r.created).replace('T',' ').slice(0,16))}</td>
<td><b>${esc(r.project)}</b><br>${esc(r.name)}<br><span class="small">${esc(r.kind)}</span></td>
<td>${web?`<b>${r.score}/100</b><br>website score`:`${r.change_percent}%<br>${r.boxes} areas`}</td>
<td class="${r.status==='FAIL'?'fail':r.status==='PASS'?'pass':''}">${esc(r.status)}</td>
<td><select class="decision" id="d-${esc(r.id)}">
${[['bug','Bug'],['normal','Normal change'],['needs_look','Needs a look']].map(x=>`<option value="${x[0]}" ${r.decision===x[0]?'selected':''}>${x[1]}</option>`).join('')}</select></td>
<td><input class="note" id="n-${esc(r.id)}" value="${esc(r.note)}" placeholder="Tester note">
<button class="small" onclick="saveDecision('${esc(r.id)}')">SAVE</button></td>
<td><a href="${r.report}" target="_blank">Report</a><br><a href="/runs/${esc(r.id)}/${web?'website-report':'bug-report'}.md" target="_blank">Bug report</a><br>
<a href="/runs/${esc(r.id)}/${web?'website-report':'bug-report'}.csv">CSV</a> · <a href="/runs/${esc(r.id)}/junit.xml">JUnit</a></td></tr>`}).join(''):'<tr><td colspan="7">No runs match.</td></tr>'}catch(e){}}
window.saveDecision=async id=>{try{await post('/api/decision',{id,decision:$('d-'+id).value,note:$('n-'+id).value});loadHistory();loadDash()}catch(e){alert(e.message)}};
$('refreshHistory').onclick=loadHistory;$('refreshDash').onclick=loadDash;
$('startWatch').onclick=async()=>{try{const j=await post('/api/watch/start',{...options(),baseline:await readFile($('baseline'))});
$('watchStatus').textContent=j.last}catch(e){$('watchStatus').textContent=e.message}};
$('stopWatch').onclick=async()=>{try{const j=await post('/api/watch/stop');$('watchStatus').textContent=j.last}catch(e){$('watchStatus').textContent=e.message}};
$('openFolder').onclick=()=>post('/api/watch/open').catch(e=>$('watchStatus').textContent=e.message);
$('runBatch').onclick=async()=>{try{$('batchStatus').textContent='Python is checking every pair...';
const j=await post('/api/batch',{...options(),baseline:await readMany($('batchBefore')),current:await readMany($('batchAfter'))});
$('batchStatus').innerHTML=`<b>${j.checked} pages · ${j.passed} pass · ${j.failed} fail.</b> <a href="${j.summary}" target="_blank">Open summary</a>`;
show(j.summary);loadHistory();loadDash()}catch(e){$('batchStatus').textContent=e.message}};
async function loadJobs(){try{const [schedules,jobs]=await Promise.all([api('/api/schedules'),api('/api/jobs')]);
$('schedules').innerHTML=schedules.length?schedules.map(s=>`<tr><td><b>${esc(s.name)}</b><br><span class="small">${esc(s.project)} · ${esc(s.url)} · every ${s.interval_minutes} min</span></td>
<td>${esc(String(s.next_run).replace('T',' '))}</td><td><button class="small secondary" onclick="deleteSchedule(${s.id})">DELETE</button></td></tr>`).join(''):'<tr><td colspan="3">No schedules.</td></tr>';
$('jobs').innerHTML=jobs.length?jobs.slice(0,20).map(j=>`<tr><td>#${j.id} ${esc(j.kind)}<br><span class="small">${esc(j.payload.project||'')} ${esc(j.payload.url||'')}</span></td>
<td class="${j.status==='failed'?'fail':j.status==='done'?'pass':'warn'}">${esc(j.status)}</td><td>${j.attempts}/${j.max_attempts}</td>
<td>${j.result&&j.result.report?`<a href="${j.result.report}" target="_blank">Report</a> ${j.result.score!=null?'· '+j.result.score+'/100':''}`:esc(j.error||'')}</td></tr>`).join(''):'<tr><td colspan="4">No jobs yet.</td></tr>'}catch(e){}}
window.deleteSchedule=async id=>{try{await api('/api/schedules/'+id,{method:'DELETE'});loadJobs()}catch(e){$('scheduleStatus').textContent=e.message}};
$('addSchedule').onclick=async()=>{try{const j=await post('/api/schedules',{project:$('project').value,
url:$('sUrl').value,name:$('sName').value,interval_minutes:+$('sMinutes').value});
$('scheduleStatus').textContent=`Saved. Next run ${String(j.next_run).replace('T',' ')}, while the app is open.`;loadJobs()}
catch(e){$('scheduleStatus').textContent=e.message}};
$('refreshJobs').onclick=loadJobs;
$('backupBtn').onclick=async()=>{try{$('backupStatus').textContent='Making the zip...';const j=await post('/api/backup');
$('backupStatus').innerHTML=`<b>Backup made:</b> <span class="mono">${esc(j.path)}</span><br>${j.files} files · ${Math.round(j.bytes/1024)} KB. Keep it private.`}
catch(e){$('backupStatus').textContent=e.message}};
async function loadKeys(){try{const rows=await api('/api/api-keys');
$('keys').innerHTML=rows.length?rows.map(k=>`${esc(k.name)} · <span class="mono">${esc(k.prefix)}…</span> ${k.revoked?'· revoked':`<button class="small secondary" onclick="revokeKey(${k.id})">REVOKE</button>`}`).join('<br>'):'No API keys.'}catch(e){}}
window.revokeKey=async id=>{await post('/api/api-keys/revoke',{id});loadKeys()};
$('makeKey').onclick=async()=>{try{const j=await post('/api/api-keys',{name:$('keyName').value});
$('keyStatus').innerHTML=`Copy it now, it is shown once:<br><span class="mono">${esc(j.key)}</span>`;loadKeys()}
catch(e){$('keyStatus').textContent=e.message}};
async function loadUsers(){try{const rows=await api('/api/users');
$('users').innerHTML=rows.map(u=>`<b>${esc(u.username)}</b> · ${esc(u.role)}`).join('<br>')}catch(e){}}
$('addUser').onclick=async()=>{try{const j=await post('/api/users',{username:$('newUser').value,password:$('newPass').value,role:$('newRole').value});
$('newPass').value='';$('adminStatus').textContent=`Created ${j.username} (${j.role}). Grant a project next, unless they are admin.`;loadUsers()}
catch(e){$('adminStatus').textContent=e.message}};
$('grantBtn').onclick=async()=>{try{const j=await post('/api/users/grant',{username:$('grantUser').value,project:$('grantProject').value,role:$('grantRole').value});
$('adminStatus').textContent=`Granted ${j.role} on ${j.project}.`}catch(e){$('adminStatus').textContent=e.message}};
$('loadAudit').onclick=async()=>{try{const rows=await api('/api/audit');
$('audit').innerHTML=rows.map(r=>`<tr><td>${esc(String(r.created).replace('T',' '))}</td><td>${esc(r.actor)}</td><td>${esc(r.action)}</td><td>${esc(r.detail)}</td></tr>`).join('')}
catch(e){$('adminStatus').textContent=e.message}};
$('logoutBtn').onclick=async()=>{await post('/api/auth/logout');location.reload()};
$('loginBtn').onclick=async()=>{try{await post('/api/auth/login',{username:$('loginUser').value,password:$('loginPass').value});location.reload()}
catch(e){$('loginStatus').textContent=e.message}};
let lastReport='';
setInterval(async()=>{if(!ready)return;try{const j=await api('/api/watch');
$('watchStatus').innerHTML=(j.running?'<span class="live">● WATCHING</span> ':'')+esc(j.last)+(j.report?` <a href="${j.report}" target="_blank">Latest report</a>`:'');
if(j.report&&j.report!==lastReport){lastReport=j.report;show(j.report);loadHistory();loadDash()}}catch(e){}},2000);
(async()=>{try{me=await api('/api/auth/me')}catch(e){
if(e.status===401){$('loginCard').classList.remove('hidden');$('appSections').classList.add('hidden');
$('modeStrip').textContent='COMPANY MODE · LOGIN NEEDED';
if(e.body&&e.body.has_users===false)$('loginNote').textContent=e.body.error;
$('loginStatus').textContent=(e.body&&e.body.has_users===false)?'No web sign-up, on purpose. The first admin is made on the server.':'Accounts are made by an admin. There is no sign-up page.';
return}me={mode:'local',user:null}}
ready=true;
if(me.mode==='company'){$('modeStrip').textContent='COMPANY MODE · '+me.user.username.toUpperCase()+' · '+me.user.role.toUpperCase();
$('accountCard').classList.remove('hidden');
$('whoami').textContent=`Logged in as ${me.user.username} (${me.user.role}).`;
if(me.user.role==='admin'){$('adminOnly').classList.remove('hidden');loadUsers()}loadKeys()}
loadHistory();loadDash();loadJobs();
api('/api/browser').then(j=>{$('browserStatus').textContent=j.found?
'Ready: '+j.name+' was found on this computer. Nothing will be installed.':
'No Edge or Chrome was found. Capture cannot run and nothing will be installed. Screenshot checks still work.'}).catch(()=>{});
})();
</script></body></html>"""



NO_USERS = ("No accounts yet. On the server, create the first admin with: "
            "python qa_cli.py create-user YOURNAME --role admin "
            "(there is no web sign-up, on purpose).")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # structured logs only; request lines can hold private queries

    # -------------------------------------------------------------- plumbing
    def send_bytes(self, data: bytes, kind: str, status: int = 200, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, data, status: int = 200, headers=None):
        self.send_bytes(json.dumps(data).encode(), "application/json", status, headers)

    def cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and value:
                return value
        return ""

    def current_user(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return STORE.verify_api_key(auth[7:].strip()), "api_key"
        token = self.cookie_token()
        return (STORE.verify_session(token), "cookie") if token else (None, None)

    def authenticate(self):
        """Local: no account. Company: session cookie or Bearer API key,
        and cookie writes must carry the CSRF header a plain cross-site
        form cannot send."""
        if CONFIG.mode == "local":
            return None
        user, via = self.current_user()
        if not user:
            has_users = bool(STORE.list_users())
            raise ApiError(401, "Log in first." if has_users else NO_USERS,
                           mode="company", has_users=has_users)
        if self.command != "GET" and via == "cookie" \
                and self.headers.get(CSRF_HEADER) != "1":
            raise ApiError(403, f"Missing {CSRF_HEADER} header (CSRF check).")
        return user

    def body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > max_request_bytes():
            raise ApiError(413, "That request is too big. Each picture may be "
                                f"{CONFIG.max_upload_bytes // (1024 * 1024)} MB; "
                                "base64 in JSON makes it about a third bigger "
                                "on the wire.")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise ApiError(400, "That was not valid JSON.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "Send a JSON object.")
        return data

    def secure_cookie(self):
        return ((self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
                or os.environ.get("VISUAL_QA_COOKIE_SECURE") == "1")

    def session_cookie(self, token, max_age):
        cookie = (f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; "
                  f"Max-Age={max_age}")
        return cookie + ("; Secure" if self.secure_cookie() else "")

    def dispatch(self, work):
        try:
            work()
        except ApiError as error:
            self.send_json({"error": error.message, **error.extra}, error.status)
        except (ValueError, RuntimeError, KeyError, TypeError) as error:
            message = (f"Missing field: {error.args[0]}" if isinstance(error, KeyError)
                       else str(error))
            self.send_json({"error": message}, 400)
        except BrokenPipeError:
            pass
        except Exception as error:  # plain message, no stack, no secrets
            log("app.error", kind=type(error).__name__, path=urlparse(self.path).path)
            self.send_json({"error": f"Something went wrong: {type(error).__name__}"}, 500)

    def do_GET(self):
        self.dispatch(self.get)

    def do_POST(self):
        self.dispatch(self.post)

    def do_DELETE(self):
        self.dispatch(self.delete)

    # ------------------------------------------------------------------- GET
    def get(self):
        parsed = urlparse(self.path)
        path, query = unquote(parsed.path), {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if path == "/":
            return self.send_bytes(PAGE.encode(), "text/html; charset=utf-8")
        if path == "/health":  # public on purpose: is it answering at all
            data = health_data(STORE, CONFIG)
            return self.send_json(data, 200 if data["ok"] else 503)
        user = self.authenticate()
        if path == "/metrics":
            require_admin(user, "Metrics")
            return self.send_json(metrics_data(STORE))
        if path == "/api/auth/me":
            return self.send_json({"mode": CONFIG.mode, "user": user,
                                   "local": CONFIG.mode == "local"})
        if path == "/api/status":
            browser = find_browser()
            return self.send_json({
                "mode": CONFIG.mode, "user": user, "version": "3",
                "worker_running": bool(worker and worker.running),
                "schedules": "Schedules only run while this app is open.",
                "browser": browser.name if browser else "",
                "sizes": {k: list(v) for k, v in SIZES.items()},
                "max_upload_mb": CONFIG.max_upload_bytes // (1024 * 1024)})
        if path == "/api/dashboard":
            return self.send_json(dashboard_for(user))
        if path == "/api/history":
            return self.send_json(visible_runs(
                user, query.get("search", ""), query.get("project", ""),
                query.get("status", ""), query.get("kind", ""),
                max(1, min(int(query.get("limit", 200)), 1000))))
        if path == "/api/browser":
            browser = find_browser()
            return self.send_json({"found": bool(browser),
                                   "name": browser.name if browser else ""})
        if path == "/api/watch":
            with watch_lock:
                return self.send_json(dict(watch_state))
        if path == "/api/jobs":
            jobs = [j for j in STORE.list_jobs(query.get("status", ""), 200)
                    if job_visible(user, j)]
            return self.send_json(jobs[:100])
        if path.startswith("/api/jobs/") or (path == "/api/job" and query.get("id")):
            job = STORE.get_job(int(path.rsplit("/", 1)[1] if path.startswith("/api/jobs/")
                                    else query["id"]))
            if not job:
                raise ApiError(404, "That job was not found.")
            if not job_visible(user, job):
                raise ApiError(403, "That job is in a project you cannot read.")
            return self.send_json(job)
        if path == "/api/schedules":
            return self.send_json([s for s in STORE.list_schedules()
                                   if can(user, s["project"])])
        if path == "/api/baselines":
            project = clean_text(query.get("project"), "My project")
            require(user, project)
            rows = STORE.list_baseline_versions(
                project_page(project, clean_text(query.get("name"), "Home page")),
                query.get("size") or None)
            return self.send_json([{k: v for k, v in r.items() if k != "path"}
                                   for r in rows])
        if path == "/api/users":
            require_admin(user, "The user list")
            return self.send_json(STORE.list_users())
        if path == "/api/api-keys":
            if CONFIG.mode == "local":
                return self.send_json([])
            owner = int(query.get("user_id", user["id"]))
            if owner != user["id"]:
                require_admin(user, "Another person's API keys")
            return self.send_json(STORE.list_api_keys(owner))
        if path == "/api/audit":
            require_admin(user, "The audit log")
            return self.send_json(STORE.list_audit(
                max(1, min(int(query.get("limit", 100)), 1000))))
        if path.startswith(("/runs/", "/website-baselines/")):
            return self.static(user, path)
        raise ApiError(404, "Not found")

    def static(self, user, path):
        base = RUNS if path.startswith("/runs/") else CAPTURES
        target = (DATA / path.lstrip("/")).resolve()
        if base.resolve() not in target.parents or not target.is_file():
            raise ApiError(404, "Not found")
        if not is_admin(user):
            folder = base / path.split("/")[2]
            project = ""
            if base is RUNS:
                run = STORE.get_run(folder.name)
                project = (run or {}).get("project") or \
                    read_json(folder / "meta.json").get("project") or \
                    read_json(folder / "summary.json").get("project", "")
            else:
                project = read_json(folder / "page.json").get("project", "")
            if not project or not can(user, project):
                raise ApiError(403, "That file is in a project you cannot read.")
        kind = mimetypes.guess_type(target)[0] or "application/octet-stream"
        if target.suffix in (".md", ".txt"):
            kind = "text/plain; charset=utf-8"
        return self.send_bytes(target.read_bytes(), kind)

    # ------------------------------------------------------------------ auth
    def login(self, body):
        if CONFIG.mode == "local":
            return self.send_json({"ok": True, "mode": "local",
                                   "message": "Local mode needs no account."})
        if not STORE.list_users():
            raise ApiError(403, NO_USERS, has_users=False)
        username = str(body.get("username") or "").strip()
        key, now = (self.client_address[0], username.lower()), time.time()
        with _login_lock:
            failures = [t for t in _login_failures.get(key, [])
                        if now - t < LOGIN_WINDOW]
            _login_failures[key] = failures
        if len(failures) >= LOGIN_LIMIT:
            raise ApiError(429, "Too many failed logins. Wait 5 minutes.")
        user = STORE.verify_user(username, body.get("password") or "")
        if not user:
            with _login_lock:
                _login_failures.setdefault(key, []).append(now)
            STORE.audit(username[:80] or "unknown", "login.failed", "")
            log("login.failed", username=username[:80])
            raise ApiError(401, "Wrong username or password.")
        with _login_lock:
            _login_failures.pop(key, None)
        token = STORE.create_session(user["id"], CONFIG.session_hours)
        STORE.audit(user["username"], "login.ok", "")
        log("login.ok", username=user["username"])
        return self.send_json({"ok": True, "user": user}, headers={
            "Set-Cookie": self.session_cookie(token, CONFIG.session_hours * 3600)})

    # ------------------------------------------------------------------ POST
    def post(self):
        global watch_thread
        path = urlparse(self.path).path
        body = self.body()
        if path == "/api/auth/login":
            return self.login(body)
        user = self.authenticate()
        if path == "/api/auth/logout":
            if self.cookie_token():
                STORE.revoke_session(self.cookie_token())
            if user:
                STORE.audit(user["username"], "login.out", "")
            return self.send_json({"ok": True}, headers={
                "Set-Cookie": self.session_cookie("", 0)})
        options = settings(body)
        if path == "/api/compare":
            require(user, options["project"], write=True)
            folder = new_run("check")
            before = save_upload(body["before"], folder / "inputs", "before.png")
            after = save_upload(body["after"], folder / "inputs", "after.png")
            return self.send_json(run_compare(
                before, after, folder, options["threshold"], options["project"],
                clean_text(body.get("name"), "Check"), "check", options["ignore"],
                options["max_change"], align=options["align"]))
        if path in ("/api/capture/baseline", "/api/capture/check"):
            return self.capture(user, body, options, path)
        if path == "/api/baseline/approve":
            return self.approve_baseline(user, body)
        if path == "/api/website-check":
            project = options["project"]
            require(user, project, write=True)
            url = validate_public_url(body.get("url"))
            job_id = STORE.enqueue_job("website-check", {
                "url": url, "project": project,
                "name": clean_text(body.get("name"), "Website check"),
                "actor": actor(user)})
            STORE.audit(actor(user), "website_check.queued",
                        f"{project} {host_of(url)}")
            log("job.queued", job=job_id, kind="website-check", host=host_of(url))
            return self.send_json({"ok": True, "job_id": job_id, "status": "queued"})
        if path == "/api/schedules":
            require(user, options["project"], write=True)
            schedule = STORE.create_schedule(
                clean_text(body.get("name"), "Scheduled check"), body.get("url"),
                options["project"], int(body.get("interval_minutes", 1440)))
            STORE.audit(actor(user), "schedule.created",
                        f"{options['project']} {host_of(schedule['url'])} "
                        f"every {schedule['interval_minutes']}m")
            return self.send_json(schedule)
        if path == "/api/schedules/delete":
            return self.delete_schedule(user, int(body["id"]))
        if path == "/api/batch":
            require(user, options["project"], write=True)
            groups, work = [], new_run("batch-inputs")
            for key in ("baseline", "current"):
                files = body.get(key) or []
                if not files or len(files) > 30:
                    raise ValueError("Choose 1 to 30 screenshots in each group.")
                folder = work / key
                folder.mkdir()
                for item in files:
                    save_upload(item, folder, "page.png")
                groups.append(folder)
            summary = batch_check(groups[0], groups[1], RUNS, DATA,
                                  options["project"], options["threshold"],
                                  options["max_change"], options["ignore"],
                                  align=options["align"], on_run=record)
            log("run.batch", project=options["project"], checked=summary["checked"])
            return self.send_json(summary)
        if path == "/api/decision":
            return self.decision(user, body)
        if path == "/api/watch/start":
            require(user, options["project"], write=True)
            watch_stop.set()
            if watch_thread and watch_thread.is_alive():
                watch_thread.join(timeout=3)
            baseline = save_upload(body["baseline"], BASELINE_DIR, "baseline.png")
            watch_stop.clear()
            with watch_lock:
                watch_state.update(running=True, baseline=baseline.name, report="",
                                   count=0, project=options["project"],
                                   last="Watching watch-folder. Drop a new screenshot in.")
            watch_thread = threading.Thread(target=watch_loop,
                                            args=(baseline, options), daemon=True)
            watch_thread.start()
            with watch_lock:
                return self.send_json(dict(watch_state))
        if path == "/api/watch/stop":
            with watch_lock:
                project = watch_state.get("project")
            if project:
                require(user, project, write=True)
            watch_stop.set()
            with watch_lock:
                watch_state.update(running=False, last="Watch stopped.")
                return self.send_json(dict(watch_state))
        if path == "/api/watch/open":
            require_admin(user, "Opening a folder on the server")
            if hasattr(os, "startfile"):
                os.startfile(WATCH)  # Windows only
            return self.send_json({"ok": True, "folder": str(WATCH)})
        if path == "/api/backup":
            require_admin(user, "Backup")
            stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
            made = create_backup(DATA, DATA / "backups" / f"visual-qa-backup-{stamp}.zip",
                                 db_path=CONFIG.db_path, runs_dir=RUNS,
                                 baselines_dir=CAPTURES)
            STORE.audit(actor(user), "backup.created", Path(made["path"]).name)
            log("backup.created", files=made["files"], bytes=made["bytes"])
            return self.send_json({"ok": True, **made})
        if path == "/api/users":
            require_admin(user, "Creating users")
            if CONFIG.mode == "local":
                raise ApiError(400, "Local mode has no accounts. Use company "
                                    "mode, or python qa_cli.py create-user.")
            made = STORE.create_user(body.get("username"), body.get("password"),
                                     body.get("role", "viewer"))
            STORE.audit(actor(user), "user.created_by", made["username"])
            return self.send_json(made)
        if path == "/api/users/grant":
            require_admin(user, "Granting access")
            target = (STORE.get_user(int(body["user_id"])) if body.get("user_id")
                      else user_by_name(body.get("username")))
            if not target:
                raise ApiError(404, "That user was not found.")
            granted = STORE.grant_project(target["id"],
                                          clean_text(body.get("project"), "My project"),
                                          body.get("role", "viewer"))
            STORE.audit(actor(user), "project.granted_by",
                        f"{target['username']} {granted['project']}:{granted['role']}")
            return self.send_json(granted)
        if path == "/api/api-keys":
            if CONFIG.mode == "local":
                raise ApiError(400, "API keys are for company mode accounts.")
            owner = int(body.get("user_id", user["id"]))
            if owner != user["id"]:
                require_admin(user, "Making another person's API key")
            return self.send_json(STORE.create_api_key(
                owner, clean_text(body.get("name"), "API key")))  # key shown once
        if path == "/api/api-keys/revoke":
            if CONFIG.mode == "local":
                raise ApiError(400, "API keys are for company mode accounts.")
            done = STORE.revoke_api_key(int(body["id"]),
                                        None if is_admin(user) else user["id"])
            STORE.audit(actor(user), "api_key.revoked", str(body["id"]))
            return self.send_json({"ok": bool(done)})
        raise ApiError(404, "Not found")

    def delete(self):
        path = urlparse(self.path).path
        user = self.authenticate()
        if path.startswith("/api/schedules/"):
            return self.delete_schedule(user, int(path.rsplit("/", 1)[1]))
        if path.startswith("/api/api-keys/") and CONFIG.mode == "company":
            key_id = int(path.rsplit("/", 1)[1])
            done = STORE.revoke_api_key(key_id, None if is_admin(user) else user["id"])
            STORE.audit(actor(user), "api_key.revoked", str(key_id))
            return self.send_json({"ok": bool(done)})
        raise ApiError(404, "Not found")

    def delete_schedule(self, user, schedule_id):
        schedule = next((s for s in STORE.list_schedules()
                         if s["id"] == schedule_id), None)
        if not schedule:
            raise ApiError(404, "That schedule was not found.")
        require(user, schedule["project"], write=True)
        STORE.delete_schedule(schedule_id)
        STORE.audit(actor(user), "schedule.deleted", schedule["name"])
        return self.send_json({"ok": True, "deleted": schedule_id})

    # ------------------------------------------------------------- capture etc
    def capture(self, user, body, options, path):
        require(user, options["project"], write=True)
        name = clean_text(body.get("name"), "Home page")
        chosen = body.get("sizes") or body.get("size", "desktop")
        sizes = {"both": ["desktop", "phone"],
                 "matrix": ["desktop", "phone", "tablet", "long-desktop"]}.get(
                     chosen, chosen if isinstance(chosen, list) else [chosen])
        if not sizes or any(size not in SIZES for size in sizes):
            raise ValueError("Choose desktop, phone, tablet, long, both, or all four.")
        url = validate_public_url(body.get("url"))
        page = project_page(options["project"], name)
        folder = CAPTURES / page
        folder.mkdir(parents=True, exist_ok=True)
        if path.endswith("baseline"):
            saved = []
            for size in sizes:
                staging = folder / f".capture-{size}.png"
                capture_website(url, staging, size)
                try:  # versioned: the old baseline is kept, never overwritten
                    row = STORE.save_baseline_version(page, size, staging,
                                                      note="Captured baseline")
                finally:
                    staging.unlink(missing_ok=True)
                saved.append({"size": size, "version": row["version"]})
            (folder / "page.json").write_text(json.dumps(
                {"project": options["project"], "name": name, "url": url}, indent=2),
                encoding="utf-8")
            STORE.audit(actor(user), "baseline.saved",
                        f"{options['project']} {name} {','.join(sizes)}")
            return self.send_json({"ok": True, "saved": saved,
                                   "sizes": [s["size"] for s in saved]})
        missing = [s for s in sizes if not (folder / f"{s}.png").is_file()]
        if missing:
            raise ValueError("No baseline yet for " + ", ".join(missing)
                             + ". Press 1. SAVE BASELINE first, with the same "
                               "project and page name.")
        results = []
        for size in sizes:
            run = new_run("website")
            current = capture_website(url, run / "inputs" / f"current-{size}.png", size)
            outcome = run_compare(folder / f"{size}.png", current, run,
                                  options["threshold"], options["project"],
                                  f"{name} ({size})", "website", options["ignore"],
                                  options["max_change"],
                                  {"url": url, "size": size, "page": name},
                                  align=options["align"])
            results.append({**outcome, "size": size})
        return self.send_json({"ok": True, "results": results})

    def approve_baseline(self, user, body):
        size = str(body.get("size") or "desktop")
        if body.get("run_id"):
            run = STORE.get_run(str(body["run_id"]))
            if not run:
                raise ApiError(404, "That run was not found.")
            folder, meta = Path(run["folder"]), read_json(Path(run["folder"]) / "meta.json")
            project, size = run["project"], str(body.get("size") or meta.get("size") or "desktop")
            name = meta.get("page") or re.sub(rf" \({re.escape(size)}\)$", "", run["name"])
            source = folder / "inputs" / f"current-{size}.png"
            if not source.is_file():
                raise ValueError("That run has no captured screenshot to approve. "
                                 "Approve a website capture run.")
        else:
            project = clean_text(body.get("project"), "My project")
            name = clean_text(body.get("name"), "Home page")
            source = None
        require(user, project, write=True)
        if size not in SIZES:
            raise ValueError("Choose one size: desktop, phone, tablet or long.")
        page = project_page(project, name)
        if body.get("version"):  # roll back to a kept version
            row = STORE.approve_baseline_version(page, size, int(body["version"]))
        else:
            if source is None:  # latest captured run for this page and size
                for run in STORE.list_runs(project=project, kind="website", limit=200):
                    meta = read_json(Path(run["folder"]) / "meta.json")
                    candidate = Path(run["folder"]) / "inputs" / f"current-{size}.png"
                    if candidate.is_file() and (meta.get("page") == name
                                                or run["name"] == f"{name} ({size})"):
                        source = candidate
                        break
                if source is None:
                    raise ValueError("No captured check yet for this project, page "
                                     "and size. Press 2. CAPTURE AGAIN AND CHECK first.")
            row = STORE.save_baseline_version(page, size, source,
                                              note="Approved captured run")
        (CAPTURES / page).mkdir(parents=True, exist_ok=True)
        page_json = CAPTURES / page / "page.json"
        if not page_json.exists():
            page_json.write_text(json.dumps({"project": project, "name": name},
                                            indent=2), encoding="utf-8")
        STORE.audit(actor(user), "baseline.approved",
                    f"{project} {name} {size} v{row['version']}")
        log("baseline.approved", project=project, size=size, version=row["version"])
        return self.send_json({"ok": True, "project": project, "name": name,
                               "size": size, "version": row["version"]})

    def decision(self, user, body):
        run_id = Path(str(body.get("id", ""))).name
        folder = (RUNS / run_id).resolve()
        if folder.parent != RUNS.resolve() or not folder.is_dir():
            raise ValueError("That run was not found.")
        run = STORE.get_run(run_id) or record(folder)
        if not run:
            raise ValueError("That run has no result.")
        require(user, run["project"], write=True)
        decision, note = body.get("decision"), body.get("note", "")
        if run["kind"] == "website-check" or run.get("score") is not None:
            # No pixel bug report here: a website score is not a % changed.
            STORE.update_run_decision(run_id, decision, note)
            names = ("website-report.md", "website-report.csv")
        else:
            set_decision(folder, decision, note)  # refreshes the bug report
            STORE.update_run_decision(run_id, decision, note)
            names = ("bug-report.md", "bug-report.csv")
        STORE.audit(actor(user), "run.decision", f"{run_id} {decision}")
        return self.send_json({"ok": True, "markdown": f"/runs/{run_id}/{names[0]}",
                               "csv": f"/runs/{run_id}/{names[1]}"})


def make_server(host=None, port=None):
    return ThreadingHTTPServer((host or CONFIG.host,
                                CONFIG.port if port is None else port), Handler)


def main():
    start_worker()  # jobs and schedules, only while this window is open
    server = make_server()
    url = f"http://{'127.0.0.1' if CONFIG.host == '0.0.0.0' else CONFIG.host}:{CONFIG.port}/"
    print("Visual Website Bug Detector is running:", url, f"({CONFIG.mode} mode)")
    if CONFIG.mode == "company" and not STORE.list_users():
        print(NO_USERS)
    print("Keep this window open. Press Ctrl+C to stop.")
    print("Schedules only run while this app is open.")
    if os.environ.get("VISUAL_QA_NO_BROWSER") != "1" and CONFIG.mode == "local":
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        watch_stop.set()
        stop_worker()


configure()

if __name__ == "__main__":
    main()
