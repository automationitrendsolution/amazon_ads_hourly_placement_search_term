"""The one-off extra_json change, against a table shaped as it was before."""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path

from hpst import warehouse

spec = importlib.util.spec_from_file_location(
    "migration", Path(__file__).parents[1] / "migrations" / "001_extra_json_to_columns.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def old_table(settings, extras):
    conn = warehouse.connect(settings)
    with conn.cursor() as cur:
        cur.execute(warehouse.ddl())
        cur.execute(f"ALTER TABLE {warehouse.TABLE} " + ", ".join(f"DROP COLUMN {c}" for c in migration.COLUMNS)
                    + ", ADD COLUMN extra_json JSON NULL AFTER units_sold_multi_touch")
        for i, extra in enumerate(extras):
            cur.execute(f"INSERT INTO {warehouse.TABLE} (`date`, `hour`, campaign_id, ad_group_id, extra_json, "
                        "loaded_at, row_key) VALUES ('2026-11-29', 1, 1, 1, %s, NOW(), %s)", (extra, f"{i:064d}"))
    conn.commit()
    return conn


def columns(conn):
    with conn.cursor() as cur:
        cur.execute(f"SHOW COLUMNS FROM {warehouse.TABLE}")
        return [r[0] for r in cur.fetchall()]


def test_values_move_into_columns_and_the_json_goes(db_settings, monkeypatch):
    monkeypatch.setattr(migration, "CHUNK", 2)
    full = ('{"Target type": "rsf", "Portfolio ID": "-1", "Campaign budget amount": "3.5", '
            '"Campaign delivery status": "ENABLED"}')
    empty = ('{"Target type": null, "Portfolio ID": "197057634333604", "Campaign budget amount": null, '
             '"Campaign delivery status": ""}')
    conn = old_table(db_settings, [full, empty, None, full, empty])
    assert migration.run(db_settings) == 0
    conn.commit()
    with conn.cursor() as cur:
        cur.execute(f"SELECT campaign_budget_amount, campaign_delivery_status, target_type, portfolio_id "
                    f"FROM {warehouse.TABLE} ORDER BY id")
        rows = cur.fetchall()
    assert rows[0] == (Decimal("3.5000"), "ENABLED", "rsf", -1)
    assert rows[1] == (None, None, None, 197057634333604)
    assert rows[2] == (None, None, None, None)
    now = columns(conn)
    assert "extra_json" not in now
    cur = conn.cursor()
    cur.execute(f"DROP TABLE {warehouse.TABLE}")
    cur.execute(warehouse.ddl())
    assert columns(conn) == now  # same shape and order as a new install
    conn.close()
    assert migration.run(db_settings) == 0  # running again does nothing


def test_unknown_field_keeps_the_json(db_settings):
    conn = old_table(db_settings, ['{"Something else": "1"}'])
    assert migration.run(db_settings) == 1
    assert "extra_json" in columns(conn)
    conn.close()
