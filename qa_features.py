"""Bigger QA features: website capture, projects, history, batch, bug reports.

Everything is local and simple on purpose:
- Capture uses Edge or Chrome that is ALREADY on the computer. Nothing is
  installed. Public pages only: no login, no passwords, no clicking.
- A run is still just a folder with report.html and result.json, plus a small
  meta.json (project, name, date, tester decision). Old runs still show up.
- Pixel comparison, not AI. A person still decides if a change is a bug.
"""
from __future__ import annotations

import csv
import html
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from visual_qa_detector import IgnoreArea, save_report, verdict

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
SIZES = {"desktop": (1366, 768), "phone": (390, 844), "tablet": (820, 1180),
         "long-desktop": (1366, 4000), "long-phone": (390, 4000)}
# Long sizes are a tall browser window, not true full-page stitching: lazy
# pictures below the fold may not load and sticky bars can look odd.
DECISIONS = {"bug": "Bug", "normal": "Normal change", "needs_look": "Needs a look"}


# ---------------------------------------------------------------- projects
def clean_text(text, fallback, limit=80):
    text = re.sub(r"\s+", " ", str(text or "")).strip()[:limit]
    return text or fallback


def slug(text, fallback="project"):
    return re.sub(r"[^A-Za-z0-9]+", "-", str(text or "")).strip("-").lower()[:50] or fallback


def ignore_areas_from(rows) -> list[IgnoreArea]:
    """Turn app rows like {x,y,width,height,label} into IgnoreArea objects."""
    areas = []
    for row in rows or []:
        if isinstance(row, str):
            from visual_qa_detector import parse_ignore_area
            if row.strip():
                areas.append(parse_ignore_area(row))
            continue
        if row.get("width") in ("", None) and row.get("height") in ("", None):
            continue
        areas.append(IgnoreArea.from_xywh(row.get("x", 0), row.get("y", 0),
                                          row.get("width", 0), row.get("height", 0),
                                          row.get("label") or "Ignored area"))
    return areas[:20]


# ------------------------------------------------------------------ capture
def find_browser(env=None, which=shutil.which):
    """Find an already-installed Edge/Chrome/Chromium. Never installs one."""
    env = os.environ if env is None else env
    chosen = env.get("VISUAL_QA_BROWSER", "")
    if chosen and Path(chosen).is_file():
        return Path(chosen)
    for name in ("msedge", "microsoft-edge", "chrome", "google-chrome",
                 "google-chrome-stable", "chromium", "chromium-browser"):
        found = which(name)
        if found:
            return Path(found)
    roots = [env.get("ProgramFiles", r"C:\Program Files"),
             env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
             env.get("LOCALAPPDATA", "")]
    endings = [r"Microsoft\Edge\Application\msedge.exe",
               r"Google\Chrome\Application\chrome.exe"]
    for root in roots:
        for ending in endings:
            if root:
                candidate = Path(root) / ending
                if candidate.is_file():
                    return candidate
    return None


def validate_public_url(url: str) -> str:
    url = str(url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Type a public website address, like https://example.com")
    if parts.username or parts.password:
        raise ValueError("Do not put a login or password in the address. Public pages only.")
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".internal")) or "." not in host:
        raise ValueError("That looks like a private or local address. Public pages only.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("That is a private address. Public pages only.")
    return url


def headless_command(browser, target, output, size, profile):
    command = [str(browser), "--headless", "--disable-gpu", "--hide-scrollbars",
            "--no-first-run", "--disable-extensions",
            f"--user-data-dir={profile}",
            f"--window-size={size[0]},{size[1]}",
            "--virtual-time-budget=6000",
            f"--screenshot={output}", str(target)]
    # Only for a root Linux test box. Harry's Windows Edge/Chrome keeps its sandbox.
    if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0:
        command.insert(1, "--no-sandbox")
    return command


def _run_headless_screenshot(browser, target, output, size, runner=subprocess.run, timeout=60):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="visual-qa-browser-") as profile:
        command = headless_command(browser, target, output, size, profile)
        done = runner(command, capture_output=True, text=True, timeout=timeout)
    if not output.is_file() or output.stat().st_size == 0:
        detail = (getattr(done, "stderr", "") or "").strip().splitlines()
        raise RuntimeError("The browser did not make a screenshot. "
                           + (detail[-1][:180] if detail else "Check the address and internet, then try again."))
    return output


def capture_website(url, output, size_name="desktop", browser=None, runner=subprocess.run):
    """Screenshot the top of a public page with Edge/Chrome already installed.

    Normal sizes are the top screen. Long sizes use a 4,000-pixel-tall
    window: more of the page, but not true full-page stitching, and lazy
    pictures may stay unloaded. It never logs in or clicks anything.
    """
    url = validate_public_url(url)
    if size_name not in SIZES:
        raise ValueError("Choose desktop or phone size.")
    browser = browser or find_browser()
    if not browser:
        raise RuntimeError(
            "No Edge or Chrome was found on this computer, so website capture "
            "cannot run. Nothing was installed. You can still take screenshots "
            "yourself and use 'Check two screenshots' at the top.")
    return _run_headless_screenshot(browser, url, Path(output), SIZES[size_name], runner)


# --------------------------------------------------------- run folders/meta
def write_meta(folder, project="My project", name="Check", kind="check", extra=None):
    folder = Path(folder)
    meta = {"project": clean_text(project, "My project"),
            "name": clean_text(name, "Check"), "kind": kind,
            "created": datetime.now().isoformat(timespec="seconds"),
            "decision": "needs_look", "note": ""}
    meta.update(extra or {})
    (folder / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


def read_json(path, fallback=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {} if fallback is None else fallback


def run_info(folder, root):
    folder, result = Path(folder), read_json(Path(folder) / "result.json")
    if not result:
        return None
    meta = read_json(folder / "meta.json")
    created = meta.get("created") or datetime.fromtimestamp(
        folder.stat().st_mtime).isoformat(timespec="seconds")
    passed = result.get("passed")
    return {
        "id": folder.name, "created": created,
        "project": meta.get("project", "Old runs"),
        "name": meta.get("name", folder.name),
        "kind": meta.get("kind", "check"), "url": meta.get("url", ""),
        "change_percent": round(float(result.get("change_percent", 0)), 2),
        "boxes": len(result.get("boxes", [])),
        "max_change_percent": result.get("max_change_percent"),
        "status": "No limit" if passed is None else ("PASS" if passed else "FAIL"),
        "decision": meta.get("decision", "needs_look"),
        "decision_label": DECISIONS.get(meta.get("decision", "needs_look"), "Needs a look"),
        "note": meta.get("note", ""),
        "report": "/" + (folder / "report.html").relative_to(root).as_posix(),
    }


def history(runs_folder, root):
    runs_folder = Path(runs_folder)
    if not runs_folder.exists():
        return []
    rows = [run_info(p, root) for p in runs_folder.iterdir() if p.is_dir()]
    return sorted((r for r in rows if r), key=lambda r: r["created"], reverse=True)


def set_decision(folder, decision, note=""):
    if decision not in DECISIONS:
        raise ValueError("Choose bug, normal change, or needs a look.")
    folder = Path(folder)
    meta = read_json(folder / "meta.json") or {
        "project": "Old runs", "name": folder.name, "kind": "check",
        "created": datetime.fromtimestamp(folder.stat().st_mtime).isoformat(timespec="seconds")}
    meta.update(decision=decision, note=clean_text(note, "", 1000))
    (folder / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return export_bug_report(folder)


def export_bug_report(folder):
    """Write bug-report.md and bug-report.csv a tester can paste or send."""
    folder = Path(folder)
    result, meta = read_json(folder / "result.json"), read_json(folder / "meta.json")
    if not result:
        raise ValueError("That run has no result to export.")
    passed = result.get("passed")
    status = "No limit set" if passed is None else ("PASS" if passed else "FAIL")
    lines = [f"# Bug report: {meta.get('name', folder.name)}", "",
             f"- Project: {meta.get('project', 'Old runs')}",
             f"- Date: {meta.get('created', '')}"]
    if meta.get("url"):
        lines.append(f"- Page: {meta['url']}")
    lines += [f"- Changed: {float(result.get('change_percent', 0)):.2f}% of the checked picture",
              f"- Changed areas: {len(result.get('boxes', []))}",
              f"- Pass/fail: {status}"
              + (f" (limit {result['max_change_percent']:g}%)" if result.get("max_change_percent") is not None else ""),
              f"- Tester decision: {DECISIONS.get(meta.get('decision', 'needs_look'), 'Needs a look')}",
              f"- Tester note: {meta.get('note') or '(none)'}", "",
              "## Changed areas", ""]
    if result.get("boxes"):
        lines += ["| Box | Size | X | Y | Width | Height | Of page |",
                  "|---|---|---|---|---|---|---|"]
        for i, b in enumerate(result["boxes"], 1):
            lines.append(f"| {i} | {b['severity']} | {b['left']} | {b['top']} | "
                         f"{b['right']-b['left']} | {b['bottom']-b['top']} | {b['page_percent']:.2f}% |")
    else:
        lines.append("None found.")
    if result.get("ignore_areas"):
        lines += ["", "## Ignored areas", ""] + [
            f"- {a['label']}: x={a['left']}, y={a['top']}, "
            f"width={a['right']-a['left']}, height={a['bottom']-a['top']}"
            for a in result["ignore_areas"]]
    lines += ["", "Pixel comparison, not AI. A box means pixels changed; "
                  "the tester decision above is the human judgement.", ""]
    (folder / "bug-report.md").write_text("\n".join(lines), encoding="utf-8")
    with open(folder / "bug-report.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["project", "name", "date", "change_percent", "status",
                         "decision", "note", "box", "size", "x", "y", "width", "height", "page_percent"])
        common = [meta.get("project", "Old runs"), meta.get("name", folder.name),
                  meta.get("created", ""), round(float(result.get("change_percent", 0)), 2),
                  status, DECISIONS.get(meta.get("decision", "needs_look"), "Needs a look"),
                  meta.get("note", "")]
        if result.get("boxes"):
            for i, b in enumerate(result["boxes"], 1):
                writer.writerow(common + [i, b["severity"], b["left"], b["top"],
                                          b["right"]-b["left"], b["bottom"]-b["top"],
                                          round(b["page_percent"], 2)])
        else:
            writer.writerow(common + ["", "", "", "", "", "", ""])
    return folder / "bug-report.md", folder / "bug-report.csv"


# -------------------------------------------------------------------- batch
def batch_check(baseline_folder, current_folder, runs_folder, root,
                project="My project", threshold=30, max_change=None, ignore_areas=None,
                align=False, on_run=None, limit=30):
    """Compare files with the same name in two folders. Returns a summary."""
    baseline, current, runs = Path(baseline_folder), Path(current_folder), Path(runs_folder)
    before = {p.name: p for p in baseline.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_TYPES}
    after = {p.name: p for p in current.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_TYPES}
    names = sorted(set(before) & set(after))
    if len(names) > limit:
        raise ValueError(f"Batch limit is {limit} pairs at a time, so an old laptop stays usable.")
    if not names:
        raise ValueError("No matching screenshot names. Use the same names in both groups, like home.png and home.png.")
    stamp = f"{datetime.now():%Y%m%d-%H%M%S-%f}"
    rows = []
    for name in names:
        folder = runs / f"batch-{stamp}-{slug(Path(name).stem, 'page')}"
        folder.mkdir(parents=True, exist_ok=True)
        result, report = save_report(before[name], after[name], folder, threshold,
                                     ignore_areas, max_change, align=align)
        write_meta(folder, project, Path(name).stem, "batch", {"batch": stamp})
        export_bug_report(folder)
        if on_run:
            on_run(folder)
        rows.append({"name": name, "change_percent": round(result.change_percent, 2),
                     "boxes": len(result.boxes),
                     "status": "No limit" if result.passed is None else ("PASS" if result.passed else "FAIL"),
                     "report": "/" + report.relative_to(root).as_posix(), "id": folder.name})
    summary_folder = runs / f"batch-{stamp}-summary"
    summary_folder.mkdir(parents=True, exist_ok=True)
    summary = {"project": clean_text(project, "My project"), "checked": len(rows),
               "passed": sum(r["status"] == "PASS" for r in rows),
               "failed": sum(r["status"] == "FAIL" for r in rows),
               "only_in_baseline": sorted(set(before) - set(after)),
               "only_in_current": sorted(set(after) - set(before)), "rows": rows}
    (summary_folder / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    table = "".join(
        f"<tr><td>{html.escape(r['name'])}</td><td>{r['change_percent']}%</td>"
        f"<td>{r['boxes']}</td><td><b>{r['status']}</b></td>"
        f"<td><a href='{r['report']}'>Report</a></td></tr>" for r in rows)
    missing = ""
    if summary["only_in_baseline"] or summary["only_in_current"]:
        missing = (f"<p>Only in baseline: {html.escape(', '.join(summary['only_in_baseline']) or 'none')}<br>"
                   f"Only in current: {html.escape(', '.join(summary['only_in_current']) or 'none')}</p>")
    (summary_folder / "summary.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>Batch check</title>"
        "<style>body{font-family:Arial;background:#10131a;color:#f4f6fb;max-width:900px;margin:auto;padding:28px}"
        "table{width:100%;border-collapse:collapse}td,th{padding:10px;border-bottom:1px solid #303849;text-align:left}"
        "a{color:#22d3ee}</style>"
        f"<h1>Batch check: {html.escape(summary['project'])}</h1>"
        f"<p>{len(rows)} pages checked · {summary['passed']} pass · {summary['failed']} fail</p>"
        f"<table><tr><th>Page</th><th>Changed</th><th>Areas</th><th>Result</th><th></th></tr>{table}</table>{missing}"
        "<p>Pixel comparison, not AI. Open a report and decide: bug, normal change, or needs a look.</p>",
        encoding="utf-8")
    summary["summary"] = "/" + (summary_folder / "summary.html").relative_to(root).as_posix()
    return summary
