"""One-page website QA check: the HTML a public page serves, checked politely.

What this really does, in plain words:
- Fetches ONE public http/https page (no login, no cookies, no clicking).
- Reads the HTML as served. JavaScript is NOT run, so anything a page builds
  with JavaScript after loading is not seen here. The screenshot check in
  qa_features.py is the tool that sees the rendered page.
- Checks title, meta description/viewport, language, headings, image alt
  text, form labels, basic security headers, duplicate ids, known page
  weight, and a small rate-limited broken-link check (hard cap 20 links).

Safety rules (this fetches addresses a user types, so they matter):
- Every address, redirect target, link and asset goes through
  qa_features.validate_public_url plus a DNS check that rejects any
  hostname resolving to a non-global (private/local/reserved) IP.
- No credentials in URLs, no proxies from the environment, response byte
  caps, clear timeouts, an honest user-agent, and a pause between the
  small link/asset requests.
- Known limit: DNS is checked, then the HTTP library resolves the name
  again when connecting, so a hostile DNS server that changes its answer
  in between (DNS rebinding) is not fully stopped. That is acceptable for
  a local QA tool checking pages its owner chooses; a public multi-tenant
  service would need to connect to the validated IP directly.
- `_allow_private_for_tests` exists ONLY so the test suite can use a local
  fixture server. The app and CLI must never expose it.
"""
from __future__ import annotations

import csv
import html
import ipaddress
import json
import socket
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

from qa_features import validate_public_url

USER_AGENT = "VisualQA-WebsiteCheck/3.0 (local QA tool; public pages only; one page)"
MAX_HTML_BYTES = 2_000_000
MAX_LINKS_HARD_CAP = 20
MAX_ASSETS_CHECKED = 20
MAX_REDIRECTS = 5
SECURITY_HEADERS = ("content-security-policy", "x-content-type-options",
                    "x-frame-options", "referrer-policy",
                    "strict-transport-security", "permissions-policy")
HONEST_NOTE = ("HTML as served by the server. JavaScript was not run, no login "
               "was used, and only this one page was read (plus the small "
               "link and asset checks listed).")


# ------------------------------------------------------------------ fetching
def _validate_target(url, allow_private=False):
    """Return a safe URL or raise ValueError. Public http/https only."""
    if allow_private:  # local test fixture only; scheme/credential rules stay
        parts = urlparse(str(url or "").strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("Only http or https addresses can be checked.")
        if parts.username or parts.password:
            raise ValueError("Do not put a login or password in the address.")
        return str(url).strip()
    url = validate_public_url(url)
    parts = urlparse(url)
    host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    try:
        answers = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError as error:
        raise ValueError(f"Could not look up {host} in DNS ({error}). "
                         "Check the address and the internet connection.") from error
    if not answers:
        raise ValueError(f"DNS gave no address for {host}.")
    for answer in answers:
        address = ipaddress.ip_address(answer[4][0])
        if not address.is_global:
            raise ValueError(f"{host} points to a private or local address "
                             f"({address}). Public pages only.")
    return url


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def __init__(self, allow_private):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A public page must not bounce us onto a private or non-http target.
        _validate_target(newurl, self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(allow_private):
    # ProxyHandler({}) = never use proxy settings from the environment,
    # so the address we validated is the address we talk to.
    return urllib.request.build_opener(_CheckedRedirects(allow_private),
                                       urllib.request.ProxyHandler({}))


def _request(opener, url, timeout, method="GET", cap=MAX_HTML_BYTES, extra=None):
    """One request. Returns (status, final_url, headers dict, body bytes).

    HTTP error statuses (404, 500...) are returned, not raised: a broken
    page is exactly what a QA check should report. Network failures raise.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*;q=0.5"}
    headers.update(extra or {})
    request = urllib.request.Request(url, headers=headers, method=method)
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        body = response.read(cap + 1) if method != "HEAD" else b""
        found = {k.lower(): v for k, v in response.headers.items()}
        return response.status, response.geturl(), found, body


# ------------------------------------------------------------------- parsing
class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.lang, self.charset = "", "", ""
        self.meta = {}
        self.headings, self.images, self.links, self.assets = [], [], [], []
        self.forms, self.inputs, self.label_targets, self.ids = 0, [], set(), []
        self._capture = None        # ("title"|"h1"..., [text parts])
        self._label_depth = 0

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if a.get("id"):
            self.ids.append(a["id"])
        if tag == "html":
            self.lang = a.get("lang", "").strip()
        elif tag == "title":
            self._capture = ("title", [])
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._capture = (tag, [])
        elif tag == "meta":
            if a.get("name"):
                self.meta[a["name"].lower()] = a.get("content", "").strip()
            if a.get("charset"):
                self.charset = a["charset"]
        elif tag == "img":
            self.images.append({"src": a.get("src", ""), "alt": a.get("alt"),
                                "has_alt": "alt" in a})
            if a.get("src"):
                self.assets.append(a["src"])
        elif tag == "script" and a.get("src"):
            self.assets.append(a["src"])
        elif tag == "link" and a.get("href") and any(
                r in a.get("rel", "").lower() for r in ("stylesheet", "icon")):
            self.assets.append(a["href"])
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"])
        elif tag == "form":
            self.forms += 1
        elif tag == "label":
            self._label_depth += 1
            if a.get("for"):
                self.label_targets.add(a["for"])
        elif tag in ("input", "select", "textarea"):
            self.inputs.append({
                "tag": tag, "type": (a.get("type") or "text").lower() if tag == "input" else tag,
                "id": a.get("id", ""), "name": a.get("name", ""),
                "wrapped_in_label": self._label_depth > 0,
                "aria_label": bool(a.get("aria-label") or a.get("aria-labelledby"))})

    def handle_endtag(self, tag):
        if tag == "label":
            self._label_depth = max(0, self._label_depth - 1)
        if self._capture and self._capture[0] == tag:
            kind, parts = self._capture
            self._capture = None
            text = " ".join("".join(parts).split())[:200]
            if kind == "title":
                self.title = self.title or text
            else:
                self.headings.append({"level": int(kind[1]), "text": text})

    def handle_data(self, data):
        if self._capture:
            self._capture[1].append(data)


def _clean_urls(raw, base):
    """Absolute http/https URLs, fragment dropped, de-duplicated, in order."""
    seen, out = set(), []
    for item in raw:
        item = (item or "").strip()
        if not item or item.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        absolute = urljoin(base, item).split("#", 1)[0]
        if urlparse(absolute).scheme in ("http", "https") and absolute not in seen:
            seen.add(absolute)
            out.append(absolute)
    return out


# -------------------------------------------------------------------- checks
def _check(name, status, detail):
    return {"name": name, "status": status, "detail": detail}


def _small_request(opener, url, timeout, allow_private):
    """HEAD one link/asset, falling back to a tiny GET. Never raises."""
    try:
        _validate_target(url, allow_private)
    except ValueError as error:
        return {"url": url, "status": None, "skipped": str(error), "bytes": None}
    try:
        status, _final, headers, _ = _request(opener, url, timeout, method="HEAD", cap=0)
        if status in (405, 501):  # some servers refuse HEAD
            status, _final, headers, _ = _request(
                opener, url, timeout, cap=1024, extra={"Range": "bytes=0-1023"})
    except Exception as error:  # DNS, timeout, TLS, refused: report, do not crash
        return {"url": url, "status": None, "error": f"{type(error).__name__}: {error}"[:200],
                "bytes": None}
    length = headers.get("content-length", "")
    return {"url": url, "status": status,
            "bytes": int(length) if str(length).isdigit() else None}


def check_website(url, timeout=10, link_cap=20, delay=0.15, _allow_private_for_tests=False):
    """Check one public page and return a plain dict (see HONEST_NOTE).

    Raises ValueError for an unsafe/invalid address and RuntimeError when
    the page itself cannot be fetched at all. A page that answers, even
    with 404 or 500, returns a full result with failing checks.
    `link_cap` is clamped to 0..20. `_allow_private_for_tests` is for the
    local test fixture only and must not be exposed by the app or CLI.
    """
    allow = bool(_allow_private_for_tests)
    timeout = max(1, min(float(timeout), 30))
    link_cap = max(0, min(int(link_cap), MAX_LINKS_HARD_CAP))
    delay = max(0.0, min(float(delay), 2.0))
    target = _validate_target(url, allow)
    opener = _opener(allow)
    started = time.perf_counter()
    try:
        status, final_url, headers, body = _request(opener, target, timeout)
    except (urllib.error.URLError, OSError) as error:
        raise RuntimeError(f"Could not fetch {target}: {error}. Check the "
                           "address and the internet connection, then try again.") from error
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    kind = headers.get("content-type", "")
    if kind and not any(t in kind.lower() for t in ("html", "xhtml", "text/plain")):
        raise ValueError(f"That address returned {kind.split(';')[0]}, not an HTML page.")
    truncated = len(body) > MAX_HTML_BYTES
    body = body[:MAX_HTML_BYTES]
    encoding = "utf-8"
    if "charset=" in kind.lower():
        encoding = kind.lower().split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
    try:
        text = body.decode(encoding, errors="replace")
    except LookupError:
        text = body.decode("utf-8", errors="replace")
    page = _Page()
    page.feed(text)
    page.close()

    links = _clean_urls(page.links, final_url)
    assets = _clean_urls(page.assets, final_url)
    host = urlparse(final_url).hostname
    small_timeout = min(timeout, 5)

    link_results = []
    for link in links[:link_cap]:
        if delay and link_results:
            time.sleep(delay)
        link_results.append(_small_request(opener, link, small_timeout, allow))
    broken = [r for r in link_results
              if r.get("error") or (r["status"] is not None and r["status"] >= 400)]
    skipped_links = [r for r in link_results if r.get("skipped")]

    asset_results = []
    for asset in assets[:MAX_ASSETS_CHECKED]:
        if delay and asset_results:
            time.sleep(delay)
        asset_results.append(_small_request(opener, asset, small_timeout, allow))
    known_asset_bytes = sum(r["bytes"] for r in asset_results if r["bytes"])
    unknown_assets = (sum(1 for r in asset_results if not r["bytes"])
                      + max(0, len(assets) - MAX_ASSETS_CHECKED))

    missing_alt = [i for i in page.images if not i["has_alt"]]
    empty_alt = [i for i in page.images if i["has_alt"] and not (i["alt"] or "").strip()]
    needs_label = [i for i in page.inputs
                   if i["type"] not in ("hidden", "submit", "button", "reset", "image")]
    unlabelled = [i for i in needs_label if not (
        i["wrapped_in_label"] or i["aria_label"]
        or (i["id"] and i["id"] in page.label_targets))]
    heading_counts = {f"h{n}": sum(1 for h in page.headings if h["level"] == n)
                      for n in range(1, 7)}
    duplicate_ids = sorted(i for i, n in Counter(page.ids).items() if n > 1)
    security = {name: headers.get(name, "") for name in SECURITY_HEADERS}
    # frame-ancestors in the CSP does the same job as X-Frame-Options.
    frame_ok = bool(security["x-frame-options"]
                    or "frame-ancestors" in security["content-security-policy"].lower())
    is_https = urlparse(final_url).scheme == "https"
    core = [bool(security["content-security-policy"]),
            security["x-content-type-options"].lower() == "nosniff", frame_ok]
    if is_https:
        core.append(bool(security["strict-transport-security"]))
    weight = len(body) + known_asset_bytes

    checks = [
        _check("Page answers", "pass" if 200 <= status < 300 else
               "fail" if status >= 400 else "warn",
               f"HTTP {status} from {final_url}"),
        _check("HTTPS", "pass" if is_https else "warn",
               "Encrypted (https)." if is_https else "Plain http: not encrypted."),
        _check("Response time", "pass" if elapsed_ms < 1000 else
               "warn" if elapsed_ms < 3000 else "fail",
               f"{elapsed_ms} ms for the HTML from this computer (one sample, "
               "not a speed-test service)."),
        _check("Title", "fail" if not page.title else
               "warn" if len(page.title) < 10 or len(page.title) > 65 else "pass",
               page.title or "No <title> found."),
        _check("Meta description", "pass" if page.meta.get("description") else "warn",
               page.meta.get("description") or "No meta description."),
        _check("Viewport (phones)", "pass" if page.meta.get("viewport") else "warn",
               page.meta.get("viewport") or "No viewport meta tag; phones may zoom out."),
        _check("Page language", "pass" if page.lang else "warn",
               f'lang="{page.lang}"' if page.lang else "No lang on <html> (screen readers guess)."),
        _check("One main heading", "pass" if heading_counts["h1"] == 1 else "warn",
               f"{heading_counts['h1']} h1 heading(s); one clear h1 is the usual rule."),
        _check("Image alt text", "fail" if missing_alt else "pass",
               f"{len(page.images)} image(s), {len(missing_alt)} with no alt attribute, "
               f"{len(empty_alt)} with empty alt (fine only if decorative)."),
        _check("Form labels", "fail" if unlabelled else "pass",
               f"{page.forms} form(s), {len(needs_label)} field(s) needing a label, "
               f"{len(unlabelled)} unlabelled."),
        _check("Security headers", "pass" if all(core) else "warn" if any(core) else "fail",
               "Present: " + (", ".join(n for n, v in security.items() if v) or "none")
               + ". Basic presence check only, not a security audit."),
        _check("Broken links", "fail" if broken else "pass",
               f"Checked {len(link_results)} of {len(links)} link(s) "
               f"(cap {MAX_LINKS_HARD_CAP}); {len(broken)} broken"
               + (f", {len(skipped_links)} skipped as private/unsafe." if skipped_links else ".")),
        _check("Known page weight", "pass" if weight < 1_500_000 else
               "warn" if weight < 3_000_000 else "fail",
               f"{weight:,} bytes known (HTML {len(body):,} + assets that reported a "
               f"size); {unknown_assets} asset(s) of unknown size, so the real "
               "weight can be higher."),
        _check("Duplicate ids", "warn" if duplicate_ids else "pass",
               ("Repeated: " + ", ".join(duplicate_ids[:10])) if duplicate_ids else "None."),
    ]
    if truncated:
        checks.append(_check("HTML size", "warn",
                             f"HTML was over {MAX_HTML_BYTES:,} bytes; only the "
                             "first part was read."))
    points = {"pass": 1.0, "warn": 0.5, "fail": 0.0}
    score = round(100 * sum(points[c["status"]] for c in checks) / len(checks))
    return {
        "kind": "website-check", "url": target, "final_url": final_url,
        "status": status, "elapsed_ms": elapsed_ms,
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "title": page.title, "meta_description": page.meta.get("description", ""),
        "viewport": page.meta.get("viewport", ""), "lang": page.lang,
        "charset": page.charset, "content_type": kind,
        "heading_counts": heading_counts, "headings": page.headings[:30],
        "images": len(page.images), "images_missing_alt": len(missing_alt),
        "images_empty_alt": len(empty_alt),
        "missing_alt_sources": [i["src"] for i in missing_alt[:20]],
        "forms": page.forms, "inputs": len(page.inputs),
        "unlabelled_inputs": [{"tag": i["tag"], "type": i["type"], "id": i["id"],
                               "name": i["name"]} for i in unlabelled[:20]],
        "security_headers": security, "html_bytes": len(body), "truncated": truncated,
        "assets_found": len(assets), "assets": asset_results,
        "known_asset_bytes": known_asset_bytes, "unknown_assets": unknown_assets,
        "known_page_weight_bytes": weight,
        "links_found": len(links),
        "internal_links": sum(1 for l in links if urlparse(l).hostname == host),
        "external_links": sum(1 for l in links if urlparse(l).hostname != host),
        "links_checked": link_results, "broken_links": broken,
        "duplicate_ids": duplicate_ids[:20],
        "checks": checks, "score": score,
        "passed": not any(c["status"] == "fail" for c in checks),
        "note": HONEST_NOTE,
    }


# ------------------------------------------------------------------- reports
_CSS = ("body{font-family:Segoe UI,Arial,sans-serif;background:#0d1117;color:#eef2f7;"
        "max-width:940px;margin:auto;padding:30px 22px;line-height:1.55}"
        "h1{font-size:28px;margin:0 0 4px}h2{margin-top:30px;font-size:19px}"
        ".sub{color:#9fb0c3;word-break:break-all}.score{font-size:52px;font-weight:700}"
        ".card{background:#161d29;border:1px solid #2a3648;border-radius:14px;"
        "padding:18px 20px;margin:16px 0}table{width:100%;border-collapse:collapse}"
        "td,th{padding:9px 8px;border-bottom:1px solid #2a3648;text-align:left;"
        "vertical-align:top;word-break:break-word}"
        ".pass{color:#3ddc84;font-weight:700}.warn{color:#ffcf5c;font-weight:700}"
        ".fail{color:#ff6b6b;font-weight:700}a{color:#22d3ee}"
        ".note{color:#9fb0c3;font-size:14px}")


def save_website_report(result, folder):
    """Write report.html, result.json, website-report.md/.csv and junit.xml.

    report.html/result.json match the existing run-folder convention, so
    history and the platform store pick the run up with no special casing
    of filenames. Returns a dict of Paths. In JUnit, a warning is written
    as <skipped> (JUnit has no warning state); only real fails fail a build.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    e = html.escape
    checks = result["checks"]
    counts = Counter(c["status"] for c in checks)
    rows = "".join(f"<tr><td>{e(c['name'])}</td><td class='{c['status']}'>"
                   f"{c['status'].upper()}</td><td>{e(c['detail'])}</td></tr>"
                   for c in checks)
    broken = "".join(f"<tr><td>{e(b['url'])}</td><td>"
                     f"{e(str(b.get('status') or b.get('error') or ''))}</td></tr>"
                     for b in result["broken_links"])
    facts = [("Final address", result["final_url"]), ("HTTP status", result["status"]),
             ("HTML response time", f"{result['elapsed_ms']} ms"),
             ("Title", result["title"] or "(none)"),
             ("Headings", ", ".join(f"{k}: {v}" for k, v in result["heading_counts"].items())),
             ("Images", f"{result['images']} ({result['images_missing_alt']} missing alt)"),
             ("Forms / fields", f"{result['forms']} / {result['inputs']} "
                                f"({len(result['unlabelled_inputs'])} unlabelled)"),
             ("Links", f"{result['links_found']} found, {len(result['links_checked'])} checked, "
                       f"{len(result['broken_links'])} broken"),
             ("Known page weight", f"{result['known_page_weight_bytes']:,} bytes "
                                   f"({result['unknown_assets']} asset(s) unknown)")]
    (folder / "report.html").write_text(
        "<!doctype html><html lang='en'><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Website check: {e(result['final_url'])}</title><style>{_CSS}</style>"
        f"<h1>Website check</h1><p class='sub'>{e(result['final_url'])}<br>"
        f"Checked {e(result['checked_at'])}</p>"
        f"<div class='card'><span class='score'>{result['score']}</span> / 100"
        f"<p>{counts['pass']} pass · {counts['warn']} warning(s) · {counts['fail']} fail. "
        "The score is just these checks counted (warning = half), not a "
        "Google or accessibility score.</p></div>"
        "<div class='card'><table>"
        + "".join(f"<tr><td><b>{e(k)}</b></td><td>{e(str(v))}</td></tr>" for k, v in facts)
        + f"</table></div><h2>Checks</h2><div class='card'><table>"
        f"<tr><th>Check</th><th>Result</th><th>Detail</th></tr>{rows}</table></div>"
        + (f"<h2>Broken links</h2><div class='card'><table>{broken}</table></div>" if broken else "")
        + f"<p class='note'>{e(result['note'])} A person still decides what is a bug.</p>",
        encoding="utf-8")
    (folder / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

    lines = [f"# Website check: {result['final_url']}", "",
             f"- Checked: {result['checked_at']}",
             f"- Score: {result['score']}/100 ({counts['pass']} pass, "
             f"{counts['warn']} warnings, {counts['fail']} fail)",
             f"- HTTP {result['status']} in {result['elapsed_ms']} ms; "
             f"title: {result['title'] or '(none)'}", "",
             "| Check | Result | Detail |", "|---|---|---|"]
    lines += [f"| {c['name']} | {c['status'].upper()} | {c['detail'].replace('|', '/')} |"
              for c in checks]
    if result["broken_links"]:
        lines += ["", "## Broken links", ""] + [
            f"- {b['url']} ({b.get('status') or b.get('error')})"
            for b in result["broken_links"]]
    lines += ["", result["note"], ""]
    (folder / "website-report.md").write_text("\n".join(lines), encoding="utf-8")

    with open(folder / "website-report.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["url", "checked_at", "score", "check", "status", "detail"])
        for c in checks:
            writer.writerow([result["final_url"], result["checked_at"], result["score"],
                             c["name"], c["status"], c["detail"]])

    suite = ET.Element("testsuite", name="website-check", tests=str(len(checks)),
                       failures=str(counts["fail"]), skipped=str(counts["warn"]),
                       errors="0", timestamp=result["checked_at"])
    for c in checks:
        case = ET.SubElement(suite, "testcase", name=c["name"],
                             classname=result["final_url"])
        if c["status"] == "fail":
            ET.SubElement(case, "failure", message=c["detail"])
        elif c["status"] == "warn":
            ET.SubElement(case, "skipped", message="Warning: " + c["detail"])
    ET.ElementTree(suite).write(folder / "junit.xml", encoding="utf-8",
                                xml_declaration=True)
    return {"html": folder / "report.html", "json": folder / "result.json",
            "markdown": folder / "website-report.md",
            "csv": folder / "website-report.csv", "junit": folder / "junit.xml"}
