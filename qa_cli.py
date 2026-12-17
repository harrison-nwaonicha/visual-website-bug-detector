"""Command line for Visual QA v3: CI checks, accounts, keys, backups.

Examples
    python qa_cli.py compare before.png after.png --max-change 1 --align
    python qa_cli.py compare before.png after.png --config qa.toml
    python qa_cli.py website https://example.com --project Shop
    python qa_cli.py create-user harry --role admin
    python qa_cli.py grant sam Shop editor
    python qa_cli.py api-key harry --name CI
    python qa_cli.py backup
    python qa_cli.py restore visual-qa-backup.zip --target restored-data
    python qa_cli.py health
    python qa_cli.py status

Exit codes: 0 = pass / done, 1 = a check failed its limit or a website
check has a failing check, 2 = usage, file, config or safety error. That is
what a CI runner needs; junit.xml is written next to every report too.

Settings come from the same VISUAL_QA_* environment variables as the app
(VISUAL_QA_DATA_DIR, VISUAL_QA_DB_PATH, ...). Passwords are typed hidden
with getpass, or read from standard input with --password-stdin for
automation. A password, token or key is never logged. An API key is
printed once, here, because only its hash is stored.

Website checks are public pages only. There is no private-address flag.
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from datetime import datetime
from pathlib import Path

from platform_core import (Store, create_backup, health_data, load_config,
                           log_event, metrics_data, restore_backup)
from qa_features import clean_text, export_bug_report, validate_public_url, write_meta
from visual_qa_detector import (PIXEL_THRESHOLD, parse_ignore_area, save_report,
                                verdict)
from visual_qa_detector import load_config as load_check_config
from website_checks import check_website, save_website_report

ROOT = Path(__file__).resolve().parent


def open_store(config):
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.runs_dir.mkdir(parents=True, exist_ok=True)
    config.baselines_dir.mkdir(parents=True, exist_ok=True)
    return Store(config.db_path, config.baselines_dir)


def find_user(store, username):
    user = next((u for u in store.list_users()
                 if u["username"].lower() == str(username).strip().lower()), None)
    if not user:
        raise ValueError(f"No user called '{username}'. Create them first: "
                         f"python qa_cli.py create-user {username}")
    return user


def run_website(url, folder, project="My project", name="Website check",
                link_cap=20, checker=None):
    """Check one public page and save its reports. `checker` is for tests,
    so the suite never touches the public internet."""
    url = validate_public_url(url)
    result = (checker or (lambda target: check_website(target, link_cap=link_cap)))(url)
    folder = Path(folder)
    save_website_report(result, folder)
    write_meta(folder, project, name, "website-check", {"url": url})
    return result, folder


def build_parser():
    parser = argparse.ArgumentParser(
        description="Visual QA command line: checks for CI, accounts, backups.",
        epilog="Exit codes: 0 pass/done, 1 check failed, 2 usage or safety error.")
    sub = parser.add_subparsers(dest="command", required=True)

    compare = sub.add_parser("compare", help="Compare two screenshots")
    compare.add_argument("before")
    compare.add_argument("after")
    compare.add_argument("--out", default=None, help="Report folder")
    compare.add_argument("--config", default=None,
                         help="JSON/TOML check settings: threshold, max_change, "
                              "align, anti_alias, ignore, out")
    compare.add_argument("--threshold", type=int, default=None)
    compare.add_argument("--max-change", type=float, default=None, metavar="PERCENT")
    compare.add_argument("--ignore", action="append", default=[],
                         metavar="X,Y,W,H[:LABEL]")
    compare.add_argument("--align", action=argparse.BooleanOptionalAction, default=None,
                         help="Correct one small whole-page shift first")
    compare.add_argument("--anti-alias", action=argparse.BooleanOptionalAction,
                         default=None)
    compare.add_argument("--project", default=None,
                         help="Also record the run in the app database, under "
                              "this project (report goes in the runs folder "
                              "unless --out is given)")
    compare.add_argument("--name", default="Check")

    website = sub.add_parser("website", help="Check one public page's HTML")
    website.add_argument("url")
    website.add_argument("--out", default=None,
                         help="Report folder (default: a recorded run)")
    website.add_argument("--project", default="My project")
    website.add_argument("--name", default="Website check")
    website.add_argument("--link-cap", type=int, default=20,
                         help="Links to check, 0-20 (hard cap 20)")

    user = sub.add_parser("create-user", help="Create an account")
    user.add_argument("username")
    user.add_argument("--role", default="viewer", choices=("admin", "editor", "viewer"))
    user.add_argument("--password-stdin", action="store_true",
                      help="Read the password from standard input (automation). "
                           "Without it, the password is typed hidden.")

    grant = sub.add_parser("grant", help="Give a user access to a project")
    grant.add_argument("username")
    grant.add_argument("project")
    grant.add_argument("role", choices=("viewer", "editor"))

    key = sub.add_parser("api-key", help="Make an API key (shown once)")
    key.add_argument("username")
    key.add_argument("--name", default="API key")

    backup = sub.add_parser("backup", help="Zip database, runs and baselines")
    backup.add_argument("--out", default=None)

    restore = sub.add_parser("restore", help="Restore a backup zip")
    restore.add_argument("archive")
    restore.add_argument("--target", default=None,
                         help="Folder to restore into (default: the data dir)")
    restore.add_argument("--force", action="store_true",
                         help="On purpose: overwrite data already in the target")

    sub.add_parser("health", help="Is the database answering?")
    sub.add_parser("status", help="Mode, folders and counts (no secrets)")
    return parser


def main(argv=None, env=None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exit_request:
        return int(exit_request.code or 0)
    try:
        config = load_config(ROOT, env)
        if args.command == "compare":
            return compare_command(args, config)
        if args.command == "restore":  # before any store creates a database
            target = Path(args.target) if args.target else config.data_dir
            made = restore_backup(args.archive, target, force=args.force)
            print(f"Restored {made['restored']} files into {made['target']}. "
                  "Start the app with that VISUAL_QA_DATA_DIR to use it.")
            return 0
        store = open_store(config)
        if args.command == "website":
            folder = (Path(args.out) if args.out else
                      config.runs_dir / f"website-check-{datetime.now():%Y%m%d-%H%M%S-%f}")
            result, folder = run_website(args.url, folder, args.project,
                                         args.name, args.link_cap)
            if not args.out:
                store.record_run(folder, config.data_dir)
            counts = {s: sum(c["status"] == s for c in result["checks"])
                      for s in ("pass", "warn", "fail")}
            print(f"Score: {result['score']}/100 ({counts['pass']} pass, "
                  f"{counts['warn']} warnings, {counts['fail']} fail)")
            print(result["note"])
            print(f"Open this report: {folder / 'report.html'}")
            print("PASS" if result["passed"] else "FAIL")
            return 0 if result["passed"] else 1
        if args.command == "create-user":
            if args.password_stdin:
                password = sys.stdin.read().strip("\n").strip("\r")
                if not password:
                    raise ValueError("No password arrived on standard input.")
            else:
                password = getpass.getpass("Password (hidden, 8+ characters): ")
                if password != getpass.getpass("Same password again: "):
                    raise ValueError("Those passwords did not match. Nothing was created.")
            made = store.create_user(args.username, password, args.role)
            print(f"Created {made['username']} ({made['role']}). "
                  + ("Admins see every project." if made["role"] == "admin" else
                     "Grant a project next: python qa_cli.py grant "
                     f"{made['username']} \"My project\" editor"))
            return 0
        if args.command == "grant":
            target = find_user(store, args.username)
            granted = store.grant_project(target["id"], args.project, args.role)
            print(f"{target['username']} is now {granted['role']} "
                  f"on '{granted['project']}'.")
            return 0
        if args.command == "api-key":
            target = find_user(store, args.username)
            made = store.create_api_key(target["id"], clean_text(args.name, "API key"))
            print("API key, shown once. Only its hash is stored. "
                  "Keep it in your CI secret store, never in GitHub:")
            print(made["key"])
            return 0
        if args.command == "backup":
            destination = (Path(args.out) if args.out else config.data_dir / "backups" /
                           f"visual-qa-backup-{datetime.now():%Y%m%d-%H%M%S}.zip")
            made = create_backup(config.data_dir, destination, db_path=config.db_path,
                                 runs_dir=config.runs_dir,
                                 baselines_dir=config.baselines_dir)
            store.audit("cli", "backup.created", Path(made["path"]).name)
            print(f"Backup: {made['path']} ({made['files']} files, "
                  f"{made['bytes']:,} bytes). It holds password hashes: keep it private.")
            return 0
        if args.command == "health":
            data = health_data(store, config)
            print(json.dumps(data, indent=2))
            return 0 if data["ok"] else 1
        if args.command == "status":
            print(json.dumps({"mode": config.mode, "host": config.host,
                              "port": config.port, "data_dir": str(config.data_dir),
                              "db_path": str(config.db_path),
                              "workers": config.workers,
                              "max_upload_mb": config.max_upload_bytes // (1024 * 1024),
                              "health": health_data(store, config),
                              "counts": metrics_data(store),
                              "schedules": "Only run while the app is open."},
                             indent=2))
            return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    return 2


def compare_command(args, config) -> int:
    settings = load_check_config(args.config) if args.config else {}
    out = args.out or settings.get("out")
    if out is None and args.project:
        out = config.runs_dir / f"check-{datetime.now():%Y%m%d-%H%M%S-%f}"
    out = Path(out or "visual-qa-report")
    result, report = save_report(
        args.before, args.after, out,
        args.threshold if args.threshold is not None
        else settings.get("threshold", PIXEL_THRESHOLD),
        settings.get("ignore", []) + [parse_ignore_area(a) for a in args.ignore],
        args.max_change if args.max_change is not None else settings.get("max_change"),
        align=args.align if args.align is not None else settings.get("align", False),
        anti_alias=(args.anti_alias if args.anti_alias is not None
                    else settings.get("anti_alias", True)))
    if args.project:
        write_meta(out, args.project, args.name, "check")
        export_bug_report(out)
        store = open_store(config)
        if out.resolve().parent == config.runs_dir.resolve():
            store.record_run(out, config.data_dir)
        try:
            log_event(config.log_path, "cli.compared", project=args.project,
                      change_percent=round(result.change_percent, 2))
        except OSError:
            pass
    print(verdict(result))
    print(f"Changed: {result.change_percent:.2f}%  Areas: {len(result.boxes)}")
    if result.ssim is not None:
        print(f"SSIM: {result.ssim:.4f}   pHash distance: {result.phash_distance}/64")
    if result.alignment_used:
        print(f"Alignment shift: {result.shift_x:+d}px right, {result.shift_y:+d}px down")
    if result.passed is not None:
        print("PASS" if result.passed else "FAIL")
    print(f"Open this report: {report}")
    return 1 if result.passed is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
