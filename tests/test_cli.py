"""Command-line rules and exit codes."""

from __future__ import annotations

import datetime as dt

import pytest

import update_hourly_placement as cli
from hpst import config, warehouse


@pytest.mark.parametrize("argv", [["--to", "2026-01-01"], ["--check", "--dry-run"], ["--login", "--status"],
                                  ["--as-of", "2026-01-01"], ["--from", "2026-02-01", "--to", "2026-01-01"]])
def test_contradictory_options_are_refused(argv):
    with pytest.raises(SystemExit):
        cli.parse_args(argv)


@pytest.mark.parametrize("argv", [[], ["--download"], ["--init-db"], ["--ingest-file", "x.csv"],
                                  ["--from", "2026-01-01"]])
def test_dry_run_is_accepted_where_something_would_be_written(argv):
    assert cli.parse_args([*argv, "--dry-run"]).dry_run


def test_init_db_dry_run_creates_nothing(db_settings, ui):
    assert cli.dispatch(cli.parse_args(["--init-db", "--dry-run"]), db_settings, ui, None) == (0, "")
    assert "does not exist" in warehouse.summary(db_settings)
    cli.dispatch(cli.parse_args(["--init-db"]), db_settings, ui, None)
    assert "connected" in warehouse.summary(db_settings)
    assert "does not exist" not in warehouse.summary(db_settings)


@pytest.mark.parametrize("terminal", [True, False])
def test_only_a_terminal_run_may_ask_for_the_otp(monkeypatch, settings, ui, terminal):
    from contextlib import nullcontext

    from hpst import browser, pipeline

    asked: list = []
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: terminal, raising=False)
    monkeypatch.setattr(browser, "open_page", lambda *a, **k: nullcontext(None))
    monkeypatch.setattr(pipeline.Pipeline, "sign_in", lambda self, page: asked.append(self.o.interactive) or "reused")
    monkeypatch.setattr(pipeline.Pipeline, "read_history", lambda self, page: [])
    cli.dispatch(cli.parse_args(["--check-report"]), settings, ui, None)
    assert asked == [terminal]


@pytest.mark.parametrize("minutes,fields", [(20, "*/20 * * * *"), (60, "0 * * * *"), (120, "0 */2 * * *"),
                                            (1440, "0 0 * * *")])
def test_cron_schedule(minutes, fields):
    assert cli.cron_schedule(minutes) == fields


def test_default_action_is_the_cron_run():
    assert cli.parse_args([]).action == "run"
    assert cli.parse_args(["--ingest-file", "x.csv", "--dry-run"]).action == "ingest_file"


def test_created_time_from_a_downloaded_name(tmp_path):
    path = tmp_path / "20261130-0915_report.csv"
    path.write_text("x")
    assert cli.file_created(path) == dt.datetime(2026, 11, 30, 9, 15)


def test_missing_settings_are_named(monkeypatch):
    for name in [n for names in config.DB_KEYS.values() for n in names] + ["AMAZON_ADS_REPORT_URL",
                                                                          "AMAZON_ADS_EMAIL"]:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(config.ConfigError, match="AMAZON_ADS_REPORT_URL.*SOURCE_DB_HOST"):
        config.from_env(need_ads=True, need_db=True)


def test_only_amazon_ads_urls_are_accepted(monkeypatch):
    monkeypatch.setenv("AMAZON_ADS_REPORT_URL", "https://advertising.amazon.com.evil.io/x")
    with pytest.raises(config.ConfigError):
        config.from_env()


def test_env_file_quotes_and_comments(tmp_path, monkeypatch):
    for key in ("T_QUOTED", "T_PLAIN"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    path.write_text("T_QUOTED='a #b' # note\nT_PLAIN=abc # note", encoding="utf-8")
    config.load_env(path)
    import os

    assert (os.environ.pop("T_QUOTED"), os.environ.pop("T_PLAIN")) == ("a #b", "abc")
