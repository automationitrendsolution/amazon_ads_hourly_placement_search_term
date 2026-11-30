"""Shared fixtures. Browser tests drive a real Chromium against fake Amazon pages served by
request interception (nothing reaches Amazon); database tests use a throwaway MySQL named by
HPST_TEST_DB (host:port:user:password:database) and are skipped without it.
"""

from __future__ import annotations

import csv
import os
from pathlib import Path

import pytest
from rich.console import Console

from hpst import config
from hpst.console import UI

REPORT = "hourly_placement_search_term_Automation"
URL = "https://advertising.amazon.com/reporting/history?entityId=ENTITY1"
HEADERS = ["Date", "Hour", "Campaign ID", "Campaign name", "Campaign country", "Advertised product ID",
           "Advertised product marketplace", "Placement classification", "Target bid", "Targeting",
           "Targeting match type", "Ad group ID", "Search term", "Impressions", "Clicks", "Total cost (USD)",
           "Purchases", "Sales (USD)"]


def record(**changes) -> dict:
    base = {"Date": "2026-11-29", "Hour": "13", "Campaign ID": "562945034735248", "Campaign name": "Campaign A",
            "Campaign country": "US", "Advertised product ID": "B0TEST0001",
            "Advertised product marketplace": "AMAZON.COM", "Placement classification": "Top of Search on-Amazon",
            "Target bid": "0.60", "Targeting": "outdoor lights", "Targeting match type": "BROAD",
            "Ad group ID": "562632870762530", "Search term": "outdoor lights für haus", "Impressions": "1,200",
            "Clicks": "3", "Total cost (USD)": "$1.2345", "Purchases": "1", "Sales (USD)": "19.99"}
    base.update(changes)
    return base


@pytest.fixture
def write_csv(tmp_path):
    def make(rows: list[dict], name: str = "report.csv", headers: list[str] | None = None) -> Path:
        path = tmp_path / name
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=headers or HEADERS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        return path

    return make


@pytest.fixture
def settings(tmp_path) -> config.Settings:
    s = config.Settings(report_url=URL, report_name=REPORT, email="ads@example.com", password="s3cret-pass")
    s.data_dir = tmp_path / "data"
    s.profile_dir = s.data_dir / "profile"
    s.download_dir = s.data_dir / "downloads"
    s.log_file = tmp_path / "logs" / "cron.log"
    s.timeout_seconds = 8
    s.max_retries = 2
    s.batch_size = 2
    s.db_workers = 1  # batch order matters to the failure tests
    s.ensure_dirs()
    return s


@pytest.fixture
def db_settings(settings):
    raw = os.environ.get("HPST_TEST_DB")
    if not raw:
        pytest.skip("HPST_TEST_DB is not set")
    settings.db_host, port, settings.db_user, settings.db_password, settings.db_name = raw.split(":")
    settings.db_port = int(port)
    from hpst import warehouse

    conn = warehouse.connect(settings)
    with conn.cursor() as cur:
        cur.execute(f"DROP TABLE IF EXISTS `{warehouse.TABLE}`")
    conn.commit()
    conn.close()
    return settings


@pytest.fixture
def ui(settings) -> UI:
    return UI(settings.log_file, settings.secrets, console=Console(quiet=True))


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


class Site:
    """Fake Amazon: `pages` maps a URL path to HTML (or a callable returning it)."""

    def __init__(self) -> None:
        self.pages: dict = {}
        self.files: dict[str, bytes] = {}

    def handle(self, route) -> None:
        from urllib.parse import urlsplit

        path = urlsplit(route.request.url).path
        if path in self.files:
            route.fulfill(status=200, body=self.files[path], headers={
                "content-type": "text/csv", "content-disposition": 'attachment; filename="report.csv"'})
            return
        body = self.pages.get(path, "<html><body>not found</body></html>")
        if callable(body):
            body = body()
        if body.startswith("REDIRECT "):
            body = f"<script>location.replace('{body[9:]}')</script>"
        route.fulfill(status=200, body=body, content_type="text/html; charset=utf-8")


@pytest.fixture
def site():
    return Site()


@pytest.fixture
def page(browser, site):
    context = browser.new_context(accept_downloads=True)
    context.route("**/*", site.handle)
    tab = context.new_page()
    tab.set_default_timeout(8_000)
    yield tab
    context.close()


def history_html(rows: list[tuple], *, heading: str = REPORT) -> str:
    """rows: (status, created, period, download path or None)."""
    body = "".join(
        f"<tr><td>{status}</td><td>{created}</td><td>{period}</td><td>ops@example.com</td><td>"
        + (f"<a href='{href}' aria-label='Download report'>Download</a>" if href else "")
        + "</td></tr>" for status, created, period, href in rows)
    return (f"<html><body><h1>{heading}</h1><table><thead><tr><th>Status</th><th>Date created</th>"
            f"<th>Report period</th><th>Recipient</th><th>Download</th></tr></thead><tbody>{body}</tbody>"
            "</table></body></html>")
