"""One writer, two audiences: a person at a terminal gets panels, spinners and progress bars
(Rich); logs/cron.log gets one plain, timestamped line per event, for scheduled and manual runs
alike. Every message is stripped of secrets and URL query strings (Amazon puts tokens there).
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sys
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from . import JOB

_URL_QUERY = re.compile(r"(https?://[^\s'\"?#]+)[?#][^\s'\"]*")
_STYLES = {"ok": "bold green", "warn": "bold yellow", "error": "bold red", "info": "cyan"}
_GLYPHS = {"ok": "✓", "warn": "!", "error": "✗", "info": "•"}


def trim_log(path: Path, max_mb: float) -> None:
    """Keep logs/cron.log one file: past the limit, only its newest half stays."""
    limit = int(max_mb * 1024 * 1024)
    try:
        if path.stat().st_size <= limit:
            return
        with path.open("r+b") as handle:
            handle.seek(-limit // 2, os.SEEK_END)
            handle.readline()
            tail = handle.read()
            handle.seek(0)
            handle.write(tail)
            handle.truncate()
    except OSError:
        pass


class UI:
    def __init__(self, log_file: Path, secrets: Sequence[str] = (), console: Console | None = None) -> None:
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure:
                reconfigure(errors="replace")
        self.console = console or Console(highlight=False)
        self.log_file = log_file
        self.run_id = uuid.uuid4().hex[:8]
        self.secrets = tuple(s for s in secrets if s and len(s) >= 4)
        self.warnings: list[str] = []
        self._status: Any = None
        log_file.parent.mkdir(parents=True, exist_ok=True)

    # -- plumbing ----------------------------------------------------------
    def clean(self, text: object) -> str:
        out = str(text)
        for secret in self.secrets:
            out = out.replace(secret, "***")
        return _URL_QUERY.sub(r"\1?<redacted>", out)

    def file(self, message: object, level: str = "INFO") -> None:
        """A line for logs/cron.log only."""
        stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
        text = " | ".join(part.strip() for part in self.clean(message).splitlines() if part.strip())
        try:
            with self.log_file.open("a", encoding="utf-8") as handle:
                handle.write(f"{stamp} {level:<7} {JOB} [{os.getpid()}] run={self.run_id}\t{text}\n")
        except OSError as exc:
            print(f"cannot write {self.log_file}: {exc}", file=sys.stderr)

    def _say(self, kind: str, message: object, detail: object = "") -> None:
        message, detail = self.clean(message), self.clean(detail)
        line = Text("  ")
        line.append(f"{_GLYPHS[kind]} ", style=_STYLES[kind])
        line.append(message)
        if detail:
            line.append(f"  {detail}", style="dim")
        self.console.print(line)
        level = {"warn": "WARNING", "error": "ERROR"}.get(kind, "INFO")
        self.file(f"{message} - {detail}" if detail else message, level)

    # -- statements --------------------------------------------------------
    def ok(self, message: object, detail: object = "") -> None:
        self._say("ok", message, detail)

    def info(self, message: object, detail: object = "") -> None:
        self._say("info", message, detail)

    def warn(self, message: object, detail: object = "") -> None:
        self.warnings.append(self.clean(message))
        self._say("warn", message, detail)

    def error(self, message: object, detail: object = "") -> None:
        self._say("error", message, detail)

    def plain(self, text: str) -> None:
        """Uncoloured output that is not a log event (DDL, cron line)."""
        self.console.print(text, markup=False, soft_wrap=True)

    # -- blocks ------------------------------------------------------------
    def banner(self, mode: str, pairs: Sequence[tuple[str, str]]) -> None:
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="dim", justify="right")
        grid.add_column(overflow="fold")
        for key, value in pairs:
            grid.add_row(key, escape(self.clean(value)))
        title = Text("AMAZON ADS  ·  HOURLY PLACEMENT SEARCH TERM", style="bold bright_white")
        sub = Text(f"{mode}   run {self.run_id}   {dt.datetime.now().astimezone():%d %b %Y %H:%M %Z}", style="magenta")
        self.console.print(Panel(Group(title, sub, Text(""), grid), box=box.DOUBLE, border_style="bright_blue",
                                 padding=(1, 3), expand=False))
        self.file(f"START {mode} | " + " | ".join(f"{k}={v}" for k, v in pairs))

    def section(self, title: str) -> None:
        self.console.print()
        self.console.rule(Text(title.upper(), style="bold bright_cyan"), style="bright_black", align="left")
        self.file(f"--- {title}")

    def table(self, title: str, headers: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
        table = Table(title=title, title_justify="left", box=box.ROUNDED, border_style="bright_black",
                      header_style="bold bright_cyan")
        for header in headers:
            table.add_column(header, overflow="fold")
        for row in rows:
            table.add_row(*(escape(self.clean(c)) for c in row))
        self.console.print(table)
        for row in rows:
            self.file(f"{title}: " + ", ".join(f"{h}={c}" for h, c in zip(headers, row)))

    def summary(self, pairs: Sequence[tuple[str, object]], status: str) -> None:
        good = status in ("COMPLETED", "NOTHING NEW", "PENDING", "DRY RUN")
        colour = "green" if status in ("COMPLETED", "NOTHING NEW") else "yellow" if good else "red"
        grid = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
        grid.add_column(style="dim")
        grid.add_column(justify="right", style="bold")
        for key, value in pairs:
            grid.add_row(key, escape(self.clean(value)))
        self.console.print()
        self.console.print(Panel(grid, title=Text(f" {status} ", style=f"bold white on {colour}"),
                                 subtitle=Text(f"log: {self.log_file.parent.name}/{self.log_file.name}", style="dim"), border_style=colour,
                                 box=box.HEAVY, padding=(0, 2), expand=False))
        self.file(f"SUMMARY status={status} | " + " | ".join(f"{k}={v}" for k, v in pairs),
                  "INFO" if good else "ERROR")

    # -- live --------------------------------------------------------------
    @contextmanager
    def step(self, label: str) -> Iterator[None]:
        """A spinner while the block runs, then a ✓ with the time it took."""
        started = time.monotonic()
        self.file(f"{label} ...")
        previous = self._status
        if previous is None:
            self._status = self.console.status(Text(label, style="cyan"), spinner="dots12")
            self._status.start()
        try:
            yield
        finally:
            if previous is None and self._status is not None:
                self._status.stop()
                self._status = None
        self.ok(label, f"{time.monotonic() - started:.1f}s")

    def update(self, text: str) -> None:
        if self._status is not None:
            self._status.update(Text(self.clean(text), style="cyan"))

    def ask(self, prompt: str) -> str:
        """Read a secret (OTP) without echo. Never logged."""
        import getpass

        if self._status is not None:
            self._status.stop()
        try:
            return getpass.getpass(prompt)
        finally:
            if self._status is not None:
                self._status.start()

    @contextmanager
    def progress(self, label: str, total: int) -> Iterator[Any]:
        """Yields advance(n)."""
        with Progress(SpinnerColumn("dots12"), TextColumn("[cyan]{task.description}"),
                      BarColumn(bar_width=32, complete_style="bright_green"), MofNCompleteColumn(),
                      TimeElapsedColumn(), console=self.console, transient=True) as bar:
            task = bar.add_task(label, total=total)
            yield lambda n: bar.advance(task, n)
