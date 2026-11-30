#!/usr/bin/env python3
"""Amazon Ads hourly placement search term report -> search_term_placement_data_hourly.

Setup and checks
    --check               settings, packages, Chromium and database - nothing written
    --login               sign in once, typing the OTP at this terminal (saves the session)
    --check-session       is the saved session still signed in?
    --check-schema        compare the table with what the job writes - nothing written
    --init-db             create the table if it is missing
    --print-sql           the table DDL (schema.sql is this output)
    --print-cron          the crontab line for this checkout

Running
    (no option)           the cron run: check, wait for, download and load the newest report
    --check-report        show the report history - nothing downloaded
    --download            download the newest completed report, do not load it
    --ingest-file PATH    load a report file already on disk
    --from D [--to D]     backfill: load every completed run covering these dates
    --reprocess           load again even if already loaded
    --mark-loaded         treat the completed reports listed now as already loaded (downloads
                          nothing) - for a new machine when the database already has their rows
    --dry-run             preview only, nothing written to the database. Goes with:
                            a run or --from/--to   download and validate, show what would change
                            --ingest-file          validate the file, show what would change
                            --download             show which report would be downloaded
                            --init-db              show whether the table would be created, and its DDL

Diagnostics
    --status              last runs, session, database
    --duplicates          look for repeated natural keys (with --from/--to, default last 3 days)
    --probe               what the job sees on the report page (for a changed layout)

Exit status: 0 ok, 1 failed, 2 configuration error, 3 manual sign-in needed, 130 interrupted.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Run inside this job's .venv whichever Python started the script: the packages live there.
_VENV_PYTHON = HERE / ".venv" / "bin" / "python"
if __name__ == "__main__" and _VENV_PYTHON.exists() \
        and Path(sys.prefix).resolve() != _VENV_PYTHON.parent.parent.resolve():
    os.execv(str(_VENV_PYTHON), [str(_VENV_PYTHON), __file__, *sys.argv[1:]])
sys.path.insert(0, str(HERE))

from hpst import config
from hpst.errors import ConfigError, JobError

ACTIONS = ("check", "login", "check_session", "check_schema", "init_db", "print_sql", "print_cron", "check_report",
           "download", "ingest_file", "mark_loaded", "status", "duplicates", "probe")
DRY_RUN_ACTIONS = {"run", "ingest_file", "download", "init_db"}
NEEDS_ADS = {"run", "login", "check_session", "check_report", "download", "mark_loaded", "probe"}
NEEDS_DB = {"run", "check_schema", "init_db", "ingest_file", "duplicates"}
NEEDS_LOCK = {"run", "login", "check_session", "check_report", "download", "mark_loaded", "probe", "ingest_file", "init_db"}


def _day(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a date like 2026-09-01") from None


def _moment(value: str) -> dt.datetime:
    try:
        return dt.datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a time like 2026-09-01T09:15") from None


def cron_schedule(minutes: int) -> str:
    """The five crontab fields for "every N minutes"; an hour or more runs on the hour."""
    if minutes < 60:
        return f"*/{minutes} * * * *"
    hours = min(minutes // 60, 24)
    return "0 * * * *" if hours == 1 else "0 0 * * *" if hours == 24 else f"0 */{hours} * * *"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    group = ap.add_mutually_exclusive_group()
    for name in ACTIONS:
        flag = "--" + name.replace("_", "-")
        if name == "ingest_file":
            group.add_argument(flag, type=Path, metavar="PATH")
        else:
            group.add_argument(flag, action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--reprocess", action="store_true")
    ap.add_argument("--from", dest="date_from", type=_day, metavar="YYYY-MM-DD")
    ap.add_argument("--to", dest="date_to", type=_day, metavar="YYYY-MM-DD")
    ap.add_argument("--as-of", type=_moment, metavar="TIME",
                    help="with --ingest-file: UTC time Amazon created the report (default: the date in a downloaded file's "
                         "name, else the file's modified time)")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    args = ap.parse_args(argv)
    args.action = next((a for a in ACTIONS if getattr(args, a)), "run")
    if args.date_to and not args.date_from:
        ap.error("--to needs --from")
    if args.date_from and args.date_to and args.date_to < args.date_from:
        ap.error("--to is before --from")
    if args.dry_run and args.action not in DRY_RUN_ACTIONS:
        ap.error("--dry-run goes with a normal run, --ingest-file, --download or --init-db "
                 f"(--{args.action.replace('_', '-')} has nothing to preview)")
    if args.as_of and args.action != "ingest_file":
        ap.error("--as-of goes with --ingest-file")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    os.umask(0o077)
    try:
        config.load_env(HERE / ".env")
        settings = config.from_env(need_ads=args.action in NEEDS_ADS,
                                   need_db=args.action in NEEDS_DB)
    except ConfigError as exc:
        from hpst.console import UI

        UI(HERE / "logs" / "cron.log").error("CONFIG ERROR", exc)
        return 2

    from hpst import warehouse
    from hpst.console import UI, trim_log
    from hpst.runtime import RunLock, State, alert_outcome

    if args.action == "print_sql":
        print(warehouse.ddl() + ";")
        return 0
    trim_log(settings.log_file, settings.log_max_mb)
    ui = UI(settings.log_file, settings.secrets)
    if args.action == "print_cron":
        ui.plain(f"{cron_schedule(settings.interval_minutes)} {HERE.as_posix()}/run_amazon_ads_hourly_placement.sh")
        return 0

    settings.ensure_dirs()
    state = State(settings.data_dir / "state.json")
    mode = "FULL RUN" if args.action == "run" else args.action.replace("_", " ").upper()
    if args.dry_run:
        mode += " (DRY RUN)"
    elif args.date_from and args.action == "run":
        mode = "BACKFILL"
    ui.banner(mode, settings.describe())

    lock = RunLock(settings.data_dir / "run.lock")
    if args.action in NEEDS_LOCK and not lock.acquire():
        ui.info("Another run is still in progress; skipping")
        return 0

    def stop(signum: int, _frame: object) -> None:
        raise KeyboardInterrupt(signal.Signals(signum).name)

    signal.signal(signal.SIGTERM, stop)
    if sys.platform != "win32":
        signal.signal(signal.SIGALRM, stop)
        if args.action != "login":
            signal.alarm(settings.run_timeout_minutes * 60)

    scheduled = args.action == "run" and not sys.stdin.isatty() and not args.dry_run
    code, message = 0, ""
    try:
        code, message = dispatch(args, settings, ui, state)
    except KeyboardInterrupt as exc:
        timed_out = str(exc) == "SIGALRM"
        message = "run exceeded its time limit" if timed_out else "interrupted"
        ui.error(message.capitalize())
        code = 1 if timed_out else 130
    except JobError as exc:
        code, message = exc.exit_code, ui.clean(exc)
        ui.error(message)
    except Exception as exc:  # noqa: BLE001 - every failure must reach cron.log, redacted
        code, message = 1, ui.clean(f"{type(exc).__name__}: {exc}")
        ui.error("FAILED", message)
        import traceback

        ui.file(traceback.format_exc(), "ERROR")
    finally:
        if sys.platform != "win32":
            signal.alarm(0)
        ui.file(f"END action={args.action} exit={code}", "ERROR" if code else "INFO")
        if scheduled and code != 130:
            alert_outcome(state, settings.alert_webhook, code, message or "The scheduled run succeeded.", ui.warn)
        lock.release()
    return code


def dispatch(args: argparse.Namespace, settings, ui, state) -> tuple[int, str]:
    from hpst import warehouse

    action = args.action
    if action == "check":
        return check(settings, ui), ""
    if action == "check_schema":
        ui.ok(warehouse.summary(settings))
        return 0, ""
    if action == "init_db" and args.dry_run:
        described = warehouse.summary(settings)  # reads only; raises if an existing table does not match
        ui.ok(described)
        if "does not exist" in described:
            ui.info(f"Would create {warehouse.TABLE} with:")
            ui.plain(warehouse.ddl() + ";")
        else:
            ui.info("Nothing to create")
        return 0, ""
    if action == "init_db":
        conn = warehouse.connect(settings, log=ui.warn)
        try:
            is_new = warehouse.ensure_table(conn)
        finally:
            conn.close()
        ui.ok(f"{warehouse.TABLE} {'created' if is_new else 'already exists and matches'}")
        return 0, ""
    if action == "duplicates":
        end = args.date_to or dt.date.today()
        start = args.date_from or end - dt.timedelta(days=2)
        with ui.step(f"Checking {start} .. {end} for repeated natural keys"):
            checked, found = warehouse.find_duplicates(settings, start, end, progress=ui.update)
        if not found:
            ui.ok(f"No duplicates in {checked:,} rows")
            return 0, ""
        ui.table("Duplicates (first 50)", ("date", "hour", "campaign_id", "copies", "first id", "last id"), found)
        return 1, "duplicate natural keys found"
    if action == "status":
        return status(settings, ui, state), ""

    from hpst import pipeline as pl

    if action == "login" and not sys.stdin.isatty():
        raise ConfigError("--login needs a terminal (the OTP is typed there)")
    options = pl.Options(dry_run=args.dry_run, reprocess=args.reprocess or action == "download",
                         date_from=args.date_from,
                         date_to=args.date_to,
                         # a person at a terminal can type the OTP; cron has no terminal
                         interactive=sys.stdin.isatty())
    job = pl.Pipeline(settings, ui, state, options)

    if action == "ingest_file":
        path = args.ingest_file
        if not path.is_file():
            raise ConfigError(f"no such file: {path}")
        created = args.as_of or file_created(path)
        job.stats.authentication = "not needed (local file)"
        job.stats.files.append(path.name)
        return finish(job, ui, settings, lambda: _ingest_status(job, path, created, args.dry_run))

    from hpst import browser, history

    headless = False if args.headed else None
    if not args.dry_run:
        pl.cleanup(settings, ui)  # first, so it also happens when the run goes on to fail
    with browser.open_page(settings, headless=headless, warn=ui.warn) as page:
        if action in ("login", "check_session"):
            how = job.sign_in(page)
            ui.ok("Signed in to Amazon Ads" if action == "login" else "The saved session is valid", how)
            if action == "login":
                job.read_history(page)
            return 0, ""
        if action == "check_report":
            job.sign_in(page)
            job.read_history(page)
            return 0, ""
        if action == "mark_loaded":
            job.sign_in(page)
            marked = job.mark_loaded(job.read_history(page))
            ui.ok(f"{marked} report(s) will be skipped by later runs")
            return 0, ""
        if action == "probe":
            job.sign_in(page)
            page.wait_for_timeout(5_000)
            seen = history.probe(page, settings)
            ui.plain(ui.clean(json.dumps(seen, indent=2, ensure_ascii=False)))
            ui.file(f"probe rows={len(seen['rows'])} screenshot={seen['screenshot']}")
            return 0, ""
        return finish(job, ui, settings, lambda: job.run(page, download_only=action == "download"))


def file_created(path: Path) -> dt.datetime:
    """Downloads are saved as YYYYmmdd-HHMM_name, the UTC time Amazon created the report."""
    try:
        return dt.datetime.strptime(path.name[:14], "%Y%m%d-%H%M_")
    except ValueError:
        return dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc).replace(tzinfo=None)


def _ingest_status(job, path: Path, created: dt.datetime, dry_run: bool) -> str:
    wrote = job.ingest(path, created=created)
    return "DRY RUN" if dry_run else "COMPLETED" if wrote else "NOTHING NEW"


def finish(job, ui, settings, work) -> tuple[int, str]:
    """Run the work and always print the execution summary, success or not."""
    outcome = "FAILED"
    try:
        outcome = work()
    except BaseException as exc:
        job.stats.error = ui.clean(str(exc) or type(exc).__name__)[:300]
        raise
    finally:
        ui.summary(job.stats.pairs(settings, job.o.dry_run), outcome)
    st = job.stats
    return 0, f"{outcome}: {st.counts.inserted:,} inserted, {st.counts.updated:,} updated."


def check(settings, ui) -> int:
    from hpst import warehouse

    ok = True
    missing = [name for name, value in (("AMAZON_ADS_REPORT_URL", settings.report_url),
                                        ("AMAZON_ADS_EMAIL", settings.email),
                                        ("AMAZON_ADS_PASSWORD", settings.password),
                                        ("SOURCE_DB_HOST", settings.db_host),
                                        ("SOURCE_DB_USER", settings.db_user),
                                        ("SOURCE_DB_PASSWORD", settings.db_password)) if not value]
    if missing:
        ok = False
        ui.error("Missing in .env", ", ".join(missing))
    else:
        ui.ok("Settings present")
    try:
        settings.ensure_dirs()
        probe = settings.download_dir / ".write-test"
        probe.write_text("ok")
        probe.unlink()
        ui.ok("Download folder is writable", str(settings.download_dir))
    except OSError as exc:
        ok = False
        ui.error("Download folder", exc)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            playwright.chromium.launch(headless=True).close()
        ui.ok("Chromium starts")
    except Exception as exc:  # noqa: BLE001
        ok = False
        ui.error("Chromium", (str(exc).splitlines() or ["failed"])[0])
    if settings.db_host:
        try:
            ui.ok(warehouse.summary(settings))
        except Exception as exc:  # noqa: BLE001
            ok = False
            ui.error("Database", exc)
    return 0 if ok else 2


def status(settings, ui, state) -> int:
    from hpst import warehouse

    needed = state.data.get("auth_required")
    if needed:
        ui.error(f"Manual sign-in needed since {needed['since']}", needed["reason"])
    else:
        ui.ok("No sign-in problem recorded")
    files = list(state.data["files"].values())[-5:]
    ui.table("Recently loaded files", ("Loaded", "File"), [(f["loaded"], f["name"]) for f in reversed(files)]
             or [("-", "none yet")])
    try:
        lines = settings.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        last = [ln.split("\t", 1) for ln in lines if "SUMMARY status=" in ln][-5:]
        ui.plain("\n".join(f"  {a[:19]}  {b[:200]}" for a, b in last) or "  no finished runs yet")
    except OSError:
        pass
    if settings.db_host:
        try:
            ui.ok(warehouse.summary(settings))
        except Exception as exc:  # noqa: BLE001
            ui.error("Database", exc)
            return 1
    return 3 if needed else 0


if __name__ == "__main__":
    sys.exit(main())
