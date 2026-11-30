"""Run lock, saved state, retry with backoff, and failure alerts."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, TypeVar

T = TypeVar("T")
ALERT_REMIND_SECONDS = 12 * 3600
STATE_KEEP = 500


class RunLock:
    """An OS file lock: released by the kernel if the process dies, so it never goes stale."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: IO[str] | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+")
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is not None:
            self._handle.close()  # closing the handle drops the lock
            self._handle = None


class State:
    """What earlier runs did (data/state.json): which reports are loaded, whether a person is
    needed to sign in, and which alerts were sent."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        for key in ("reports", "files", "alerts"):
            self.data.setdefault(key, {})

    def save(self) -> None:
        for key in ("reports", "files"):
            entries = self.data[key]
            while len(entries) > STATE_KEEP:
                entries.pop(next(iter(entries)))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, self.path)  # atomic: an interrupted run never leaves half a file


def retry(fn: Callable[[], T], *, attempts: int, retry_on: tuple[type[BaseException], ...],
          warn: Callable[[str], None], label: str, delay: float = 5,
          sleep: Callable[[float], None] = time.sleep) -> T:
    """Exponential backoff: delay, 2x delay, 4x delay ..."""
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except retry_on as exc:
            if attempt >= attempts:
                raise
            wait = delay * 2 ** (attempt - 1)
            first = (str(exc).splitlines() or [type(exc).__name__])[0]
            warn(f"{label} failed (attempt {attempt}/{attempts}), retrying in {wait:g}s: {first}")
            sleep(wait)
    raise AssertionError("unreachable")


def post_teams(url: str, title: str, text: str, colour: str) -> None:
    payload = {"@type": "MessageCard", "@context": "http://schema.org/extensions", "themeColor": colour,
               "summary": title, "title": title, "text": text}
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:
        response.read()


def alert_outcome(state: State, webhook: str, code: int, message: str, warn: Callable[[str], None],
                  send: Callable[[str, str, str, str], None] = post_teams, now: float | None = None) -> None:
    """One card when a scheduled run starts failing, a reminder every 12 h while it stays
    broken, and one "recovered" card after the first good run."""
    if not webhook:
        return
    now = time.time() if now is None else now
    open_alert = state.data["alerts"].get("job")
    try:
        if code:
            if open_alert and open_alert["code"] == code and now - open_alert["sent"] < ALERT_REMIND_SECONDS:
                return
            action = " Sign in again by hand: ./run_amazon_ads_hourly_placement.sh --login" if code == 3 else ""
            send(webhook, f"Amazon Ads hourly placement job failed (exit {code})", message + action, "DC3545")
            state.data["alerts"]["job"] = {"code": code, "sent": now}
        elif open_alert:
            send(webhook, "Amazon Ads hourly placement job recovered", message, "28A745")
            del state.data["alerts"]["job"]
        else:
            return
        state.save()
    except Exception as exc:  # noqa: BLE001 - an alert that cannot be sent must not fail the run
        warn(f"alert could not be sent: {type(exc).__name__}")
