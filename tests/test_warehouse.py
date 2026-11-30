"""Upsert behaviour against a real MySQL."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pymysql
import pytest
from conftest import HEADERS, record

from hpst import warehouse
from hpst.errors import SchemaError
from hpst.report import Report

T1, T2, T3 = (dt.datetime(2026, 11, 30, hour) for hour in (1, 2, 3))


def load(path, settings, created=T1, **kwargs):
    report = Report(path, settings)
    parsed = report.validate()
    return warehouse.upsert(settings, report.rows(), parsed.present, report_id="r1", report_created=created, **kwargs)


def query(settings, sql):
    conn = warehouse.connect(settings)
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()
    finally:
        conn.close()


def count(settings):
    return query(settings, f"SELECT COUNT(*) FROM {warehouse.TABLE}")[0][0]


def hours(n):
    return [record(Hour=str(h)) for h in range(n)]


def test_insert_then_same_report_adds_nothing(db_settings, write_csv):
    path = write_csv(hours(5))
    assert load(path, db_settings).inserted == 5
    again = load(path, db_settings)
    assert (again.inserted, again.updated, again.unchanged, count(db_settings)) == (0, 0, 5, 5)
    assert warehouse.find_duplicates(db_settings, dt.date(2026, 11, 29), dt.date(2026, 11, 29)) == (5, [])


def test_revised_metrics_update_in_place(db_settings, write_csv):
    load(write_csv(hours(3)), db_settings)
    revised = hours(3)
    revised[1] = record(Hour="1", Clicks="99")
    result = load(write_csv(revised, "revised.csv"), db_settings, created=T2)
    assert (result.inserted, result.updated, result.unchanged, count(db_settings)) == (0, 1, 2, 3)
    assert query(db_settings, f"SELECT clicks FROM {warehouse.TABLE} WHERE hour = 1")[0][0] == 99


def test_older_report_never_overwrites_a_newer_one(db_settings, write_csv):
    first = write_csv([record(Clicks="1")], "a.csv")
    middle = write_csv([record(Clicks="2")], "b.csv")
    load(first, db_settings, created=T1)
    load(first, db_settings, created=T3)  # unchanged, but now confirmed by the T3 report
    assert load(middle, db_settings, created=T2).stale == 1
    assert query(db_settings, f"SELECT clicks FROM {warehouse.TABLE}")[0][0] == 1


def test_nulls_decimals_and_unicode(db_settings, write_csv):
    path = write_csv([record(**{"Target bid": "", "Search term": "für 🌞", "Advertised product ID": ""})])
    load(path, db_settings)
    row = query(db_settings, f"SELECT target_bid, search_term, spend, advertised_product_id FROM {warehouse.TABLE}")[0]
    assert row == (None, "für 🌞", Decimal("1.2345"), None)
    assert load(path, db_settings).unchanged == 1


def test_report_without_optional_column_keeps_stored_value(db_settings, write_csv):
    load(write_csv([record()]), db_settings)
    thin = write_csv([record(Clicks="8")], "thin.csv", [h for h in HEADERS if h != "Target bid"])
    load(thin, db_settings, created=T2)
    assert query(db_settings, f"SELECT target_bid, clicks FROM {warehouse.TABLE}")[0] == (Decimal("0.6000"), 8)


def test_dry_run_writes_nothing(db_settings, write_csv):
    path = write_csv(hours(3))
    assert load(path, db_settings, dry_run=True).inserted == 3
    assert not query(db_settings, f"SHOW TABLES LIKE '{warehouse.TABLE}'")
    load(path, db_settings)
    changed = write_csv([record(Hour="0", Clicks="50"), record(Hour="9")], "c.csv")
    preview = load(changed, db_settings, created=T2, dry_run=True)
    assert (preview.inserted, preview.updated, count(db_settings)) == (1, 1, 3)
    assert query(db_settings, f"SELECT clicks FROM {warehouse.TABLE} WHERE hour = 0")[0][0] == 3


def test_failed_batch_rolls_back_and_a_rerun_recovers(db_settings, write_csv, monkeypatch):
    path = write_csv(hours(6))  # three batches of two
    real = warehouse._write_batch
    calls = []

    def failing(conn, *args):
        calls.append(1)
        result = real(conn, *args)
        if len(calls) == 2:
            raise pymysql.err.DataError(1406, "boom")  # after the batch's statements ran
        return result

    monkeypatch.setattr(warehouse, "_write_batch", failing)
    with pytest.raises(pymysql.MySQLError):
        load(path, db_settings)
    assert count(db_settings) == 2  # first batch committed, second rolled back
    monkeypatch.setattr(warehouse, "_write_batch", real)
    result = load(path, db_settings)
    assert (result.inserted, result.unchanged, count(db_settings)) == (4, 2, 6)


def test_lost_connection_is_retried(db_settings, write_csv, monkeypatch):
    real = warehouse._write_batch
    calls = []

    def flaky(conn, *args):
        calls.append(1)
        if len(calls) == 1:
            conn.close()
            raise pymysql.err.OperationalError(2013, "lost")
        return real(conn, *args)

    monkeypatch.setattr(warehouse, "_write_batch", flaky)
    monkeypatch.setattr(warehouse.time, "sleep", lambda _: None)
    assert load(write_csv(hours(3)), db_settings).inserted == 3


def test_database_down_raises_after_retries(settings, monkeypatch):
    settings.db_host, settings.db_port, settings.db_user, settings.db_name = "127.0.0.1", 1, "x", "x"
    waits: list = []
    monkeypatch.setattr(warehouse.time, "sleep", waits.append)
    with pytest.raises(pymysql.OperationalError):
        warehouse.connect(settings)
    assert waits == [5]


def test_large_load(db_settings, write_csv):
    db_settings.batch_size = 1000
    rows = [record(Hour=str(i % 24), **{"Search term": f"term {i // 24}"}) for i in range(12_000)]
    path = write_csv(rows)
    assert load(path, db_settings).inserted == 12_000
    assert load(path, db_settings).unchanged == 12_000


def test_parallel_writers_stay_idempotent(db_settings, write_csv):
    db_settings.db_workers, db_settings.batch_size = 8, 100
    rows = [record(Hour=str(i % 24), **{"Search term": f"term {i // 24}"}) for i in range(6_000)]
    path = write_csv(rows)
    seen: list = []
    first = load(path, db_settings, advance=seen.append)
    assert (first.inserted, count(db_settings), sum(seen)) == (6_000, 6_000, 6_000)
    revised = [dict(r, Clicks="9") for r in rows[:500]] + rows[500:]
    again = load(write_csv(revised, "r.csv"), db_settings, created=T2)
    assert (again.inserted, again.updated, again.unchanged) == (0, 500, 5_500)
    assert warehouse.find_duplicates(db_settings, dt.date(2026, 11, 29), dt.date(2026, 11, 29)) == (6_000, [])


def test_parallel_failure_stops_and_recovers(db_settings, write_csv, monkeypatch):
    db_settings.db_workers = 4
    path = write_csv(hours(20))
    real = warehouse._write_batch

    def failing(conn, table, batch, *args):
        if any(row.values["hour"] == 7 for row in batch):
            raise pymysql.err.DataError(1406, "boom")
        return real(conn, table, batch, *args)

    monkeypatch.setattr(warehouse, "_write_batch", failing)
    with pytest.raises(pymysql.MySQLError):
        load(path, db_settings)
    monkeypatch.setattr(warehouse, "_write_batch", real)
    result = load(path, db_settings)
    assert (result.inserted + result.unchanged, count(db_settings)) == (20, 20)


def test_summary_and_duplicates_on_a_loaded_table(db_settings, write_csv):
    load(write_csv(hours(3)), db_settings)
    assert "dates 2026-11-29 .. 2026-11-29" in warehouse.summary(db_settings)
    day = dt.date(2026, 11, 29)
    assert warehouse.find_duplicates(db_settings, day, day) == (3, [])


def test_incompatible_table_is_refused_not_altered(db_settings, write_csv):
    conn = warehouse.connect(db_settings)
    with conn.cursor() as cur:
        cur.execute(f"CREATE TABLE {warehouse.TABLE} (id INT PRIMARY KEY, `date` DATE)")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaError, match="row_key"):
        load(write_csv([record()]), db_settings)
    assert len(query(db_settings, f"SHOW COLUMNS FROM {warehouse.TABLE}")) == 2


def test_schema_file_matches_code():
    from pathlib import Path

    assert (Path(__file__).parents[1] / "schema.sql").read_text(encoding="utf-8").strip() == warehouse.ddl() + ";"
