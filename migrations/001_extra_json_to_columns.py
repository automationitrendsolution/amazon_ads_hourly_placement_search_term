"""One-off (30 Nov 2026): move the four fields in extra_json into their own columns, then drop it.

    uv run python migrations/001_extra_json_to_columns.py

Safe to re-run after an interruption. Values are copied in primary-key ranges, each its own
transaction, and extra_json is dropped only when every row's new columns match it.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import pymysql

from hpst import config, warehouse

CHUNK = 20_000
# column -> (definition, the column it follows, its key in extra_json)
COLUMNS = {
    "campaign_budget_amount": ("DECIMAL(18,4) NULL", "campaign_name", "Campaign budget amount"),
    "campaign_delivery_status": ("VARCHAR(100) NULL", "campaign_budget_amount", "Campaign delivery status"),
    "target_type": ("VARCHAR(100) NULL", "target_id", "Target type"),
    "portfolio_id": ("BIGINT NULL", "ad_group_name", "Portfolio ID"),
}


def source(column: str) -> str:
    """The value inside extra_json as this column's type; JSON null and "" become NULL."""
    path = f"""'$."{COLUMNS[column][2]}"'"""
    text = (f"NULLIF(IF(JSON_TYPE(JSON_EXTRACT(`extra_json`, {path})) = 'NULL', NULL, "
            f"JSON_UNQUOTE(JSON_EXTRACT(`extra_json`, {path}))), '')")
    kind = COLUMNS[column][0].split()[0]
    if kind.startswith("DECIMAL"):
        return f"CAST({text} AS {kind})"
    return f"CAST({text} AS SIGNED)" if kind == "BIGINT" else text


def say(message: str) -> None:
    print(f"{time.strftime('%F %T')}  {message}", flush=True)


def run(settings: config.Settings, table: str = warehouse.TABLE) -> int:
    conn = warehouse.connect(settings, log=say)

    def query(sql: str, args: tuple = ()) -> tuple:
        """One statement as one transaction, retried when the connection or a lock fails."""
        nonlocal conn
        for attempt in range(1, 9):
            try:
                if not conn.open:
                    conn = warehouse.connect(settings, log=say)
                with conn.cursor() as cur:
                    cur.execute("SET SESSION max_execution_time = 0")
                    cur.execute(sql, args or None)
                    rows = cur.fetchall()
                conn.commit()
                return rows
            except pymysql.OperationalError as exc:
                if exc.args[0] not in warehouse.RETRY_ERRORS or attempt == 8:
                    raise
                say(f"database error {exc.args[0]}, retrying in {5 * attempt}s")
                conn.close() if conn.open else None
                time.sleep(5 * attempt)
        raise AssertionError("unreachable")

    have = {r[0] for r in query("SELECT column_name FROM information_schema.columns "
                                "WHERE table_schema = DATABASE() AND table_name = %s", (table,))}
    if "extra_json" not in have:
        say("extra_json is already gone; nothing to do")
        return 0
    add = [f"ADD COLUMN `{c}` {spec} AFTER `{after}`" for c, (spec, after, _) in COLUMNS.items() if c not in have]
    if add:
        query(f"ALTER TABLE `{table}` {', '.join(add)}, ALGORITHM=INSTANT")
        say(f"added {len(add)} columns")

    low, high = query(f"SELECT MIN(id), MAX(id) FROM `{table}`")[0]
    if low is not None:
        keys = ", ".join(f"'{spec[2]}'" for spec in COLUMNS.values())
        assignments = ", ".join(f"`{c}` = {source(c)}" for c in COLUMNS)
        mismatch = " OR ".join(f"NOT (`{c}` <=> {source(c)})" for c in COLUMNS)
        started = time.monotonic()
        for start in range(low, high + 1, CHUNK):
            span = (start, start + CHUNK)
            # a field outside the four would be lost with the column: stop instead
            unknown = query(f"SELECT COUNT(*) FROM `{table}` WHERE id >= %s AND id < %s AND `extra_json` IS NOT NULL "
                            f"AND JSON_LENGTH(JSON_REMOVE(`extra_json`, "
                            + ", ".join(f"""'$."{spec[2]}"'""" for spec in COLUMNS.values()) + ")) > 0", span)[0][0]
            if unknown:
                say(f"STOPPED: {unknown} rows hold fields besides {keys}; extra_json is kept")
                return 1
            query(f"UPDATE `{table}` SET {assignments} WHERE id >= %s AND id < %s AND `extra_json` IS NOT NULL", span)
            done = min(start + CHUNK - low, high - low + 1)
            if (start - low) // CHUNK % 5 == 0 or done == high - low + 1:
                say(f"copied ids up to {low + done - 1:,} of {high:,} ({100 * done / (high - low + 1):.0f}%), "
                    f"{done / max(time.monotonic() - started, 1):.0f}/s")
        say("verifying every row")
        wrong = 0
        for start in range(low, high + 1, CHUNK):
            wrong += query(f"SELECT COUNT(*) FROM `{table}` WHERE id >= %s AND id < %s AND `extra_json` IS NOT NULL "
                           f"AND ({mismatch})", (start, start + CHUNK))[0][0]
        if wrong:
            say(f"STOPPED: {wrong:,} rows do not match; extra_json is kept")
            return 1
        if query(f"SELECT MAX(id) FROM `{table}`")[0][0] != high:
            say("STOPPED: rows were added while copying (is a job running?). Run this again.")
            return 1
        say("all rows match")
    query(f"ALTER TABLE `{table}` DROP COLUMN `extra_json`, ALGORITHM=INSTANT")
    problems = warehouse.schema_problems(conn, table)
    conn.close()
    say("dropped extra_json" + (f"; PROBLEMS: {problems}" if problems else "; table matches schema.sql"))
    return 1 if problems else 0


if __name__ == "__main__":
    config.load_env(HERE / ".env")
    sys.exit(run(config.from_env(need_db=True)))
