"""Playwright Chromium on a persistent profile, which keeps Amazon Ads signed in between runs.

Only one process may use a profile; the job's run lock guarantees that.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright
from playwright.sync_api import Error as PlaywrightError

from .config import Settings
from .errors import JobError


def settle(page: Page, timeout_ms: int = 10_000) -> None:
    """Wait for the page to stop loading; Amazon's console never goes fully idle, so a timeout
    here is normal."""
    for state in ("domcontentloaded", "networkidle"):
        try:
            page.wait_for_load_state(state, timeout=timeout_ms)  # type: ignore[arg-type]
        except PlaywrightError:
            pass


def screenshot(page: Page, folder: Path, label: str) -> Path | None:
    """A picture of a failed page. Password and code fields are masked."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-") or "page"
    path = folder / f"{dt.datetime.now():%Y%m%d-%H%M%S}_{safe}.png"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        secret = page.locator("input[type='password'], input[name='otpCode'], input[name='code']")
        page.screenshot(path=str(path), full_page=True, mask=[secret], timeout=15_000)
        path.chmod(0o600)
        return path
    except (PlaywrightError, OSError):
        return None


def clear_stale_locks(profile: Path) -> bool:
    """A killed Chromium leaves lock files that stop the next start. Safe to remove: the caller
    holds the job's run lock, so no other run is using this profile."""
    removed = False
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        path = profile / name
        if path.is_symlink() or path.exists():
            try:
                path.unlink()
                removed = True
            except OSError:
                pass
    return removed


def install_chromium() -> bool:
    """Download the browser this Playwright version needs (e.g. after an upgrade)."""
    try:
        done = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                              capture_output=True, timeout=600, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _launch(playwright: Playwright, settings: Settings, headless: bool,
            warn: Callable[[str], None]) -> BrowserContext:
    if clear_stale_locks(settings.profile_dir):
        warn("Removed browser lock files left by an earlier run")
    for attempt in (1, 2):
        try:
            return playwright.chromium.launch_persistent_context(
                user_data_dir=str(settings.profile_dir),
                headless=headless,
                accept_downloads=True,
                viewport={"width": 1920, "height": 1200},
                locale="en-US",
                args=["--disable-dev-shm-usage"],
            )
        except PlaywrightError as exc:
            first = (str(exc).splitlines() or ["unknown error"])[0]
            if attempt == 1 and "Executable doesn't exist" in str(exc):
                warn("Chromium is not installed; installing it")
                if install_chromium():
                    continue
            elif attempt == 1:
                warn(f"Chromium did not start, trying once more: {first}")
                continue
            raise JobError(f"Chromium did not start: {first}. Install it with "
                           "'.venv/bin/python -m playwright install --with-deps chromium'.") from exc
    raise AssertionError("unreachable")


@contextmanager
def open_page(settings: Settings, *, headless: bool | None = None,
              warn: Callable[[str], None] = lambda _: None) -> Iterator[Page]:
    """The profile's page. The browser is closed even when the body raises."""
    settings.ensure_dirs()
    with sync_playwright() as playwright:
        context = _launch(playwright, settings, settings.headless if headless is None else headless, warn)
        try:
            context.set_default_timeout(settings.timeout_seconds * 1000)
            context.set_default_navigation_timeout(settings.timeout_seconds * 1000)
            yield context.pages[0] if context.pages else context.new_page()
        finally:
            try:
                context.close()
            except PlaywrightError:
                pass
