# Runbook: run it, back it up, fix the usual problems

## Local mode (Harry's Acer, the easy default)

Double-click `START-HERE.bat`. That is all. The app listens on
`http://127.0.0.1:8765/` — this computer only — data stays in the app
folder (`runs/`, `website-baselines/`, `visual-qa.db`, `logs/`), and no
account is needed unless the app asks you to make one.

Optional: `OPTIONAL-WINDOWS-SCHEDULE.bat` makes Windows start the app at
logon (a visible window; schedules only run while it is open).
`REMOVE-WINDOWS-SCHEDULE.bat` undoes it. Neither runs by itself.

## Company mode (one small server, Docker)

Not yet built or tested on a real server — the first person to run this
should expect to check the build output, not assume it.

```sh
docker compose up -d --build
docker compose logs -f
curl -I http://127.0.0.1:8765/
```

Rules that are not optional before other people use it:

1. **HTTPS in front.** The app speaks plain HTTP and compose binds it to
   localhost only. Put a reverse proxy (Caddy or nginx) with a real
   certificate in front; never send passwords over plain HTTP on a network.
2. **Create the first admin, then accounts for people** (below). Viewer
   reads, editor writes, admin does everything. No shared passwords.
3. **Backups off the server** (below), and test a restore once.
4. Remember the container has **no browser**: website screenshot capture
   will say so plainly. Screenshot comparison and HTML checks work.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `VISUAL_QA_MODE` | `local` | `local` or `company` (defaults only) |
| `VISUAL_QA_HOST` | `127.0.0.1` / `0.0.0.0` | Bind address |
| `VISUAL_QA_PORT` | `8765` | Port |
| `VISUAL_QA_DATA_DIR` | app folder | Database, runs, baselines, logs |
| `VISUAL_QA_DB_PATH` | `<data>/visual-qa.db` | SQLite file |
| `VISUAL_QA_LOG_PATH` | `<data>/logs/visual-qa.jsonl` | JSON log |
| `VISUAL_QA_WORKERS` | 1 local / 2 company | Job threads, 1–8 |
| `VISUAL_QA_MAX_UPLOAD_MB` | `25` | Upload cap |
| `VISUAL_QA_SESSION_HOURS` | `24` | Login session length |
| `VISUAL_QA_NO_BROWSER` | unset | `1` = do not open a browser window |

## First admin account

Run where the data is (locally in the app folder; in Docker:
`docker compose exec visual-qa python -c "..."` with the same code).
The password is typed hidden and stored only as a salted hash.

```sh
python -c "
import getpass
from pathlib import Path
from platform_core import Store, load_config
c = load_config(Path('.'))
s = Store(c.db_path, c.baselines_dir)
print(s.create_user(input('Username: '), getpass.getpass('Password: '), 'admin'))
"
```

## Backup and restore

A backup zip holds the database (a consistent SQLite copy), `runs/` and
`website-baselines/`. Logs are left out. The database contains password
**hashes** and hashed tokens, never plain passwords — still keep the zip
private and copy it off the machine.

```sh
python -c "
from pathlib import Path
from platform_core import create_backup, load_config
c = load_config(Path('.'))
print(create_backup(c.data_dir, Path('visual-qa-backup.zip'),
                    db_path=c.db_path, runs_dir=c.runs_dir,
                    baselines_dir=c.baselines_dir))
"
```

Restore into an **empty** folder (it refuses to overwrite data unless
`force=True` is passed on purpose, and rejects unsafe zip paths):

```sh
python -c "
from platform_core import restore_backup
print(restore_backup('visual-qa-backup.zip', 'restored-data'))
"
```

Then point `VISUAL_QA_DATA_DIR` at that folder and start the app; runs are
re-indexed from the folders if needed.

## Usual problems

- **Port already in use**: another copy is running, or set
  `VISUAL_QA_PORT=8766`.
- **"No Edge or Chrome was found"**: capture needs a browser already
  installed (never true in the Docker image). Use two screenshots, or run
  locally.
- **A website check refuses an address**: it is private, local, has a
  login in it, or DNS pointed somewhere private. Public pages only — that
  refusal is the safety rule working.
- **A scheduled check did not run**: the app was not running at that time,
  or the schedule is disabled. Due schedules enqueue on the next start.
- **A job sits at `running` after a crash**: deliberate. Look at it in the
  jobs list; it is not silently re-run.
- **History looks empty but folders exist**: the database indexes folders;
  a sync on start (or `Store.sync_runs`) rebuilds the index. Deleting
  `visual-qa.db` loses accounts, schedules and the audit log, so back up
  first — run folders themselves survive.
- **Logs**: one JSON line per event in `logs/visual-qa.jsonl`. Passwords
  and tokens are never logged; if you ever see one there, that is a bug to
  fix and a password to change.

## Updating

Back up first. Locally: replace the code files, keep the data folder,
start again (schema migrations run themselves). Docker:
`docker compose up -d --build`; the `/data` volume is untouched. To roll
back, restore the backup into an empty folder and use the older code.
