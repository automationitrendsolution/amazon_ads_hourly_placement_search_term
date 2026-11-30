"""End to end (browser -> file -> MySQL) and the cron behaviour around it."""

from __future__ import annotations

import datetime as dt

import pytest
from conftest import history_html, record
from playwright.sync_api import Error as PlaywrightError

from hpst import browser as browser_module
from hpst import history, warehouse
from hpst.console import trim_log
from hpst.errors import AuthRequired, ReportError
from hpst.pipeline import Options, Pipeline, cleanup, last_sunday
from hpst.runtime import RunLock, State, alert_outcome, retry

PERIOD = "Nov 23, 2026 - Nov 29, 2026"
DONE = ("Completed", "Nov 30, 2026 9:15 AM", PERIOD, "/files/new")


def job(settings, ui, **options):
    return Pipeline(settings, ui, State(settings.data_dir / "state.json"), Options(**options), sleep=lambda _: None)


@pytest.fixture
def report_site(site, write_csv):
    site.files["/files/new"] = write_csv([record(Hour=str(h)) for h in range(4)], "src.csv").read_bytes()
    site.pages["/reporting/history"] = history_html([DONE])
    return site


def test_full_run_then_rerun_is_idempotent(page, report_site, db_settings, ui):
    first = job(db_settings, ui)
    assert first.run(page) == "COMPLETED"
    assert (first.stats.source, first.stats.counts.inserted, first.stats.database) == (4, 4, "SUCCESS")
    second = job(db_settings, ui)
    assert second.run(page) == "NOTHING NEW"
    assert second.stats.files == []  # not even downloaded again
    again = job(db_settings, ui, reprocess=True)
    assert again.run(page) == "COMPLETED"
    assert (again.stats.counts.inserted, again.stats.counts.unchanged) == (0, 4)
    log = db_settings.log_file.read_text(encoding="utf-8")
    assert "downloaded file=" in log and db_settings.password not in log


def test_dry_run_writes_neither_table_nor_state(page, report_site, db_settings, ui):
    preview = job(db_settings, ui, dry_run=True)
    assert preview.run(page) == "DRY RUN"
    assert preview.stats.counts.inserted == 4
    assert not State(db_settings.data_dir / "state.json").data["reports"]
    assert "does not exist" in warehouse.summary(db_settings)


def test_each_report_period_is_loaded_once(page, site, db_settings, ui, write_csv):
    site.files["/files/today"] = write_csv([record(Clicks="9")], "t.csv").read_bytes()
    site.files["/files/week"] = write_csv([record(Clicks="1"), record(Date="2026-11-28")], "w.csv").read_bytes()
    site.pages["/reporting/history"] = history_html([
        ("Completed", "Nov 30, 2026 11:37 AM", "Today", "/files/today"),
        ("Completed", "Nov 30, 2026 11:30 AM", "Last seven days", "/files/week"),
        ("Completed", "Nov 29, 2026 11:30 AM", "Last seven days", "/files/older-not-used")])
    first = job(db_settings, ui)
    assert first.run(page) == "COMPLETED"
    # oldest first: the seven-day file inserts two rows, the newer "Today" file revises one
    assert (len(first.stats.files), first.stats.counts.inserted, first.stats.counts.updated) == (2, 2, 1)
    assert job(db_settings, ui).run(page) == "NOTHING NEW"


def test_one_bad_report_does_not_block_the_other(page, site, db_settings, ui, write_csv):
    site.files["/files/today"] = write_csv([record()], "t.csv").read_bytes()
    site.files["/files/week"] = b"<html>error</html>"
    site.pages["/reporting/history"] = history_html([
        ("Completed", "Nov 30, 2026 11:37 AM", "Today", "/files/today"),
        ("Completed", "Nov 30, 2026 11:30 AM", "Last seven days", "/files/week")])
    flow = job(db_settings, ui)
    with pytest.raises(ReportError, match="1 of 2"):
        flow.run(page)
    assert flow.stats.counts.inserted == 1
    assert len(State(db_settings.data_dir / "state.json").data["reports"]) == 1


def test_session_lost_once_is_recovered(page, site, settings, ui, monkeypatch):
    site.pages["/reporting/history"] = history_html([("Processing", DONE[1], PERIOD, None)])
    settings.report_wait_minutes = 0
    real = history.find_runs
    calls: list = []

    def lost_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise AuthRequired("The Amazon Ads session ended")
        return real(*args, **kwargs)

    monkeypatch.setattr(history, "find_runs", lost_once)
    assert job(settings, ui).run(page) == "PENDING"
    assert len(calls) == 2


def test_completed_without_download_is_an_error(page, site, settings, ui):
    site.pages["/reporting/history"] = history_html([("Completed", DONE[1], PERIOD, None)])
    with pytest.raises(ReportError, match="no download control"):
        job(settings, ui).run(page)


def test_stale_browser_locks_are_removed(tmp_path):
    (tmp_path / "SingletonLock").write_text("x")
    assert browser_module.clear_stale_locks(tmp_path)
    assert not (tmp_path / "SingletonLock").exists()
    assert not browser_module.clear_stale_locks(tmp_path)


def test_loaded_downloads_are_removed(page, report_site, db_settings, ui):
    assert job(db_settings, ui).run(page) == "COMPLETED"
    assert not list(db_settings.download_dir.iterdir())
    # downloaded again, identical: nothing to write, and not left on disk either
    (db_settings.data_dir / "state.json").write_text(
        (db_settings.data_dir / "state.json").read_text().replace("|" + PERIOD, "|other"))
    again = job(db_settings, ui)
    assert again.run(page) == "NOTHING NEW" and again.stats.files
    assert not list(db_settings.download_dir.iterdir())


def test_files_are_kept_when_they_should_be(page, report_site, db_settings, ui, write_csv, monkeypatch):
    outside = write_csv([record()], "mine.csv")
    job(db_settings, ui).ingest(outside)
    assert outside.exists()  # not a download of this job
    job(db_settings, ui, dry_run=True).run(page)
    assert len(list(db_settings.download_dir.iterdir())) == 1  # dry run
    monkeypatch.setattr(warehouse, "upsert", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db gone")))
    with pytest.raises(RuntimeError):
        job(db_settings, ui).run(page)
    assert list(db_settings.download_dir.iterdir())  # failed load
    monkeypatch.undo()
    bad = db_settings.download_dir / "20261130-0900_bad.csv"
    bad.write_bytes(write_csv([record(**{"Search term": f"t{i}"}) for i in range(40)] + [record(Hour="25")],
                              "b.csv").read_bytes())
    job(db_settings, ui).ingest(bad)
    assert bad.exists()  # rejected rows
    db_settings.delete_loaded_files = False
    kept = db_settings.download_dir / "20261130-0901_keep.csv"
    kept.write_bytes(outside.read_bytes())
    job(db_settings, ui, reprocess=True).ingest(kept)
    assert kept.exists()


def test_dry_run_skips_what_is_loaded(page, report_site, db_settings, ui):
    assert job(db_settings, ui).run(page) == "COMPLETED"
    preview = job(db_settings, ui, dry_run=True)
    assert preview.run(page) == "NOTHING NEW" and preview.stats.files == []
    assert job(db_settings, ui, dry_run=True, reprocess=True).run(page) == "DRY RUN"


def test_mark_loaded_skips_the_download(page, report_site, settings, ui):
    flow = job(settings, ui)
    flow.sign_in(page)
    assert flow.mark_loaded(flow.read_history(page)) == 1
    later = job(settings, ui)
    assert later.run(page) == "NOTHING NEW" and later.stats.files == []
    assert not list(settings.download_dir.iterdir())


def test_download_dry_run_saves_nothing(page, report_site, settings, ui):
    flow = job(settings, ui, dry_run=True, reprocess=True)
    assert flow.run(page, download_only=True) == "DRY RUN"
    assert not list(settings.download_dir.iterdir())
    assert not State(settings.data_dir / "state.json").data["reports"]


def test_failed_load_is_retried_by_the_next_run(page, report_site, db_settings, ui, monkeypatch):
    real = warehouse.upsert
    monkeypatch.setattr(warehouse, "upsert", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db gone")))
    broken = job(db_settings, ui)
    with pytest.raises(RuntimeError):
        broken.run(page)
    assert broken.stats.database == "FAILED"
    monkeypatch.setattr(warehouse, "upsert", real)
    assert job(db_settings, ui).run(page) == "COMPLETED"


def test_backfill_loads_oldest_first_and_keeps_newest(page, site, db_settings, ui, write_csv):
    site.files["/files/new"] = write_csv([record(Clicks="9")], "n.csv").read_bytes()
    site.files["/files/old"] = write_csv([record(Clicks="1")], "o.csv").read_bytes()
    old = ("Completed", "Nov 29, 2026 9:15 AM", "Nov 22, 2026 - Nov 29, 2026", "/files/old")
    site.pages["/reporting/history"] = history_html([DONE, old])
    run = job(db_settings, ui, date_from=dt.date(2026, 11, 29), date_to=dt.date(2026, 11, 29))
    assert run.run(page) == "COMPLETED"
    assert (run.stats.counts.inserted, run.stats.counts.updated) == (1, 1)


def test_processing_then_completed(page, site, settings, ui):
    states = iter(["Processing", "Processing", "Completed"])
    current = ["Processing"]

    def html():
        current[0] = next(states, current[0])
        return history_html([(current[0], DONE[1], PERIOD, "/files/new" if current[0] == "Completed" else None)])

    site.pages["/reporting/history"] = html
    settings.poll_seconds = 1
    flow = job(settings, ui)
    flow.sign_in(page)
    runs = flow.wait_for_latest(page, flow.read_history(page))
    assert runs[0].status == history.COMPLETED


def test_still_processing_is_pending(page, site, settings, ui):
    settings.report_wait_minutes = 0
    site.pages["/reporting/history"] = history_html([("Processing", DONE[1], PERIOD, None)])
    assert job(settings, ui).run(page) == "PENDING"


@pytest.mark.parametrize("status", ["Failed", "Cancelled"])
def test_failed_report_is_recorded(page, site, settings, ui, status):
    site.pages["/reporting/history"] = history_html([(status, DONE[1], PERIOD, None)])
    with pytest.raises(ReportError, match=status.upper()):
        job(settings, ui).run(page)
    assert status.upper() in settings.log_file.read_text(encoding="utf-8")


def test_expired_session_is_remembered(page, site, settings, ui):
    site.pages["/reporting/history"] = "REDIRECT https://www.amazon.com/ap/signin"
    site.pages["/ap/signin"] = "<form><input name='otpCode'></form>"
    with pytest.raises(AuthRequired):
        job(settings, ui).run(page)
    assert State(settings.data_dir / "state.json").data["auth_required"]
    site.pages["/reporting/history"] = history_html([DONE])  # signed in again
    flow = job(settings, ui)
    flow.sign_in(page)
    assert "auth_required" not in State(settings.data_dir / "state.json").data


def test_session_ending_mid_run(page, site, settings, ui):
    site.pages["/reporting/history"] = history_html([("Processing", DONE[1], PERIOD, None)])
    settings.poll_seconds = 1
    flow = job(settings, ui)
    flow.sign_in(page)
    runs = flow.read_history(page)
    site.pages["/reporting/history"] = "<input type='password' name='password'>"
    with pytest.raises(AuthRequired, match="session ended"):
        flow.wait_for_latest(page, runs)


def test_network_errors_back_off():
    waits: list = []
    attempts: list = []

    def fail():
        attempts.append(1)
        raise PlaywrightError("net::ERR_CONNECTION_RESET")

    with pytest.raises(PlaywrightError):
        retry(fail, attempts=3, retry_on=(PlaywrightError,), warn=lambda _: None, label="x", sleep=waits.append)
    assert (len(attempts), waits) == (3, [5, 10])


def test_lock_prevents_overlap_and_releases(tmp_path):
    first, second = RunLock(tmp_path / "run.lock"), RunLock(tmp_path / "run.lock")
    assert first.acquire()
    assert not second.acquire()
    first.release()
    assert second.acquire()
    second.release()


def test_interrupted_state_file_is_recovered(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"reports": {', encoding="utf-8")
    assert State(path).data["reports"] == {}


def test_alerts_once_then_recovery(tmp_path):
    state = State(tmp_path / "state.json")
    sent: list = []

    def send(url, title, text, colour):
        sent.append(title)

    for code, now in ((1, 0), (1, 600), (1, 13 * 3600), (0, 14 * 3600), (0, 15 * 3600)):
        alert_outcome(state, "https://hook", code, "m", print, send=send, now=now)
    assert [t.split("job ")[1] for t in sent] == ["failed (exit 1)", "failed (exit 1)", "recovered"]


def test_log_trim_and_redaction(tmp_path, ui, settings):
    ui.file(f"password {settings.password} at https://www.amazon.com/ap/signin?token=abc")
    text = settings.log_file.read_text(encoding="utf-8")
    assert settings.password not in text and "token=abc" not in text
    log = tmp_path / "cron.log"
    log.write_text("".join(f"line {i}\n" for i in range(200_000)), encoding="utf-8")
    trim_log(log, 1)
    assert log.stat().st_size <= 512 * 1024 and log.read_text().endswith("line 199999\n")
    assert list(tmp_path.glob("cron.log*")) == [log]


def test_cleanup_removes_only_old_job_files(settings, ui):
    import os

    old = settings.download_dir / "20261101-0000_report.csv"
    keep = settings.download_dir / "notes.csv"
    fresh = settings.download_dir / "20261204-0000_report.csv"
    saturday = settings.screenshot_dir / "20261205-230000_probe.html"
    sunday = settings.screenshot_dir / "20261206-010000_probe.png"
    stamps = {old: dt.datetime(2026, 11, 1), keep: dt.datetime(2026, 11, 1), fresh: dt.datetime(2026, 12, 4),
              saturday: dt.datetime(2026, 12, 5, 23), sunday: dt.datetime(2026, 12, 6, 1)}
    for path, when in stamps.items():
        path.write_text("x")
        os.utime(path, (when.timestamp(), when.timestamp()))
    cleanup(settings, ui, now=dt.datetime(2026, 12, 5, 23, 30))  # Saturday: this week's are kept
    assert saturday.exists() and not old.exists()
    cleanup(settings, ui, now=dt.datetime(2026, 12, 6, 2))  # Sunday
    assert not saturday.exists()
    assert sunday.exists() and keep.exists() and fresh.exists()


@pytest.mark.parametrize("now,sunday", [((2026, 11, 30), (2026, 11, 29)), ((2026, 12, 6), (2026, 12, 6)),
                                        ((2026, 12, 5), (2026, 11, 29))])
def test_last_sunday(now, sunday):
    assert last_sunday(dt.datetime(*now, 15, 0)) == dt.datetime(*sunday)
