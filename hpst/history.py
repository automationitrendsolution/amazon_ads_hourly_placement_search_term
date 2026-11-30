"""The report-history page: find the configured report's runs, read their status, download one.

Only rows that carry the exact report name are used - or, on a page whose heading is that name,
the rows of its history table. An unrelated report is never downloaded.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import Download, Page
from playwright.sync_api import Error as PlaywrightError

from .auth import detect
from .browser import screenshot, settle
from .config import Settings
from .errors import AuthRequired, ReportError

PROCESSING, COMPLETED, CANCELLED, FAILED, UNKNOWN = "PROCESSING", "COMPLETED", "CANCELLED", "FAILED", "UNKNOWN"
_STATUS = (
    (CANCELLED, r"cancell?ed"),
    (FAILED, r"failed|failure|error"),
    (PROCESSING, r"processing|pending|in progress|queued|running|generating|scheduled"),
    (COMPLETED, r"completed|complete|succeeded|success|ready|available"),
)
MAX_PAGES = 10
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)

# Runs in the page. Reads an ARIA grid (rows split across pinned containers share a row index)
# or plain tables, and tags each row's download control and report link.
READ_JS = r"""
(name) => {
  const clean = (s) => (s || '').replace(/ /g, ' ').replace(/[ \t]+/g, ' ').trim();
  const text = (el) => clean(el.innerText || el.textContent);
  document.querySelectorAll('[data-hpst-dl],[data-hpst-open]').forEach((e) => {
    e.removeAttribute('data-hpst-dl'); e.removeAttribute('data-hpst-open');
  });
  const rows = new Map();
  const add = (key, header, cell, el) => {
    const row = rows.get(key) || { key, cells: [], els: [] };
    if (cell) row.cells.push({ header, text: text(cell) });
    if (el && !row.els.includes(el)) row.els.push(el);
    rows.set(key, row);
  };
  document.querySelectorAll('[role="grid"], [role="treegrid"], [role="table"], table').forEach((grid, g) => {
    if (grid.parentElement && grid.parentElement.closest('[role="grid"], [role="treegrid"], [role="table"], table')) return;
    const heads = Array.from(grid.querySelectorAll('[role="columnheader"], thead th, tr > th'));
    const labels = {};
    heads.forEach((h, i) => {
      const k = h.getAttribute('aria-colindex') || h.getAttribute('col-id') || String(i);
      if (!(k in labels)) labels[k] = text(h).split('\n')[0];
    });
    const order = Object.values(labels);
    grid.querySelectorAll('[role="row"], tr').forEach((tr, i) => {
      const cells = tr.querySelectorAll(':scope > [role="gridcell"], :scope > [role="cell"], :scope > td, :scope > * > [role="gridcell"]');
      if (!cells.length) return;
      const key = g + ':' + (tr.getAttribute('aria-rowindex') || tr.getAttribute('row-index') || tr.getAttribute('row-id') || ('r' + i));
      add(key, '', null, tr);
      cells.forEach((cell, j) => {
        const k = cell.getAttribute('aria-colindex') || cell.getAttribute('col-id');
        add(key, (k && labels[k]) || order[j] || '', cell, tr);
      });
    });
  });
  const wanted = name.toLowerCase();
  const isName = (s) => s.split('\n').some((line) => clean(line).toLowerCase() === wanted);
  const dlRe = /download/i;
  const out = [];
  let n = 0;
  rows.forEach((row) => {
    const controls = row.els.flatMap((el) => Array.from(el.querySelectorAll('a, button, [role="button"], [download]')));
    const download = controls.find((c) => c.hasAttribute('download')
      || ['aria-label', 'title', 'data-testid', 'data-e2e-id', 'href', 'class'].some((a) => dlRe.test(c.getAttribute(a) || ''))
      || dlRe.test(text(c)) && !isName(text(c)));
    const link = controls.find((c) => isName(text(c)));
    if (download) download.setAttribute('data-hpst-dl', String(n));
    if (link) link.setAttribute('data-hpst-open', String(n));
    out.push({ token: n, cells: row.cells, named: row.cells.some((c) => isName(c.text)),
      download: !!download && !download.disabled && download.getAttribute('aria-disabled') !== 'true',
      href: download ? (download.getAttribute('href') || '') : '', link: !!link });
    n += 1;
  });
  const heading = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, [role="heading"]')).some((h) => isName(text(h)));
  return { rows: out, heading };
}
"""


@dataclass
class ReportRun:
    status: str
    created_text: str = ""
    created: dt.datetime | None = None
    period_text: str = ""
    period_start: dt.date | None = None
    period_end: dt.date | None = None
    recipient: str = ""
    downloadable: bool = False
    token: int = -1
    report_id: str = ""

    @property
    def fingerprint(self) -> str:
        """Identity of one run in the history. Empty when the page gives no created date."""
        return f"{self.created_text}|{self.period_text}" if self.created_text else ""


def classify(text: str) -> str:
    for status, pattern in _STATUS:
        if re.search(rf"\b({pattern})\b", text, re.IGNORECASE):
            return status
    return UNKNOWN


_DATE_FORMATS = ("%b %d, %Y %I:%M %p", "%b %d, %Y, %I:%M %p", "%B %d, %Y %I:%M %p", "%B %d, %Y, %I:%M %p",
                 "%b %d, %Y %H:%M", "%d %b %Y %H:%M", "%d %b %Y, %H:%M", "%m/%d/%Y %I:%M %p",
                 "%m/%d/%Y, %I:%M %p", "%m/%d/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                 "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%m/%d/%Y", "%Y-%m-%d")
_DATE_TOKEN = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}|[A-Z][a-z]{2,8}\.? \d{1,2},? \d{4}|"
                         r"\d{1,2} [A-Z][a-z]{2,8} \d{4}")


_ZONE_HOURS = {"UTC": 0, "GMT": 0, "BST": 1, "CET": 1, "CEST": 2, "IST": 5.5, "EST": -5, "EDT": -4, "CST": -6,
               "CDT": -5, "MST": -7, "MDT": -6, "PST": -8, "PDT": -7, "JST": 9}
_OFFSET = re.compile(r"\s*\(?(?:GMT|UTC)\s*([+-])(\d{1,2})(?::?(\d{2}))?\)?$")
_ZONE = re.compile(r"\s+\(?(?!AM\)?$|PM\)?$)([A-Z]{2,5})\)?$")


def _split_zone(value: str) -> tuple[str, dt.timedelta]:
    """("30 Nov 2026 11:37 GMT+5:30") -> ("30 Nov 2026 11:37", 5:30). No known zone: offset 0."""
    match = _OFFSET.search(value)
    if match:
        offset = dt.timedelta(hours=int(match[2]), minutes=int(match[3] or 0))
        return value[: match.start()], -offset if match[1] == "-" else offset
    match = _ZONE.search(value)
    if match:
        return value[: match.start()], dt.timedelta(hours=_ZONE_HOURS.get(match[1], 0))
    return value, dt.timedelta()


def parse_when(text: str, date_order: str = "MDY") -> dt.datetime | None:
    """A "Date created" cell as UTC, so the same report compares equal whichever time zone the
    machine's console shows it in ("11:30 GMT+5:30" is "1:00 AM EST")."""
    local = parse_local(text, date_order)
    if local is None:
        return None
    return local - _split_zone(" ".join(text.split()))[1]


def parse_local(text: str, date_order: str = "MDY") -> dt.datetime | None:
    """The date and time as written, ignoring any time zone."""
    value = " ".join(text.replace("\n", " ").replace(" at ", " ").split()).replace("Sept ", "Sep ")
    value = _split_zone(value)[0]
    formats: tuple[str, ...] = _DATE_FORMATS
    if date_order == "DMY":
        formats = tuple(f.replace("%m/%d", "%d/%m") for f in formats)
    for fmt in formats:
        try:
            return dt.datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


_NUMBER_WORDS = {"seven": 7, "fourteen": 14, "thirty": 30, "sixty": 60, "ninety": 90}


def parse_period(text: str, date_order: str = "MDY",
                 created: dt.date | None = None) -> tuple[dt.date | None, dt.date | None]:
    """The dates a "Report period" cell covers. Amazon also writes "Today", "Yesterday" or "Last
    seven days", counted from the day the run was created. These bounds only choose runs for a
    backfill (rows carry their own dates), so "last N days" is taken generously, up to that day."""
    if created:
        words = " ".join(text.lower().split())
        if words == "today":
            return created, created
        if words == "yesterday":
            day = created - dt.timedelta(days=1)
            return day, day
        match = re.fullmatch(r"last (\d+|[a-z]+) days?", words)
        if match:
            count = int(match[1]) if match[1].isdigit() else _NUMBER_WORDS.get(match[1], 0)
            if count:
                return created - dt.timedelta(days=count), created
    found = [parsed.date() for token in _DATE_TOKEN.findall(text)
             if (parsed := parse_local(token.replace(".", ""), date_order))]
    return (min(found), max(found)) if found else (None, None)


def _cell(cells: list[dict], *words: str) -> str:
    for word in words:
        for cell in cells:
            if word in cell["header"].lower():
                return cell["text"]
    return ""


def to_run(row: dict, settings: Settings) -> ReportRun | None:
    cells = row["cells"]
    status_text = _cell(cells, "status")
    if not status_text:  # no status column: look in every cell except the one holding the name
        wanted = settings.report_name.lower()
        status_text = " ".join(c["text"] for c in cells if wanted not in c["text"].lower())
    status = classify(status_text)
    created = _cell(cells, "date created", "created", "generated", "requested", "run date")
    period = _cell(cells, "report period", "period", "date range")
    if status == UNKNOWN and row["download"]:
        status = COMPLETED
    if status == UNKNOWN and not created:
        return None
    when = parse_when(created, settings.date_order)
    shown = parse_local(created, settings.date_order)  # "Today" means the day the console shows
    start, end = parse_period(period, settings.date_order, shown.date() if shown else None)
    uuid = _UUID.search(row.get("href") or "") or _UUID.search(settings.report_url)
    return ReportRun(status=status, created_text=created, created=when,
                     period_text=period, period_start=start, period_end=end,
                     recipient=_cell(cells, "recipient", "sent to", "email"), downloadable=row["download"],
                     token=row["token"], report_id=uuid.group(0) if uuid else "")


def newest_first(runs: list[ReportRun]) -> list[ReportRun]:
    """By date created; when a date cannot be read the page's own order (newest first) is kept."""
    if runs and all(r.created for r in runs):
        return sorted(runs, key=lambda r: r.created or dt.datetime.min, reverse=True)
    return list(runs)


def _read(page: Page, settings: Settings) -> tuple[list[ReportRun], int | None]:
    """(runs of the report on this page, token of a name link to open when there is no run yet)."""
    seen = page.evaluate(READ_JS, settings.report_name)
    named = [r for r in seen["rows"] if r["named"]]
    # The list of all reports has a "Report name" column; a report's own history does not.
    history_rows = [r for r in seen["rows"] if not _is_listing(r)] if seen["heading"] else []
    runs = [run for row in history_rows if (run := to_run(row, settings))]
    if not runs:
        # a table that names the report on each row and offers the download there
        runs = [run for row in named if (not _is_listing(row) or row["download"])
                and (run := to_run(row, settings))]
    if runs:
        return runs, None
    return [], next((r["token"] for r in named if r["link"]), None)  # the history is behind the name


def _is_listing(row: dict) -> bool:
    return any("report name" in cell["header"].lower() for cell in row["cells"])


def _wait_read(page: Page, settings: Settings, seconds: float) -> tuple[list[ReportRun], int | None]:
    waited = 0.0
    while True:
        if detect(page) not in ("signed_in",):
            raise AuthRequired("The Amazon Ads session ended while reading the report history.")
        runs, token = _read(page, settings)
        if runs or token is not None or waited >= seconds:
            return runs, token
        page.wait_for_timeout(1_000)
        waited += 1


def _next_page(page: Page) -> bool:
    button = page.get_by_role("button", name=re.compile(r"next( page)?$", re.IGNORECASE)).or_(
        page.get_by_label(re.compile(r"^next page$", re.IGNORECASE))).first
    try:
        if not button.count() or not button.is_visible() or not button.is_enabled() \
                or button.get_attribute("aria-disabled") == "true":
            return False
        button.click()
        page.wait_for_timeout(1_500)
        return True
    except PlaywrightError:
        return False


def _search(page: Page, name: str) -> None:
    box = page.locator("input[type='search'], input[placeholder*='search' i], input[aria-label*='search' i]").first
    try:
        if box.count() and box.is_visible():
            box.fill(name)
            box.press("Enter")
            settle(page)
    except PlaywrightError:
        pass


def find_runs(page: Page, settings: Settings, *, wait_seconds: float = 30) -> list[ReportRun]:
    """The report's runs, newest first. Leaves the browser on the page that lists them."""
    runs, token = _wait_read(page, settings, wait_seconds)
    if not runs and token is None:
        _search(page, settings.report_name)
        runs, token = _wait_read(page, settings, min(wait_seconds, 10))
    pages = 1
    while not runs and token is None and pages < MAX_PAGES and _next_page(page):
        pages += 1
        runs, token = _wait_read(page, settings, min(wait_seconds, 10))
    if not runs and token is not None:
        page.locator(f"[data-hpst-open='{token}']").first.click()
        settle(page)
        waited = 0.0
        while not runs and waited < wait_seconds:  # the list stays on screen while the history opens
            runs, _ = _wait_read(page, settings, 0)
            if not runs:
                page.wait_for_timeout(1_000)
                waited += 1
    if not runs:
        shot = screenshot(page, settings.screenshot_dir, "report-not-found")
        raise ReportError(f"Report {settings.report_name!r} was not found on the report history page."
                          + (f" Screenshot: {shot}" if shot else ""))
    return newest_first(runs)


def reload_runs(page: Page, settings: Settings) -> list[ReportRun]:
    page.reload(wait_until="domcontentloaded")
    settle(page)
    return find_runs(page, settings)


def _safe_name(run: ReportRun, suggested: str) -> str:
    stamp = f"{run.created:%Y%m%d-%H%M}" if run.created else f"{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M%S}"
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(suggested).name).strip("._") or "report.csv"
    return f"{stamp}_{name[-150:]}"


def download(page: Page, settings: Settings, run: ReportRun) -> Path:
    """Download one completed run. The file appears under its final name only when complete."""
    current = _read(page, settings)[0]  # re-tags the controls; the page may have redrawn
    match = next((r for r in current if (r.fingerprint == run.fingerprint if run.fingerprint else r.token == run.token)),
                 None)
    if match is None or not match.downloadable:
        raise ReportError("The report's download control is no longer on the page.")
    received: list[Download] = []

    def keep(item: Download) -> None:
        received.append(item)

    def watch(target: Page) -> None:
        target.on("download", keep)

    watch(page)
    page.context.on("page", watch)  # some downloads open in a new tab
    try:
        page.locator(f"[data-hpst-dl='{match.token}']").first.click()
        waited = 0
        menu_tried = False
        while not received and waited < settings.timeout_seconds * 1000:
            page.wait_for_timeout(500)
            waited += 500
            if not received and not menu_tried and waited >= 3_000:  # the button opened a format menu
                item = page.get_by_role("menuitem", name=re.compile(r"csv|download", re.IGNORECASE)).first
                if item.count() and item.is_visible():
                    menu_tried = True
                    item.click()
        if not received:
            shot = screenshot(page, settings.screenshot_dir, "download-timeout")
            raise ReportError(f"The download did not start within {settings.timeout_seconds}s."
                              + (f" Screenshot: {shot}" if shot else ""))
        item_ = received[0]
        target = settings.download_dir / _safe_name(run, item_.suggested_filename)
        partial = target.with_name(target.name + ".part")
        failure = item_.failure()  # blocks until the transfer ends
        if failure:
            raise ReportError(f"The download failed: {failure}")
        item_.save_as(str(partial))
        if not partial.stat().st_size:
            partial.unlink()
            raise ReportError("The downloaded file is empty.")
        partial.replace(target)
        target.chmod(0o600)
        return target
    finally:
        page.context.remove_listener("page", watch)
        page.remove_listener("download", keep)


def probe(page: Page, settings: Settings) -> dict:
    """What the job sees on the page, for diagnosing a changed layout. Opens the report's
    history when it can, and saves the page's HTML beside the screenshot."""
    try:
        find_runs(page, settings, wait_seconds=15)
    except ReportError:
        pass
    saved = settings.screenshot_dir / f"{dt.datetime.now():%Y%m%d-%H%M%S}_probe.html"
    saved.write_text(page.content(), encoding="utf-8")
    saved.chmod(0o600)
    seen = page.evaluate(READ_JS, settings.report_name)
    return {"url": page.url.split("?")[0], "heading_matches": seen["heading"], "rows": seen["rows"][:20],
            "screenshot": str(screenshot(page, settings.screenshot_dir, "probe") or ""), "html": str(saved)}
