"""Report monitoring and download on fake report-history pages."""

from __future__ import annotations

import datetime as dt

import pytest
from conftest import REPORT, URL, history_html

from hpst import history
from hpst.errors import ReportError

NEW = ("Completed", "Nov 30, 2026 9:15 AM", "Nov 23, 2026 - Nov 29, 2026", "/files/new")
OLD = ("Completed", "Nov 29, 2026 9:15 AM", "Nov 22, 2026 - Nov 28, 2026", "/files/old")


def runs_for(page, site, settings, html):
    site.pages["/reporting/history"] = html
    page.goto(URL)
    return history.find_runs(page, settings, wait_seconds=2)


@pytest.mark.parametrize("text,status", [("Processing", history.PROCESSING), ("Completed", history.COMPLETED),
                                         ("Failed", history.FAILED), ("Cancelled", history.CANCELLED)])
def test_statuses(page, site, settings, text, status):
    run = runs_for(page, site, settings, history_html([(text, NEW[1], NEW[2], None)]))[0]
    assert run.status == status


def test_newest_first_with_dates(page, site, settings):
    runs = runs_for(page, site, settings, history_html([OLD, NEW]))
    assert [r.created for r in runs] == [dt.datetime(2026, 11, 30, 9, 15), dt.datetime(2026, 11, 29, 9, 15)]
    assert (runs[0].period_start, runs[0].period_end) == (dt.date(2026, 11, 23), dt.date(2026, 11, 29))
    assert runs[0].downloadable and runs[0].recipient == "ops@example.com"


def test_unrelated_report_is_not_found(page, site, settings):
    with pytest.raises(ReportError, match="not found"):
        runs_for(page, site, settings, history_html([NEW], heading=REPORT + "_v2"))


def test_report_list_opens_the_named_report_only(page, site, settings):
    site.pages["/reporting/one"] = history_html([NEW])
    listing = ("<html><body><table><tr><th>Report name</th><th>Type</th></tr>"
               f"<tr><td><a href='/reporting/other'>{REPORT}_old</a></td><td>x</td></tr>"
               f"<tr><td><a href='/reporting/one'>{REPORT}</a></td><td>x</td></tr></table></body></html>")
    runs = runs_for(page, site, settings, listing)
    assert runs[0].created_text == NEW[1] and page.url.endswith("/reporting/one")


def test_split_aria_grid(page, site, settings):
    def row(key, cells):
        return f"<div role='row' row-index='{key}'>{cells}</div>"

    def head(i, label):
        return f"<div role='columnheader' aria-colindex='{i}'>{label}</div>"

    def cell(i, text):
        return f"<div role='gridcell' aria-colindex='{i}'>{text}</div>"

    html = ("<html><body><div role='grid'><div>" + row("h", head(1, "Report name") + head(2, "Status")
            + head(3, "Date created") + head(4, "Download")) + row(0, cell(1, REPORT)) + row(1, cell(1, "another"))
            + "</div><div>" + row(0, cell(2, "Completed") + cell(3, NEW[1])
                                  + cell(4, "<button aria-label='Download'>⤓</button>"))
            + row(1, cell(2, "Completed") + cell(3, NEW[1]) + cell(4, "")) + "</div></div></body></html>")
    runs = runs_for(page, site, settings, html)
    assert len(runs) == 1 and runs[0].downloadable


def test_download(page, site, settings):
    site.files["/files/new"] = b"a,b\n1,2\n"
    run = runs_for(page, site, settings, history_html([NEW, OLD]))[0]
    path = history.download(page, settings, run)
    assert path.read_bytes() == b"a,b\n1,2\n" and path.name.startswith("20261130-0915_")
    assert not list(settings.download_dir.glob("*.part"))


def test_empty_download_fails(page, site, settings):
    site.files["/files/new"] = b""
    run = runs_for(page, site, settings, history_html([NEW]))[0]
    with pytest.raises(ReportError, match="empty"):
        history.download(page, settings, run)
    assert not list(settings.download_dir.iterdir())


def test_download_that_never_starts(page, site, settings):
    settings.timeout_seconds = 5
    html = history_html([NEW]).replace("href='/files/new'", "")
    run = runs_for(page, site, settings, html)[0]
    with pytest.raises(ReportError, match="did not start"):
        history.download(page, settings, run)


def test_amazon_console_layout(page, site, settings):
    """The columns and wording seen in the live console on 30 Nov 2026 (no download control)."""
    def row(time, period):
        return (f"<tr><td><button>Completed</button></td><td><div>30 Nov 2026</div><div>{time} GMT+5:30</div></td>"
                f"<td>{period}</td><td>ops@example.com</td></tr>")

    html = (f"<html><body><h1>{REPORT}</h1><table><thead><tr><th>Report status <i>i</i></th><th>Date created</th>"
            "<th>Report period</th><th>Sent to</th></tr></thead><tbody>" + row("11:37", "Today")
            + row("11:30", "Last seven days") + "</tbody></table></body></html>")
    today, week = runs_for(page, site, settings, html)
    assert today.status == week.status == history.COMPLETED
    assert today.created == dt.datetime(2026, 11, 30, 6, 7) and today.recipient == "ops@example.com"
    assert today.period_start == today.period_end == dt.date(2026, 11, 30)
    assert (week.period_start, week.period_end) == (dt.date(2026, 11, 23), dt.date(2026, 11, 30))
    assert not today.downloadable


def test_live_list_then_history_panel(page, site, settings):
    """As the live console works: a list of all reports, whose name link replaces it with a
    panel titled in an <h4>, offering a Download link on each run."""
    site.files["/reporting/subscriptions/c2b096d4-ea96-41ed-9b2f-8966e6b3087f/download-report/one"] = b"a\n1\n"
    panel = ("<button>Close report</button><h4>" + REPORT + " </h4><table><thead><tr><th>Report status</th>"
             "<th>Date created</th><th>Report period</th><th>Sent to</th><th>Actions</th></tr></thead><tbody><tr>"
             "<td>Completed</td><td><div>30 Nov 2026</div><div>11:37 GMT+5:30</div></td><td>Today</td>"
             "<td>ops@example.com</td><td><a href='/reporting/subscriptions/c2b096d4-ea96-41ed-9b2f-8966e6b3087f"
             "/download-report/one'>Download</a></td></tr></tbody></table>")
    listing = ("<html><body><table><thead><tr><th>Report name</th><th>Report status</th><th>Created on</th></tr>"
               "</thead><tbody><tr><td><a href='#' onclick=\"setTimeout(()=>document.body.innerHTML="
               "document.getElementById('p').innerHTML,1500);return false\">" + REPORT + "</a></td>"
               "<td>Completed</td><td>30 Nov 2026 11:30 GMT+5:30</td></tr></tbody></table>"
               "<template id='p'>" + panel + "</template></body></html>")
    site.pages["/reporting/history"] = listing
    page.goto(URL)
    runs = history.find_runs(page, settings, wait_seconds=5)
    assert [(r.status, r.period_text, r.downloadable) for r in runs] == [(history.COMPLETED, "Today", True)]
    assert runs[0].report_id == "c2b096d4-ea96-41ed-9b2f-8966e6b3087f"
    assert history.download(page, settings, runs[0]).read_bytes() == b"a\n1\n"


@pytest.mark.parametrize("text", ["30 Nov 2026\n11:30 GMT+5:30", "Nov 30, 2026\n1:00 AM EST",
                                  "Nov 30, 2026 6:00 AM UTC", "Nov 29, 2026 10:00 PM PST"])
def test_one_report_is_one_time_on_every_machine(text):
    assert history.parse_when(text) == dt.datetime(2026, 11, 30, 6, 0)


@pytest.mark.parametrize("text", ["11/30/2026, 9:15 AM", "30 Nov 2026 09:15", "Nov 30, 2026 at 9:15 AM"])
def test_created_formats_without_a_zone(text):
    assert history.parse_when(text) == dt.datetime(2026, 11, 30, 9, 15)
