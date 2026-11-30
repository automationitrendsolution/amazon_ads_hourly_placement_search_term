"""Session check -> report history -> monitoring -> download -> validation -> upsert -> summary."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from . import auth, history, warehouse
from .config import Settings
from .console import UI
from .errors import AuthRequired, ReportError
from .history import CANCELLED, COMPLETED, FAILED, PROCESSING, ReportRun
from .report import Report
from .runtime import State, retry


@dataclass
class Options:
    dry_run: bool = False
    reprocess: bool = False
    date_from: dt.date | None = None
    date_to: dt.date | None = None
    interactive: bool = False

    @property
    def backfill(self) -> bool:
        return self.date_from is not None


@dataclass
class Stats:
    authentication: str = "not checked"
    report_status: str = "-"
    report_created: str = "-"
    report_period: str = "-"
    download: str = "-"
    files: list[str] = field(default_factory=list)
    source: int = 0
    valid: int = 0
    skipped: int = 0
    duplicates: int = 0
    failed: int = 0
    counts: warehouse.Counts = field(default_factory=warehouse.Counts)
    database: str = "-"
    db_seconds: float = 0.0
    started: float = field(default_factory=time.monotonic)
    error: str = ""

    def pairs(self, settings: Settings, dry_run: bool) -> list[tuple[str, object]]:
        verb = "Would insert" if dry_run else "Inserted"
        out: list[tuple[str, object]] = [
            ("Authentication", self.authentication), ("Report", settings.report_name),
            ("Report status", self.report_status), ("Report created", self.report_created),
            ("Report period", self.report_period), ("Download", self.download),
            ("File", ", ".join(self.files) or "-"), ("Source records", f"{self.source:,}"),
            ("Valid records", f"{self.valid:,}"), (verb, f"{self.counts.inserted:,}"),
            ("Would update" if dry_run else "Updated", f"{self.counts.updated:,}"),
            ("Unchanged", f"{self.counts.unchanged:,}"), ("Older than stored", f"{self.counts.stale:,}"),
            ("Duplicates in file", f"{self.duplicates:,}"), ("Skipped (filtered)", f"{self.skipped:,}"),
            ("Failed (invalid)", f"{self.failed:,}"), ("Database", self.database),
            ("Database time", f"{self.db_seconds:.1f}s"), ("Total time", f"{time.monotonic() - self.started:.1f}s"),
        ]
        if self.error:
            out.append(("Error", self.error))
        return out


class Pipeline:
    def __init__(self, settings: Settings, ui: UI, state: State, options: Options,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.s, self.ui, self.state, self.o = settings, ui, state, options
        self.stats = Stats()
        self.sleep = sleep

    def _retry(self, fn, label: str):
        return retry(fn, attempts=self.s.max_retries, retry_on=(PlaywrightError,), warn=self.ui.warn, label=label,
                     sleep=self.sleep)

    # -- session -----------------------------------------------------------
    def sign_in(self, page: Page) -> str:
        # Once a sign-in needed a person, scheduled runs only look at the saved session; they do
        # not keep submitting the password (which sends OTPs and can lock the account).
        blocked = bool(self.state.data.get("auth_required")) and not self.o.interactive
        try:
            with self.ui.step("Checking the Amazon Ads session"):
                how = self._retry(lambda: auth.ensure_signed_in(
                    page, self.s, interactive=self.o.interactive, allow_credentials=not blocked,
                    prompt=self.ui.ask, announce=self.ui.info), "Opening Amazon Ads")
        except AuthRequired as exc:
            self.stats.authentication = "MANUAL SIGN-IN REQUIRED"
            self.state.data["auth_required"] = {"since": dt.datetime.now().isoformat(timespec="seconds"),
                                                "reason": self.ui.clean(exc)}
            self.state.save()
            raise
        self.stats.authentication = f"SUCCESS ({how})"
        if self.state.data.pop("auth_required", None):
            self.state.save()
        return how

    # -- report history ----------------------------------------------------
    def read_history(self, page: Page) -> list[ReportRun]:
        with self.ui.step("Reading report history"):
            runs = self._retry(lambda: history.find_runs(page, self.s), "Reading report history")
        self._show(runs)
        return runs

    def _show(self, runs: list[ReportRun]) -> None:
        self.ui.table("Report history", ("Status", "Date created", "Report period", "Recipient", "Download"),
                      [(r.status, r.created_text or "-", r.period_text or "-", r.recipient or "-",
                        "yes" if r.downloadable else "no") for r in runs[:8]])
        latest = runs[0]
        self.stats.report_status = latest.status
        self.stats.report_created = latest.created_text or "-"
        self.stats.report_period = latest.period_text or "-"

    def wait_for_latest(self, page: Page, runs: list[ReportRun]) -> list[ReportRun]:
        """Poll while the newest run is Processing, for a bounded time; the next cron run
        picks it up otherwise."""
        deadline = time.monotonic() + self.s.report_wait_minutes * 60
        while runs[0].status == PROCESSING and time.monotonic() + self.s.poll_seconds <= deadline:
            with self.ui.step(f"Report is processing; checking again in {self.s.poll_seconds:g}s"):
                self.sleep(self.s.poll_seconds)
                runs = self._retry(lambda: history.reload_runs(page, self.s), "Refreshing report history")
        self._show(runs)
        return runs

    def _loaded(self, run: ReportRun) -> bool:
        return bool(run.fingerprint) and run.fingerprint in self.state.data["reports"]

    def select(self, runs: list[ReportRun]) -> list[ReportRun]:
        """The runs to load, oldest first. Normally the newest completed run of each report
        period (e.g. "Today" and "Last seven days"); a backfill takes every completed run whose
        period touches the dates."""
        completed = [r for r in runs if r.status == COMPLETED and r.downloadable]
        if self.o.backfill:
            end = self.o.date_to or dt.date.today()
            chosen = []
            for run in completed:
                first = run.period_start or (run.created.date() if run.created else None)
                last = run.period_end or first
                if first and last and first <= end and last >= self.o.date_from:  # type: ignore[operator]
                    chosen.append(run)
                elif first is None:
                    self.ui.warn("A report run has no readable period and is left out of the backfill",
                                 run.created_text)
        else:
            newest: dict[str, ReportRun] = {}
            for run in completed:  # newest first
                newest.setdefault(run.period_text.strip().lower(), run)
            chosen = list(newest.values())
        if not (self.o.reprocess or self.o.dry_run):
            chosen = [r for r in chosen if not self._loaded(r)]
        return list(reversed(chosen))

    # -- load --------------------------------------------------------------
    def _database_note(self, message: str) -> None:
        (self.ui.info if message.startswith("created") else self.ui.warn)(message)

    def fetch(self, page: Page, run: ReportRun) -> Path:
        def attempt() -> Path:
            return history.download(page, self.s, run)

        with self.ui.step(f"Downloading the report created {run.created_text or '(date unknown)'}"):
            path = retry(attempt, attempts=self.s.max_retries, retry_on=(PlaywrightError, ReportError),
                         warn=self.ui.warn, label="Download", sleep=self.sleep)
        self.stats.download = "SUCCESS"
        self.stats.files.append(path.name)
        self.ui.file(f"downloaded file={path.name} bytes={path.stat().st_size}")
        return path

    def ingest(self, path: Path, *, report_id: str = "", created: dt.datetime | None = None) -> bool:
        """Validate one file and upsert it. Returns False when the same file was loaded before."""
        report = Report(path, self.s, self.o.date_from, self.o.date_to)
        with self.ui.step(f"Validating {path.name}"):
            parsed = report.validate()
        if parsed.sha256 in self.state.data["files"] and not (self.o.reprocess or self.o.backfill or self.o.dry_run):
            self.ui.info("This exact file is already loaded; nothing to write", path.name)
            return False
        st = self.stats
        st.source += parsed.source_records
        st.valid += parsed.valid
        st.skipped += parsed.skipped
        st.duplicates += parsed.duplicates
        st.failed += parsed.invalid
        self.ui.ok(f"{parsed.valid:,} valid of {parsed.source_records:,} rows",
                   f"{parsed.first_date} .. {parsed.last_date}, {len(parsed.hours)} distinct hours")
        if parsed.unmapped:
            self.ui.warn("Columns kept in extra_json (no table column): " + ", ".join(parsed.unmapped))
        for problem in parsed.rejects:
            self.ui.file(f"rejected row: {problem}", "WARNING")
        if parsed.invalid:
            self.ui.warn(f"{parsed.invalid:,} invalid rows skipped (details in cron.log)", parsed.rejects[0])
        if self.o.dry_run:
            self.ui.table("Column mapping", ("Report header", "Table column"), list(parsed.mapping.items()))
        if created is None:
            self.ui.warn("The report's creation date is unknown; the current time is used to order revisions")
            created = dt.datetime.now()
        started = time.monotonic()
        try:
            label = "Comparing with the database" if self.o.dry_run else f"Upserting into {warehouse.TABLE}"
            with self.ui.progress(label, parsed.valid) as advance:
                counts = warehouse.upsert(self.s, report.rows(), parsed.present, report_id=report_id,
                                          report_created=created, dry_run=self.o.dry_run, log=self._database_note,
                                          advance=advance)
        except Exception:
            st.database = "FAILED"
            raise
        finally:
            st.db_seconds += time.monotonic() - started
        st.counts.add(counts)
        took = max(time.monotonic() - started, 0.001)
        self.ui.file(f"database rows={parsed.valid} seconds={took:.0f} rows_per_second={parsed.valid / took:.0f}")
        st.database = "SUCCESS (read only)" if self.o.dry_run else "SUCCESS"
        self.ui.ok("Preview complete - nothing written" if self.o.dry_run else "Database updated",
                   f"{counts.inserted:,} new, {counts.updated:,} changed, {counts.unchanged:,} unchanged")
        if not (self.o.dry_run or self.o.backfill):  # a backfill may load only part of a file
            self.state.data["files"][parsed.sha256] = {"name": path.name,
                                                       "loaded": dt.datetime.now().isoformat(timespec="seconds")}
            self.state.save()
        return True

    # -- whole runs --------------------------------------------------------
    def run(self, page: Page, *, download_only: bool = False) -> str:
        """Returns the run's status word; raises JobError when it failed. A session that ends
        part-way is signed in again once (without a person) and the run starts over; whatever
        was already loaded is not loaded twice."""
        try:
            return self._run_once(page, download_only)
        except AuthRequired as exc:
            if not self.stats.authentication.startswith("SUCCESS"):
                raise  # sign-in itself needs a person
            self.ui.warn("The session ended during the run; signing in again", exc)
            self.stats = Stats(started=self.stats.started)
            return self._run_once(page, download_only)

    def _run_once(self, page: Page, download_only: bool) -> str:
        self.ui.section("Authentication")
        self.sign_in(page)
        self.ui.section("Report monitoring")
        runs = self.read_history(page)
        if runs[0].status == PROCESSING and not self.o.backfill:
            runs = self.wait_for_latest(page, runs)
        latest = runs[0]
        broken = latest.status in (FAILED, CANCELLED)
        if broken:
            self.ui.warn(f"The newest report run is {latest.status}; the next run checks again", latest.created_text)

        done = [r for r in runs if r.status == COMPLETED]
        if done and not any(r.downloadable for r in done):
            raise ReportError("Completed report runs are listed, but no download control was found on them. "
                              "Run --probe and check the saved page.")
        targets = self.select(runs)
        if not targets:
            if broken:
                raise ReportError(f"The newest report run is {latest.status} and there is nothing else to load.")
            if latest.status == PROCESSING:
                self.ui.info("Still processing; the next scheduled run picks it up")
                return "PENDING"
            if latest.status != COMPLETED and not self.o.backfill:
                raise ReportError(f"The newest report run has status {latest.status}; nothing can be downloaded.")
            self.stats.download = "not needed"
            self.ui.info("Nothing new: the completed reports are already loaded")
            return "NOTHING NEW"

        if download_only and self.o.dry_run:
            for run in targets:
                self.ui.ok("Would download the report", f"created {run.created_text or '-'}, "
                           f"period {run.period_text or '-'}")
            self.stats.download = "skipped (dry run)"
            return "DRY RUN"
        self.ui.section("Download and load")
        wrote = False
        failures: list[Exception] = []
        for run in targets:
            # One bad report does not hold back the others; it stays unloaded, so the next
            # run tries it again.
            try:
                path = self.fetch(page, run)
                if download_only:
                    self.ui.ok("Saved", str(path))
                    continue
                wrote = self.ingest(path, report_id=run.report_id, created=run.created) or wrote
            except (ReportError, PlaywrightError) as exc:
                self.ui.error(f"Report created {run.created_text or '-'} ({run.period_text or '-'}) failed", exc)
                failures.append(exc)
                continue
            if run.fingerprint and not (self.o.dry_run or self.o.backfill):
                self.state.data["reports"][run.fingerprint] = {
                    "file": path.name, "loaded": dt.datetime.now().isoformat(timespec="seconds")}
                self.state.save()
        if failures:
            raise ReportError(f"{len(failures)} of {len(targets)} reports failed. First: {failures[0]}")
        if self.o.dry_run:
            return "DRY RUN"
        return "COMPLETED" if wrote or download_only else "NOTHING NEW"


def cleanup(settings: Settings, ui: UI) -> None:
    """Remove old downloads and failure screenshots."""
    cutoff = time.time() - settings.keep_download_days * 86400
    removed = 0
    for folder in (settings.download_dir, settings.screenshot_dir):
        for path in folder.glob("*") if folder.exists() else ():
            # Only files this job made (they start with a timestamp), in case the folder is shared.
            if path.is_file() and path.name[:8].isdigit() and path.stat().st_mtime < cutoff:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
    if removed:
        ui.file(f"removed {removed} files older than {settings.keep_download_days} days")
