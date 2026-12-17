# Architecture: what works now, what does not (yet)

Plain words, no sales claims. This is a real, tested foundation that one
laptop or one small server can run. It is not a cloud platform, it has no
customers, no uptime record, and no compliance certification (no SOC 2,
no ISO, no GDPR audit). Anyone saying otherwise about this code is guessing.

## Works now, and is tested

- **Visual check** (`visual_qa_detector.py`): pixel comparison of two
  screenshots with Pillow. Not AI. A person decides if a change is a bug.
- **Capture, batch, watch, history** (`qa_features.py`): public-page
  screenshots with Edge/Chrome already on the computer (nothing installed,
  no login, no clicking), run folders with `result.json` + `meta.json`.
- **Website check** (`website_checks.py`): one public page's HTML as served
  — title, meta, headings, alt text, form labels, basic security headers,
  known page weight, and at most 20 rate-limited link checks. JavaScript is
  not run. Reports as HTML, JSON, Markdown, CSV and JUnit XML.
- **Platform core** (`platform_core.py`), SQLite from the standard library:
  - Config from `VISUAL_QA_*` environment variables; local mode
    (127.0.0.1) is the default, company mode only changes defaults.
  - Runs indexed from the folders on disk (folders stay the source of the
    reports), search, filters, dashboard totals and daily trends.
  - Accounts: salted PBKDF2-HMAC-SHA256 password hashes, session tokens and
    API keys stored only as SHA-256 hashes, project permissions
    (admin everything; viewer reads; editor writes), audit log.
  - Job queue in the database with retries and backoff, worker threads in
    the same process, recurring schedules that enqueue jobs.
  - Baseline versions: every approved baseline kept, the current
    `website-baselines/<project-page>/<size>.png` file the old code expects.
  - Structured JSON logs, health/metrics data, zip backup and a restore
    that refuses zip-slip paths, symlinks and surprise files.
- **Deployment files** (`Dockerfile`, `docker-compose.yml`): non-root
  container, one data volume, a basic healthcheck. Written carefully but
  **not yet built or run on a real server** — that first build is a real
  step someone still has to do and check.

## Honest limits of the current design

- **One process, one SQLite file.** Fine for one person or a small team on
  one server. It is not many servers sharing work, and SQLite on a network
  drive is a bad idea.
- **Schedules only run while the app runs.** Laptop off = no checks. The
  optional Windows logon task helps; it is not a cloud cron.
- **No browser in the Docker image**, so website screenshot capture does
  not work in the container. Local mode uses the Edge/Chrome already
  installed. There is no real-device farm and no phone emulation beyond
  window size.
- **URL safety is good, not perfect.** Typed addresses, redirects, links
  and assets are checked for public http/https and DNS answers are rejected
  if private, with byte caps and timeouts. DNS is resolved again when
  connecting, so a hostile DNS server changing its answer in between (DNS
  rebinding) is not fully stopped. Fine for checking pages you choose;
  a public service taking strangers' URLs would need more work.
- **Accounts are a foundation, not a security review.** No email reset, no
  two-factor login, no single sign-on, no rate limiting of login attempts
  in the core, and nobody independent has audited any of it. HTTPS must
  come from a reverse proxy in front; the app itself speaks plain HTTP.
- **Scores are simple counts.** The website score is these checks counted
  (warning = half). It is not a Google, Lighthouse or accessibility score,
  and the security-header check is presence only, not a security audit.

## The later path, if real users and money ever arrive

None of this is implemented. It is the known shape of the work, in order:

1. **Paid hosting and HTTPS**: one small cloud server, reverse proxy,
   domain, backups copied off the server. Still SQLite; that is enough
   for a long time.
2. **A security review by someone else**, login rate limiting, password
   reset by email, and only then strangers' accounts.
3. **Split the pieces when one server is truly too small**: stateless app
   copies behind a load balancer, Postgres instead of SQLite, object
   storage (S3-style) for screenshots and reports, a real queue, and
   separate worker machines with browsers for capture.
4. **Real devices** only by paying a device-farm provider; nobody builds
   that alone in Python.

Each step costs money every month and needs users who justify it. The
current code is deliberately shaped so step 1 is easy and step 3 is
possible, but shaping is not the same as having done it.
