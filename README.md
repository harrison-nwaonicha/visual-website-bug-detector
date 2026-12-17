# Visual Website Bug Detector v3

A real Python QA tool that grew in three steps: compare two screenshots,
then capture/batch/history, then a company-level **foundation** — accounts,
project permissions, queued jobs, schedules, a dashboard, a CLI for CI and
backups. Foundation is the honest word. It has no customers, no paid cloud,
no real devices and no independent security review. The split between
"works now" and "needs money and people" is at the end, and in
`deploy/ARCHITECTURE.md`.

## Use the real tool first

**Double-click `START-HERE.bat`.**

It installs Pillow if needed, starts Python on your Acer, and opens the tool
in your browser. Keep the black Python window open while you use it. No
account, nothing uploaded, this computer only (`127.0.0.1`).

1. Choose any real **before** screenshot.
2. Choose any real **after** screenshot.
3. Press **RUN THE CHECK**.
4. See the numbered boxes, before/after slider, heatmap and full report.

Reports are saved in `runs\`. The first screen stays simple. Open
**Check settings** only if you want:

- **Pass/fail:** pass if 1% or less changed, or choose your own limit.
- **Align:** correct one small whole-page shift first (up to 16 pixels each
  way), for "the page scrolled a bit". Off unless you tick it, and the shift
  found is written in the report.
- **Ignore areas:** skip a date, advert or moving banner. One line each:
  `x,y,width,height:Name`, for example `0,0,1366,90:Top banner`.
- **Project and check names:** so history stays organised.

Every report also carries plain-maths evidence: SSIM similarity, a pHash
distance, and per-area size and density. None of it proves a bug. A box
means pixels changed; you decide.

## More tools

### Website capture

Uses **Edge or Chrome already on your computer**. It installs nothing. If
neither is found, it says so plainly and screenshot checks still work.

1. Type a **public** website address. No login, no passwords, no clicking.
2. Choose desktop, phone, tablet, long, both, or all four.
3. Press **1. SAVE BASELINE** when the page looks good.
4. Later, with the same project and page name, press
   **2. CAPTURE AGAIN AND CHECK**.

Honest limits: normal sizes are the top screen. A **long** size is a tall
4,000-pixel browser window, **not true full-page stitching** — lazy pictures
may not load and sticky bars can look odd. Sizes are window sizes, not a real
phone or tablet. Cookie banners, adverts and dates can make changes; use an
ignore area. Every baseline version is kept: approve the latest captured
check as the new baseline, or roll back, and nothing is overwritten.

**Capture on the Acer is still untested by Harry.** The headless mechanism
and the code are tested, but Edge/Chrome on that laptop, with a real public
site, is a check only that laptop can do.

### Website QA check

One public page's HTML as served: title, meta, headings, image alt text,
form labels, basic security headers, known page weight, duplicate ids and at
most 20 rate-limited link checks. **JavaScript is not run** and no login is
used. The score is just these checks counted (warning = half) — not a Google,
accessibility or security audit. It runs as a background job with retries,
and history shows the score out of 100, never a made-up percent changed.

Private, local and login-in-the-address URLs are refused, including
redirects, links and DNS answers that point somewhere private. Known limit:
DNS is checked, then resolved again when connecting, so hostile DNS rebinding
is not fully stopped. Fine for pages you choose; a public service taking
strangers' addresses would need more work.

### Dashboard, history, decisions

Totals, a runs-per-day chart, and every run searchable by words, result and
type. Old run folders are indexed into SQLite on start; the folders stay the
source of the reports. For each run choose **Bug**, **Normal change** or
**Needs a look**, add a note, and open the HTML report, bug report
(`.md`/`.csv`) or `junit.xml`.

### Batch, watch, schedules, jobs, backup

- **Batch:** same file names are paired, up to 30 pairs, one summary.
- **Watch:** drop screenshots into `watch-folder\`, each is checked.
- **Schedules:** repeat a website QA check every N minutes (minimum 5).
  **They only run while the app is open.** Laptop off means no check. The
  optional Windows logon files help; they are not a cloud cron.
- **Jobs:** queued, running, done or failed, with tries and the real error.
  A job left `running` by a crash stays visible; it is not silently re-run.
- **Backup:** one zip with the database, runs and baselines. It holds
  password **hashes**, never plain passwords — keep it private anyway.

## Command line and CI

```powershell
py qa_cli.py compare before.png after.png --max-change 1 --align
py qa_cli.py compare before.png after.png --config qa.toml
py qa_cli.py website https://example.com --project Shop
py qa_cli.py health
py qa_cli.py status
py qa_cli.py backup
py qa_cli.py restore visual-qa-backup.zip --target restored-data
```

Exit codes: `0` pass, `1` a check failed, `2` usage/file/safety error.
`junit.xml` is written next to every report, so a CI runner can read it.
Config files are JSON or TOML (`threshold`, `max_change`, `align`,
`anti_alias`, `ignore`, `out`); an unknown key is an error, so a typo cannot
quietly change what a test checked. Restore refuses unsafe zip paths and
will not overwrite existing data unless `--force` is said on purpose.
Website checks are public only — there is no private-address flag.

In company mode, CI can also call the app with an API key:
`Authorization: Bearer <key>`. Keys are shown once and stored only as
hashes. Keep them in the CI secret store, never in GitHub.

## Company mode

Local mode is the default. Company mode is for one small server, and it is
**not** safe to just expose to the internet. Read `deploy/RUNBOOK.md` first:
HTTPS reverse proxy in front, accounts, backups off the server.

```sh
python qa_cli.py create-user harry --role admin   # password typed hidden
python qa_cli.py create-user sam --role editor
python qa_cli.py grant sam "Shop" editor
VISUAL_QA_MODE=company python app.py
```

There is no web sign-up and no web bootstrap: with no accounts, the app says
to create the first admin with `qa_cli.py`, on the server. What is enforced:

- The page and `/health` are public. Everything else — APIs, reports,
  baselines, `/metrics` — needs a session cookie or a Bearer API key.
- Passwords are salted PBKDF2 hashes; session tokens and API keys are stored
  only as hashes. The cookie is HttpOnly, SameSite=Strict, and Secure behind
  an HTTPS proxy. Cookie writes need a CSRF header. Failed logins are rate
  limited in memory.
- Admin sees everything. Anyone else needs a grant per project: viewer
  reads, editor reads and writes. History, dashboard, jobs, schedules and
  report files are all filtered the same way. Users, grants, audit, metrics
  and backup are admin only. Important actions go in the audit log.
- Uploads are capped by `VISUAL_QA_MAX_UPLOAD_MB` per picture, and the whole
  JSON request is capped too (base64 makes a picture about a third bigger on
  the wire). Passwords, tokens and keys are never logged.

What company mode does **not** have: email password reset, two-factor login,
single sign-on, HTTPS by itself, or an independent security review. Accounts
are a tested foundation, not a security audit.

Settings are `VISUAL_QA_*` environment variables — mode, host, port, data
dir, database, logs, workers, upload cap, session hours. The table is in
`deploy/RUNBOOK.md`. `Dockerfile` and `docker-compose.yml` describe one
non-root container with one data volume; **Docker has not been built or run
yet**, and the image has no browser, so website screenshot capture does not
work inside it. Screenshot comparison and HTML checks do.

## The honest truth

This is **not AI**. It is not machine learning, it does no OCR, and it does
not use a camera. It is **pixel comparison** plus plain maths: SSIM, a DCT
perceptual hash, and a small whole-page shift search. It does not replace
Playwright, Percy, a browser test suite, or a human tester — it has no
clicking, no login, no flows, no real devices and no rendering farm. What it
does well is small and explainable: two screenshots in, boxed evidence and a
report out, kept organised.

Best results: same page, same browser size, same zoom, same scroll place,
PNG if you can. Dates, adverts, videos and moving banners can make red
boxes. Nearby changes can join into one box. A pass only means change was
under your limit — a tiny wrong price can still pass, so look at the boxes.

## Old example only

`demo/report.html` is a fake shop page made by Python with three changes in
the second picture. It is a demo, kept separate. The main app checks your
real screenshots. Remake it with `py make_demo.py`.

## Tests

```powershell
py -m unittest -v
```

64 tests, no public internet: the detector and its v3 maths, capture code
with a fake browser runner, website checks against a local fixture, the
SQLite store, accounts, jobs, schedules, baselines, backup/restore, the app
APIs in local and company mode (permissions, CSRF, API keys, audit, login
rate limit) and the CLI. The app's website job is tested with the network
fetch patched in-process, so the queue and reports are real and the fetch is
the only fake part.

Untested, said plainly: capture with Edge/Chrome on Harry's Acer, the Docker
image, any real server, real users, and load beyond one small machine.

## Works now vs needs money and people

**Works now, and is tested:** everything above, on one laptop or one small
server. One process, one SQLite file, worker threads in the same app.

**Needs paid cloud, real devices, a security review, users and support —
none of it implemented:** hosting and a domain with HTTPS, backups copied
off the server, someone else's security review before strangers get
accounts, password reset and two-factor login, then only if real users
justify it, Postgres, object storage, a real queue, browser workers and a
paid device farm. Plus the unglamorous half: support, uptime, billing,
privacy and compliance work. Each step costs money every month. The code is
shaped so the first step is easy; shaping is not having done it.

## Why this is a good QA project

> I built a Python visual regression tool. It compares screenshots or
> captures public pages, aligns a small scroll shift, skips moving areas,
> gives pass/fail with SSIM and pHash evidence, checks a page's HTML, keeps
> history in SQLite, runs queued and scheduled checks, exports bug reports
> and JUnit for CI, and has accounts with project permissions for a small
> team. It is pixel comparison, not AI, and I can explain every part.

## Files

- `START-HERE.bat` — one-click start on Windows, unchanged
- `app.py` — the app, UI, APIs, company security, worker
- `visual_qa_detector.py` — pixel detector, align, SSIM, pHash, JUnit, config
- `qa_features.py` — capture sizes, batch, history folders, bug reports
- `website_checks.py` — one public page's HTML check
- `platform_core.py` — config, SQLite, accounts, jobs, schedules, backup
- `qa_cli.py` — CI checks, users, grants, API keys, backup/restore, health
- `deploy/ARCHITECTURE.md`, `deploy/RUNBOOK.md` — what it is, how to run it
- `Dockerfile`, `docker-compose.yml` — one small server, not yet built
- `test_*.py` — 64 tests · `requirements.txt` — Pillow only
- `runs/`, `website-baselines/`, `watch-folder/`, `visual-qa.db`, `logs/`
