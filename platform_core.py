"""Platform foundation v3: config, SQLite store, accounts, jobs, schedules.

Honest scope, in plain words. This is a real, tested foundation one computer
or one small server can run: a SQLite database (standard library, nothing to
install), user accounts with salted PBKDF2 password hashes, hashed session
tokens and API keys, project permissions, an audit log, a background job
queue with retries, recurring schedules, baseline versions, JSON logs and
zip backup/restore. It is NOT a cloud platform: there is no paid hosting,
no Postgres, no object storage, no real-device farm, no uptime promise and
no compliance certification. deploy/ARCHITECTURE.md separates what works
now from that later, paid, path.

Local mode stays the easy default: 127.0.0.1, files next to the app, no
account needed unless the app asks for one. Run folders on disk stay the
source of the reports themselves; the database indexes them so history,
search and dashboards stay fast as runs grow.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import threading
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

from qa_features import DECISIONS, clean_text, read_json, run_info, slug, validate_public_url

ROLES = ("admin", "editor", "viewer")
SCHEMA_VERSION = 1
_PBKDF2_ROUNDS = 240_000


def _now(moment=None) -> str:
    return (moment or datetime.now()).isoformat(timespec="seconds")


# --------------------------------------------------------------------- config
@dataclass(frozen=True)
class Config:
    mode: str            # "local" (default, one computer) or "company"
    host: str
    port: int
    root: Path
    data_dir: Path
    db_path: Path
    runs_dir: Path
    baselines_dir: Path
    log_path: Path
    workers: int
    max_upload_bytes: int
    session_hours: int

    def as_dict(self):
        return {k: str(v) if isinstance(v, Path) else v for k, v in asdict(self).items()}


def load_config(root, env=None) -> Config:
    """Settings from VISUAL_QA_* environment variables, local defaults first.

    VISUAL_QA_MODE local|company · VISUAL_QA_HOST · VISUAL_QA_PORT (8765) ·
    VISUAL_QA_DATA_DIR (default: the app folder, so existing runs/ and
    website-baselines/ keep working) · VISUAL_QA_DB_PATH · VISUAL_QA_LOG_PATH ·
    VISUAL_QA_WORKERS (1-8) · VISUAL_QA_MAX_UPLOAD_MB (25) ·
    VISUAL_QA_SESSION_HOURS (24). Company mode only changes the default bind
    address to 0.0.0.0; putting it on a network still needs the reverse
    proxy, HTTPS and accounts described in deploy/RUNBOOK.md.
    """
    root, env = Path(root), os.environ if env is None else env

    def number(name, fallback, low, high):
        raw = env.get(name, "")
        if not str(raw).strip():
            return fallback
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{name} must be a whole number, not {raw!r}.") from None
        return max(low, min(value, high))

    def path(name, fallback):
        raw = str(env.get(name, "")).strip()
        if not raw:
            return fallback
        chosen = Path(raw).expanduser()
        return chosen if chosen.is_absolute() else root / chosen

    mode = str(env.get("VISUAL_QA_MODE", "local")).strip().lower()
    if mode not in ("local", "company"):
        raise ValueError("VISUAL_QA_MODE must be 'local' or 'company'.")
    port = number("VISUAL_QA_PORT", 8765, 1, 65535)
    data = path("VISUAL_QA_DATA_DIR", root)
    return Config(
        mode=mode,
        host=str(env.get("VISUAL_QA_HOST", "")).strip()
             or ("0.0.0.0" if mode == "company" else "127.0.0.1"),
        port=port, root=root, data_dir=data,
        db_path=path("VISUAL_QA_DB_PATH", data / "visual-qa.db"),
        runs_dir=data / "runs", baselines_dir=data / "website-baselines",
        log_path=path("VISUAL_QA_LOG_PATH", data / "logs" / "visual-qa.jsonl"),
        workers=number("VISUAL_QA_WORKERS", 2 if mode == "company" else 1, 1, 8),
        max_upload_bytes=number("VISUAL_QA_MAX_UPLOAD_MB", 25, 1, 500) * 1024 * 1024,
        session_hours=number("VISUAL_QA_SESSION_HOURS", 24, 1, 24 * 30))


def log_event(log_path, event, **fields):
    """Append one structured JSON line. Never log passwords or tokens."""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"time": _now(), "event": str(event), **fields}, default=str)
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    return line


# --------------------------------------------------------------------- schema
_MIGRATIONS = [(1, """
CREATE TABLE IF NOT EXISTS projects(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, slug TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, project_id INTEGER REFERENCES projects(id),
  project TEXT, name TEXT, kind TEXT, url TEXT, created TEXT, status TEXT,
  change_percent REAL, boxes INTEGER, max_change_percent REAL, score REAL,
  decision TEXT, note TEXT, report TEXT, folder TEXT, updated TEXT);
CREATE INDEX IF NOT EXISTS runs_created ON runs(created DESC);
CREATE INDEX IF NOT EXISTS runs_project ON runs(project);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL COLLATE NOCASE,
  password_hash TEXT NOT NULL, role TEXT NOT NULL, created TEXT,
  disabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  token_hash TEXT UNIQUE NOT NULL, created TEXT, expires TEXT,
  revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS project_members(
  project_id INTEGER NOT NULL REFERENCES projects(id),
  user_id INTEGER NOT NULL REFERENCES users(id), role TEXT NOT NULL,
  PRIMARY KEY(project_id, user_id));
CREATE TABLE IF NOT EXISTS api_keys(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT, prefix TEXT, key_hash TEXT UNIQUE NOT NULL, created TEXT,
  last_used TEXT, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY, created TEXT, actor TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT, status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
  run_after TEXT, result TEXT, error TEXT, created TEXT, updated TEXT);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, run_after, id);
CREATE TABLE IF NOT EXISTS schedules(
  id INTEGER PRIMARY KEY, name TEXT, project TEXT, url TEXT, kind TEXT,
  interval_minutes INTEGER NOT NULL, next_run TEXT, last_run TEXT,
  enabled INTEGER NOT NULL DEFAULT 1, created TEXT);
CREATE TABLE IF NOT EXISTS baselines(
  id INTEGER PRIMARY KEY, project_page TEXT NOT NULL, size TEXT NOT NULL,
  version INTEGER NOT NULL, path TEXT, note TEXT, created TEXT,
  UNIQUE(project_page, size, version));
""")]


def _hash_password(password, salt=None, rounds=_PBKDF2_ROUNDS):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", str(password).encode(), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"


def _password_matches(password, stored):
    try:
        _kind, rounds, salt, _digest = str(stored).split("$")
        candidate = _hash_password(password, bytes.fromhex(salt), int(rounds))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, str(stored))


def _token_hash(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


class Store:
    """Thread-safe SQLite store. One connection per thread, WAL journal,
    a write lock so an old laptop and many app threads never fight."""

    def __init__(self, db_path, baselines_dir=None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.baselines_dir = (Path(baselines_dir) if baselines_dir
                              else self.db_path.parent / "website-baselines")
        self._local, self._write = threading.local(), threading.RLock()
        self._migrate()

    def _conn(self):
        if not hasattr(self._local, "conn"):
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.executescript("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;"
                               "PRAGMA busy_timeout=5000;")
            self._local.conn = conn
        return self._local.conn

    def _migrate(self):
        with self._write, self._conn() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS schema_meta("
                         "key TEXT PRIMARY KEY, value TEXT)")
            row = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
            current = int(row["value"]) if row else 0
            for version, ddl in _MIGRATIONS:
                if version > current:
                    conn.executescript(ddl)
                    current = version
            conn.execute("INSERT INTO schema_meta(key,value) VALUES('version',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (str(current),))

    def schema_version(self):
        row = self._conn().execute(
            "SELECT value FROM schema_meta WHERE key='version'").fetchone()
        return int(row["value"]) if row else 0

    def _one(self, sql, args=()):
        row = self._conn().execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql, args=()):
        return [dict(r) for r in self._conn().execute(sql, args).fetchall()]

    # -------------------------------------------------------------- projects
    def ensure_project(self, name):
        name = clean_text(name, "My project")
        with self._write, self._conn() as conn:
            conn.execute("INSERT OR IGNORE INTO projects(name,slug,created) VALUES(?,?,?)",
                         (name, slug(name), _now()))
        return self._one("SELECT * FROM projects WHERE name=?", (name,))["id"]

    def list_projects(self):
        return self._all(
            "SELECT p.id,p.name,p.slug,p.created,COUNT(r.id) AS runs FROM projects p "
            "LEFT JOIN runs r ON r.project_id=p.id GROUP BY p.id ORDER BY p.name")

    # ------------------------------------------------------------------ runs
    def record_run(self, folder, root):
        """Index one run folder (screenshot or website check). Idempotent.

        Returns the run dict, or None when the folder has no result.json.
        Website checks keep change_percent as None and carry their score,
        so a website run is never shown as a fake '0% changed' screenshot.
        """
        folder = Path(folder)
        try:
            info = run_info(folder, Path(root))
        except ValueError:  # data dir outside the app root: report stays /runs/...
            info = run_info(folder, folder.parent.parent)
        if not info:
            return None
        result = read_json(folder / "result.json")
        website = "checks" in result and "score" in result
        info.update(score=result.get("score") if website else None,
                    folder=str(folder))
        if website:
            info["change_percent"], info["boxes"] = None, 0
            info["kind"] = info["kind"] if info["kind"] != "check" else "website-check"
        project_id = self.ensure_project(info["project"])
        with self._write, self._conn() as conn:
            conn.execute(
                "INSERT INTO runs(id,project_id,project,name,kind,url,created,status,"
                "change_percent,boxes,max_change_percent,score,decision,note,report,"
                "folder,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET project_id=excluded.project_id,"
                "project=excluded.project,name=excluded.name,kind=excluded.kind,"
                "url=excluded.url,created=excluded.created,status=excluded.status,"
                "change_percent=excluded.change_percent,boxes=excluded.boxes,"
                "max_change_percent=excluded.max_change_percent,score=excluded.score,"
                "decision=excluded.decision,note=excluded.note,report=excluded.report,"
                "folder=excluded.folder,updated=excluded.updated",
                (info["id"], project_id, info["project"], info["name"], info["kind"],
                 info["url"], info["created"], info["status"], info["change_percent"],
                 info["boxes"], info["max_change_percent"], info["score"],
                 info["decision"], info["note"], info["report"], str(folder), _now()))
        return self.get_run(info["id"])

    def sync_runs(self, runs_folder, root):
        """Migrate/index every existing run folder. Safe to run every start."""
        runs_folder = Path(runs_folder)
        seen = recorded = 0
        if runs_folder.exists():
            for folder in sorted(p for p in runs_folder.iterdir() if p.is_dir()):
                seen += 1
                if self.record_run(folder, root):
                    recorded += 1
        return {"seen": seen, "recorded": recorded}

    @staticmethod
    def _run_dict(row):
        if not row:
            return None
        row.pop("project_id", None)
        row.pop("updated", None)
        row["decision_label"] = DECISIONS.get(row.get("decision"), "Needs a look")
        return row

    def get_run(self, run_id):
        return self._run_dict(self._one("SELECT * FROM runs WHERE id=?", (str(run_id),)))

    def list_runs(self, search="", project="", status="", kind="", limit=200):
        """Same keys as qa_features.history(), plus score and folder."""
        where, args = ["1=1"], []
        if search:
            where.append("(name LIKE ? OR project LIKE ? OR url LIKE ? OR id LIKE ?)")
            args += [f"%{search}%"] * 4
        for column, value in (("project", project), ("status", status), ("kind", kind)):
            if value:
                where.append(f"{column}=?")
                args.append(value)
        args.append(max(1, min(int(limit), 1000)))
        return [self._run_dict(r) for r in self._all(
            f"SELECT * FROM runs WHERE {' AND '.join(where)} "
            "ORDER BY created DESC, id DESC LIMIT ?", args)]

    def update_run_decision(self, run_id, decision, note=""):
        """Save a tester decision in the database and the folder's meta.json,
        so the two never disagree. (The app may still call
        qa_features.set_decision first to refresh the bug report.)"""
        if decision not in DECISIONS:
            raise ValueError("Choose bug, normal change, or needs a look.")
        run = self.get_run(run_id)
        if not run:
            raise ValueError("That run is not in the database.")
        note = clean_text(note, "", 1000)
        with self._write, self._conn() as conn:
            conn.execute("UPDATE runs SET decision=?,note=?,updated=? WHERE id=?",
                         (decision, note, _now(), str(run_id)))
        meta_path = Path(run["folder"]) / "meta.json"
        if meta_path.parent.is_dir():
            meta = read_json(meta_path)
            meta.update(decision=decision, note=note)
            meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return self.get_run(run_id)

    set_decision_db = update_run_decision  # friendly alias

    def dashboard(self, days=14):
        totals = self._one(
            "SELECT COUNT(*) runs, SUM(status='PASS') passed, SUM(status='FAIL') failed,"
            " SUM(status='No limit') no_limit, SUM(decision='bug') bugs,"
            " SUM(decision='needs_look') needs_look FROM runs")
        since = (datetime.now() - timedelta(days=max(1, int(days)) - 1)).date().isoformat()
        return {
            "totals": {k: v or 0 for k, v in totals.items()},
            "projects": self.list_projects(),
            "kinds": {r["kind"]: r["n"] for r in self._all(
                "SELECT kind,COUNT(*) n FROM runs GROUP BY kind")},
            "trends": self._all(
                "SELECT substr(created,1,10) day, COUNT(*) runs,"
                " SUM(status='PASS') passed, SUM(status='FAIL') failed FROM runs "
                "WHERE substr(created,1,10)>=? GROUP BY day ORDER BY day", (since,)),
            "jobs": {r["status"]: r["n"] for r in self._all(
                "SELECT status,COUNT(*) n FROM jobs GROUP BY status")},
            "recent": self.list_runs(limit=10)}

    # ------------------------------------------------------------------ auth
    @staticmethod
    def _public_user(row):
        return ({k: row[k] for k in ("id", "username", "role", "created")}
                if row else None)

    def create_user(self, username, password, role="viewer"):
        username = str(username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{3,40}", username):
            raise ValueError("Username: 3-40 letters, numbers, dot, dash or underscore.")
        if len(str(password or "")) < 8:
            raise ValueError("Password must be at least 8 characters.")
        if role not in ROLES:
            raise ValueError("Role must be admin, editor or viewer.")
        try:
            with self._write, self._conn() as conn:
                conn.execute("INSERT INTO users(username,password_hash,role,created) "
                             "VALUES(?,?,?,?)",
                             (username, _hash_password(password), role, _now()))
        except sqlite3.IntegrityError:
            raise ValueError("That username is already taken.") from None
        self.audit(username, "user.created", f"role={role}")
        return self._public_user(self._one("SELECT * FROM users WHERE username=?", (username,)))

    def verify_user(self, username, password):
        row = self._one("SELECT * FROM users WHERE username=? AND disabled=0",
                        (str(username or "").strip(),))
        if not row:  # spend the same hashing time, so timing reveals nothing
            _hash_password(password, b"\0" * 16)
            return None
        return self._public_user(row) if _password_matches(password, row["password_hash"]) else None

    def get_user(self, user_id):
        return self._public_user(self._one("SELECT * FROM users WHERE id=?", (int(user_id),)))

    def list_users(self):
        return [self._public_user(r) for r in self._all("SELECT * FROM users ORDER BY username")]

    def create_session(self, user_id, hours=24, now=None):
        """Return the raw token once; only its SHA-256 hash is stored."""
        if not self.get_user(user_id):
            raise ValueError("No such user.")
        token = secrets.token_urlsafe(32)
        start = now or datetime.now()
        with self._write, self._conn() as conn:
            conn.execute("INSERT INTO sessions(user_id,token_hash,created,expires) "
                         "VALUES(?,?,?,?)", (int(user_id), _token_hash(token), _now(start),
                                             _now(start + timedelta(hours=float(hours)))))
        return token

    def verify_session(self, token, now=None):
        row = self._one(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=? AND s.revoked=0 AND s.expires>? AND u.disabled=0",
            (_token_hash(token), _now(now)))
        return self._public_user(row)

    def revoke_session(self, token):
        with self._write, self._conn() as conn:
            changed = conn.execute("UPDATE sessions SET revoked=1 WHERE token_hash=?",
                                   (_token_hash(token),)).rowcount
        return bool(changed)

    def grant_project(self, user_id, project, role="viewer"):
        if role not in ("editor", "viewer"):
            raise ValueError("Project role must be editor or viewer (admins already see all).")
        if not self.get_user(user_id):
            raise ValueError("No such user.")
        project_id = self.ensure_project(project)
        with self._write, self._conn() as conn:
            conn.execute("INSERT INTO project_members(project_id,user_id,role) VALUES(?,?,?) "
                         "ON CONFLICT(project_id,user_id) DO UPDATE SET role=excluded.role",
                         (project_id, int(user_id), role))
        self.audit(str(user_id), "project.granted", f"{project}:{role}")
        return {"project": clean_text(project, "My project"), "user_id": int(user_id), "role": role}

    def check_permission(self, user_id, project, write=False):
        """Admin: everything. Anyone else needs a project grant:
        viewer reads, editor reads and writes. No grant, no access."""
        user = self.get_user(user_id) if user_id else None
        if not user:
            return False
        if user["role"] == "admin":
            return True
        row = self._one(
            "SELECT m.role FROM project_members m JOIN projects p ON p.id=m.project_id "
            "WHERE m.user_id=? AND p.name=?", (int(user_id), clean_text(project, "My project")))
        return bool(row) and (row["role"] == "editor" or not write)

    def create_api_key(self, user_id, name="API key"):
        """Return the key ONCE (only prefix + hash are stored). Show it, then
        it can never be read back; a lost key is revoked and replaced."""
        if not self.get_user(user_id):
            raise ValueError("No such user.")
        key = "vqa_" + secrets.token_urlsafe(24)
        with self._write, self._conn() as conn:
            cursor = conn.execute(
                "INSERT INTO api_keys(user_id,name,prefix,key_hash,created) VALUES(?,?,?,?,?)",
                (int(user_id), clean_text(name, "API key"), key[:12], _token_hash(key), _now()))
            key_id = cursor.lastrowid
        self.audit(str(user_id), "api_key.created", clean_text(name, "API key"))
        return {"id": key_id, "name": clean_text(name, "API key"),
                "prefix": key[:12], "key": key}

    def verify_api_key(self, key):
        row = self._one(
            "SELECT u.*, k.id AS key_id FROM api_keys k JOIN users u ON u.id=k.user_id "
            "WHERE k.key_hash=? AND k.revoked=0 AND u.disabled=0", (_token_hash(key),))
        if not row:
            return None
        with self._write, self._conn() as conn:
            conn.execute("UPDATE api_keys SET last_used=? WHERE id=?", (_now(), row["key_id"]))
        return self._public_user(row)

    def revoke_api_key(self, key_id, user_id=None):
        sql, args = "UPDATE api_keys SET revoked=1 WHERE id=?", [int(key_id)]
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(int(user_id))
        with self._write, self._conn() as conn:
            return bool(conn.execute(sql, args).rowcount)

    def list_api_keys(self, user_id):
        return self._all("SELECT id,name,prefix,created,last_used,revoked FROM api_keys "
                         "WHERE user_id=? ORDER BY id", (int(user_id),))

    def audit(self, actor, action, detail=""):
        with self._write, self._conn() as conn:
            conn.execute("INSERT INTO audit_log(created,actor,action,detail) VALUES(?,?,?,?)",
                         (_now(), str(actor)[:80], str(action)[:80], str(detail)[:500]))

    def list_audit(self, limit=100):
        return self._all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                         (max(1, min(int(limit), 1000)),))

    # ------------------------------------------------------------------ jobs
    def enqueue_job(self, kind, payload=None, max_attempts=3, run_after=None):
        with self._write, self._conn() as conn:
            cursor = conn.execute(
                "INSERT INTO jobs(kind,payload,status,max_attempts,run_after,created,updated) "
                "VALUES(?,?,'queued',?,?,?,?)",
                (str(kind), json.dumps(payload or {}), max(1, min(int(max_attempts), 10)),
                 _now(run_after), _now(), _now()))
            return cursor.lastrowid

    @staticmethod
    def _job_dict(row):
        if not row:
            return None
        row["payload"] = json.loads(row["payload"] or "{}")
        row["result"] = json.loads(row["result"]) if row["result"] else None
        return row

    def get_job(self, job_id):
        return self._job_dict(self._one("SELECT * FROM jobs WHERE id=?", (int(job_id),)))

    def list_jobs(self, status="", limit=100):
        rows = self._all("SELECT * FROM jobs WHERE (?='' OR status=?) ORDER BY id DESC LIMIT ?",
                         (status, status, max(1, min(int(limit), 1000))))
        return [self._job_dict(r) for r in rows]

    def claim_job(self, now=None):
        """Atomically take the oldest due job (safe with several workers)."""
        with self._write, self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM jobs WHERE status='queued' AND run_after<=? "
                "ORDER BY id LIMIT 1", (_now(now),)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE jobs SET status='running',attempts=attempts+1,updated=? "
                         "WHERE id=?", (_now(now), row["id"]))
            job_id = row["id"]
        return self.get_job(job_id)

    def run_once(self, handlers, now=None):
        """Run one due job through handlers[kind](payload) -> JSON-able result.

        Deterministic (pass `now` in tests; no sleeping). A failure retries
        with backoff (10s, 20s, 40s... capped at 5 minutes) until
        max_attempts, then the job is 'failed' with the error kept. An
        unknown kind fails at once: retrying cannot invent a handler.
        Returns the finished/retried job, or None when nothing is due.
        """
        moment = now or datetime.now()
        job = self.claim_job(moment)
        if not job:
            return None
        handler = (handlers or {}).get(job["kind"])
        error = None
        if handler is None:
            error, permanent = f"No handler for job kind {job['kind']!r}.", True
        else:
            try:
                result = handler(job["payload"]) or {}
                with self._write, self._conn() as conn:
                    conn.execute("UPDATE jobs SET status='done',result=?,error=NULL,updated=? "
                                 "WHERE id=?", (json.dumps(result, default=str),
                                                _now(moment), job["id"]))
                return self.get_job(job["id"])
            except Exception as problem:  # a job failing must not kill the worker
                error, permanent = f"{type(problem).__name__}: {problem}"[:500], False
        if permanent or job["attempts"] >= job["max_attempts"]:
            status, run_after = "failed", job["run_after"]
        else:
            status = "queued"
            run_after = _now(moment + timedelta(seconds=min(300, 5 * 2 ** job["attempts"])))
        with self._write, self._conn() as conn:
            conn.execute("UPDATE jobs SET status=?,run_after=?,error=?,updated=? WHERE id=?",
                         (status, run_after, error, _now(moment), job["id"]))
        return self.get_job(job["id"])

    # -------------------------------------------------------------- schedules
    def create_schedule(self, name, url, project="My project", interval_minutes=1440,
                        kind="website-check", start=None):
        """Recurring check. First run is due now unless `start` is given;
        the minimum interval is 5 minutes, to stay polite to other sites."""
        url = validate_public_url(url)
        interval = max(5, min(int(interval_minutes), 60 * 24 * 30))
        with self._write, self._conn() as conn:
            cursor = conn.execute(
                "INSERT INTO schedules(name,project,url,kind,interval_minutes,next_run,created) "
                "VALUES(?,?,?,?,?,?,?)",
                (clean_text(name, "Scheduled check"), clean_text(project, "My project"),
                 url, str(kind), interval, _now(start), _now()))
            schedule_id = cursor.lastrowid
        self.ensure_project(project)
        return self._one("SELECT * FROM schedules WHERE id=?", (schedule_id,))

    def list_schedules(self):
        return self._all("SELECT * FROM schedules ORDER BY id")

    def delete_schedule(self, schedule_id):
        with self._write, self._conn() as conn:
            return bool(conn.execute("DELETE FROM schedules WHERE id=?",
                                     (int(schedule_id),)).rowcount)

    def set_schedule_enabled(self, schedule_id, enabled=True):
        with self._write, self._conn() as conn:
            return bool(conn.execute("UPDATE schedules SET enabled=? WHERE id=?",
                                     (1 if enabled else 0, int(schedule_id))).rowcount)

    def due_schedules(self, now=None):
        return self._all("SELECT * FROM schedules WHERE enabled=1 AND next_run<=? ORDER BY id",
                         (_now(now),))

    def mark_schedule_run(self, schedule_id, now=None):
        moment = now or datetime.now()
        row = self._one("SELECT * FROM schedules WHERE id=?", (int(schedule_id),))
        if not row:
            raise ValueError("No such schedule.")
        with self._write, self._conn() as conn:
            conn.execute("UPDATE schedules SET last_run=?,next_run=? WHERE id=?",
                         (_now(moment),
                          _now(moment + timedelta(minutes=row["interval_minutes"])),
                          int(schedule_id)))
        return self._one("SELECT * FROM schedules WHERE id=?", (int(schedule_id),))

    def enqueue_due_schedules(self, now=None):
        """Turn every due schedule into a queued job and move its next run.
        The app's worker loop calls this; nothing runs while the app is off."""
        made = []
        for schedule in self.due_schedules(now):
            made.append(self.enqueue_job(schedule["kind"], {
                "url": schedule["url"], "project": schedule["project"],
                "name": schedule["name"], "schedule_id": schedule["id"]}))
            self.mark_schedule_run(schedule["id"], now)
        return made

    # -------------------------------------------------------------- baselines
    def _baseline_folder(self, project_page):
        return self.baselines_dir / slug(project_page, "page")

    def list_baseline_versions(self, project_page, size=None):
        rows = self._all("SELECT * FROM baselines WHERE project_page=? AND (? IS NULL OR size=?) "
                         "ORDER BY size, version",
                         (slug(project_page, "page"), size, size))
        return rows

    def save_baseline_version(self, project_page, size, source, note="", approve=True):
        """Keep every baseline, never overwrite history.

        The picture is copied to website-baselines/<project-page>/versions/
        <size>-v<N>.png. With approve=True (default) it also becomes the
        current <size>.png, exactly where the existing capture/check code
        already looks. A pre-v3 current baseline with no versions yet is
        archived as v1 first, so upgrading loses nothing.
        """
        project_page, size = slug(project_page, "page"), slug(size, "desktop")
        source = Path(source)
        if not source.is_file():
            raise ValueError("That baseline picture does not exist.")
        if source.suffix.lower() != ".png":
            raise ValueError("Baselines are PNG screenshots.")
        folder = self._baseline_folder(project_page)
        (folder / "versions").mkdir(parents=True, exist_ok=True)
        current = folder / f"{size}.png"
        if current.is_file() and not self.list_baseline_versions(project_page, size) \
                and source.resolve() != current.resolve():
            self._add_version(project_page, size, current, "Archived pre-v3 baseline")
        row = self._add_version(project_page, size, source, note)
        if approve:
            shutil.copyfile(row["path"], current)
        return {**row, "current": str(current) if approve else ""}

    def _add_version(self, project_page, size, source, note):
        with self._write:
            row = self._one("SELECT MAX(version) v FROM baselines WHERE project_page=? AND size=?",
                            (project_page, size))
            version = (row["v"] or 0) + 1
            target = (self._baseline_folder(project_page) / "versions"
                      / f"{size}-v{version}.png")
            target.parent.mkdir(parents=True, exist_ok=True)
            if Path(source).resolve() != target.resolve():
                shutil.copyfile(source, target)
            with self._conn() as conn:
                conn.execute("INSERT INTO baselines(project_page,size,version,path,note,created) "
                             "VALUES(?,?,?,?,?,?)", (project_page, size, version, str(target),
                                                     clean_text(note, "", 300), _now()))
        return self._one("SELECT * FROM baselines WHERE project_page=? AND size=? AND version=?",
                         (project_page, size, version))

    def approve_baseline_version(self, project_page, size, version):
        """Make an old version the current baseline again (history kept)."""
        project_page, size = slug(project_page, "page"), slug(size, "desktop")
        row = self._one("SELECT * FROM baselines WHERE project_page=? AND size=? AND version=?",
                        (project_page, size, int(version)))
        if not row or not Path(row["path"]).is_file():
            raise ValueError("That baseline version does not exist.")
        current = self._baseline_folder(project_page) / f"{size}.png"
        shutil.copyfile(row["path"], current)
        self.audit("system", "baseline.approved", f"{project_page}/{size} v{version}")
        return {**row, "current": str(current)}


class JobWorker:
    """Background thread(s) running queued jobs and due schedules.

    Plain threads in the same process: right for one laptop or one small
    server, not a distributed queue. Jobs left 'running' by a crash stay
    visible in list_jobs for a person to look at; they are not silently
    re-run, because a half-finished check should not repeat itself blindly.
    """

    def __init__(self, store, handlers, poll_seconds=1.0, workers=1, schedules=True):
        self.store, self.handlers = store, handlers
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.workers, self.schedules = max(1, min(int(workers), 8)), schedules
        self._stop, self._threads = threading.Event(), []

    def _loop(self, first):
        while not self._stop.is_set():
            try:
                if first and self.schedules:
                    self.store.enqueue_due_schedules()
                worked = self.store.run_once(self.handlers)
            except Exception:
                worked = None  # one bad moment must not kill the worker
            if not worked:
                self._stop.wait(self.poll_seconds)

    def start(self):
        if self._threads:
            return self
        self._stop.clear()
        for index in range(self.workers):
            thread = threading.Thread(target=self._loop, args=(index == 0,),
                                      daemon=True, name=f"visual-qa-worker-{index}")
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self, timeout=5):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout)
        self._threads = []

    @property
    def running(self):
        return bool(self._threads) and any(t.is_alive() for t in self._threads)


# ----------------------------------------------------------- health / metrics
def health_data(store, config=None):
    try:
        store._conn().execute("SELECT 1").fetchone()
        database = "ok"
    except Exception as error:
        database = f"error: {error}"[:200]
    return {"ok": database == "ok", "database": database,
            "schema_version": store.schema_version() if database == "ok" else None,
            "mode": config.mode if config else "local", "time": _now()}


def metrics_data(store):
    counts = {table: store._one(f"SELECT COUNT(*) n FROM {table}")["n"]
              for table in ("runs", "projects", "users", "schedules", "baselines")}
    counts["jobs"] = {r["status"]: r["n"] for r in store._all(
        "SELECT status,COUNT(*) n FROM jobs GROUP BY status")}
    counts["database_bytes"] = (store.db_path.stat().st_size
                                if store.db_path.exists() else 0)
    return counts


# ------------------------------------------------------------- backup/restore
_BACKUP_TOP = ("visual-qa.db", "runs", "website-baselines", "backup-manifest.json")


def create_backup(root, destination, db_path=None, runs_dir=None, baselines_dir=None):
    """Zip the database (consistent SQLite copy), runs and baselines.

    Logs are left out. The database does contain account password HASHES
    and hashed tokens/keys (never plain passwords), so keep the zip private.
    """
    root, destination = Path(root), Path(destination)
    db_path = Path(db_path) if db_path else root / "visual-qa.db"
    runs_dir = Path(runs_dir) if runs_dir else root / "runs"
    baselines_dir = Path(baselines_dir) if baselines_dir else root / "website-baselines"
    destination.parent.mkdir(parents=True, exist_ok=True)
    files = 0
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        if db_path.exists():
            copy = destination.with_suffix(".db-copy.tmp")
            source, target = sqlite3.connect(db_path), sqlite3.connect(copy)
            try:
                source.backup(target)
            finally:
                source.close(); target.close()
            archive.write(copy, "visual-qa.db")
            copy.unlink()
            files += 1
        for folder, name in ((runs_dir, "runs"), (baselines_dir, "website-baselines")):
            if folder.exists():
                for item in sorted(folder.rglob("*")):
                    if item.is_file() and "__pycache__" not in item.parts:
                        archive.write(item, f"{name}/{item.relative_to(folder).as_posix()}")
                        files += 1
        archive.writestr("backup-manifest.json", json.dumps({
            "created": _now(), "files": files, "schema_version": SCHEMA_VERSION,
            "note": "Contains hashed passwords/tokens in visual-qa.db. Keep private."},
            indent=2))
    return {"path": str(destination), "files": files + 1,
            "bytes": destination.stat().st_size}


def restore_backup(archive_path, target, force=False, max_bytes=2_000_000_000):
    """Restore a backup zip, refusing anything unsafe or surprising.

    Zip-slip protection: only visual-qa.db, runs/, website-baselines/ and
    the manifest may appear; absolute paths, '..', symlinks and oversized
    archives are rejected before a single file is written. Existing data
    is not overwritten unless force=True.
    """
    target = Path(target)
    with zipfile.ZipFile(archive_path) as archive:
        members = [m for m in archive.infolist() if not m.is_dir()]
        if sum(m.file_size for m in members) > max_bytes:
            raise ValueError("That backup is too large to restore safely.")
        for member in members:
            name = member.filename.replace("\\", "/")
            parts = Path(name).parts
            if (name.startswith("/") or ":" in name.split("/")[0] or ".." in parts
                    or not parts or parts[0] not in _BACKUP_TOP
                    or stat.S_ISLNK(member.external_attr >> 16)):
                raise ValueError(f"Unsafe or unexpected file in backup: {member.filename}")
            resolved = (target / name).resolve()
            if target.resolve() not in resolved.parents and resolved != target.resolve():
                raise ValueError(f"Backup file would escape the folder: {member.filename}")
        existing = (target / "visual-qa.db").exists() or any(
            (target / d).exists() and any((target / d).iterdir())
            for d in ("runs", "website-baselines"))
        if existing and not force:
            raise ValueError("That folder already has Visual QA data. "
                             "Restore somewhere empty, or pass force=True on purpose.")
        for member in members:
            destination = target / member.filename.replace("\\", "/")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, open(destination, "wb") as out:
                shutil.copyfileobj(source, out)
    return {"restored": len(members), "target": str(target)}
