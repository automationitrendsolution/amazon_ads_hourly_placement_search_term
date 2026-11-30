"""Writes to search_term_placement_data_hourly: an upsert on the row's natural key.

`row_key` is SHA-256 of date, hour and the nine report dimensions (report.KEY_COLUMNS; targeting
and search_term are too long for a composite unique index). Each batch is compared with what is
stored, so the run reports real inserted / updated / unchanged counts, and then written in one
transaction. Batches are written over several connections at once (AMAZON_ADS_DB_WORKERS): a file
never holds a key twice, so two batches never write the same row. A row already written by a NEWER report is left alone, so a backfill can never undo
Amazon's later revision. Nothing is ever deleted. The daily search_term_placement_data table is
never touched.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from decimal import Decimal
from itertools import islice
from typing import Any

import pymysql

from .config import Settings
from .errors import SchemaError
from .report import COLUMNS, KEY_COLUMNS, Row

TABLE = "search_term_placement_data_hourly"
# Lock wait, deadlock, and the "server unreachable / connection lost" family.
RETRY_ERRORS = (0, 1040, 1205, 1213, 2003, 2006, 2013)
LOCK_ERRORS = (1205, 1213)  # parallel batches can collide on index gaps: just try again
LOCK_ATTEMPTS = 12
_SQL_TYPES = {
    "account_id": "VARCHAR(64) NULL", "campaign_id": "BIGINT NOT NULL", "campaign_name": "VARCHAR(500) NULL",
    "campaign_budget_amount": "DECIMAL(18,4) NULL", "campaign_delivery_status": "VARCHAR(100) NULL",
    "target_type": "VARCHAR(100) NULL", "portfolio_id": "BIGINT NULL",
    "campaign_country": "VARCHAR(100) NULL", "advertised_product_id": "VARCHAR(100) NULL",
    "advertised_product_marketplace": "VARCHAR(100) NULL", "placement_classification": "VARCHAR(255) NULL",
    "target_id": "VARCHAR(64) NULL", "target_bid": "DECIMAL(18,4) NULL", "target_status": "VARCHAR(100) NULL",
    "targeting": "TEXT NULL", "keyword": "TEXT NULL", "budget_currency": "VARCHAR(20) NULL",
    "targeting_match_type": "VARCHAR(100) NULL", "ad_group_id": "BIGINT NOT NULL",
    "ad_group_name": "VARCHAR(500) NULL", "portfolio_name": "VARCHAR(500) NULL", "search_term": "TEXT NULL",
    "impressions": "BIGINT NULL", "clicks": "BIGINT NULL", "spend": "DECIMAL(18,4) NULL", "purchases": "BIGINT NULL",
    "purchases_multi_touch": "DECIMAL(18,4) NULL", "sales": "DECIMAL(18,4) NULL",
    "sales_multi_touch": "DECIMAL(18,4) NULL", "units_sold": "BIGINT NULL",
    "units_sold_multi_touch": "DECIMAL(18,4) NULL",
}
EXPECTED_COLUMNS = ("id", "date", "hour", *COLUMNS, "report_id", "report_created_at", "loaded_at", "row_key")


def ddl(table: str = TABLE) -> str:
    columns = "".join(f"  `{c}` {_SQL_TYPES[c]},\n" for c in COLUMNS)
    return f"""CREATE TABLE IF NOT EXISTS `{table}` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `date` DATE NOT NULL COMMENT 'report date, as Amazon writes it (marketplace time)',
  `hour` TINYINT UNSIGNED NOT NULL COMMENT '0-23, as Amazon writes it (marketplace time)',
{columns}  `report_id` VARCHAR(36) NULL COMMENT 'Amazon saved report the row came from',
  `report_created_at` DATETIME NULL COMMENT 'when Amazon created the report that last supplied the row',
  `loaded_at` DATETIME NOT NULL COMMENT 'UTC time the row was last inserted or changed',
  `row_key` CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT 'SHA-256 of date, hour and dimensions',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_row_key` (`row_key`),
  KEY `idx_stpdh_date_campaign` (`date`,`campaign_id`,`hour`),
  KEY `idx_stpdh_campaign` (`campaign_id`,`date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
  COMMENT='Amazon Ads hourly placement search term report (amazon_ads_hourly_placement cron job)'"""


@dataclass
class Counts:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    stale: int = 0

    def add(self, other: Counts) -> None:
        self.inserted += other.inserted
        self.updated += other.updated
        self.unchanged += other.unchanged
        self.stale += other.stale


def connect(s: Settings, *, attempts: int | None = None, log: Callable[[str], None] = lambda _: None) -> Any:
    attempts = attempts or s.max_retries
    for attempt in range(1, attempts + 1):
        try:
            return pymysql.connect(host=s.db_host, port=s.db_port, user=s.db_user, password=s.db_password,
                                   database=s.db_name, charset="utf8mb4", autocommit=False, connect_timeout=20,
                                   read_timeout=300, write_timeout=300)
        except pymysql.OperationalError as exc:
            code = exc.args[0] if exc.args else 0
            if code not in RETRY_ERRORS or attempt == attempts:
                raise
            log(f"database unreachable (error {code}), retrying in {5 * 2 ** (attempt - 1)}s")
            time.sleep(5 * 2 ** (attempt - 1))


def table_exists(conn: Any, table: str = TABLE) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() "
                    "AND table_name = %s", (table,))
        return cur.fetchone()[0] > 0


def schema_problems(conn: Any, table: str = TABLE) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = %s", (table,))
        have = {r[0].lower() for r in cur.fetchall()}
        cur.execute("SELECT index_name, GROUP_CONCAT(column_name ORDER BY seq_in_index), MAX(non_unique) "
                    "FROM information_schema.statistics WHERE table_schema = DATABASE() AND table_name = %s "
                    "GROUP BY index_name", (table,))
        unique = {r[1].lower() for r in cur.fetchall() if not int(r[2])}
    problems = [f"column `{c}` is missing" for c in EXPECTED_COLUMNS if c not in have]
    if "row_key" not in unique:
        problems.append("there is no unique index on `row_key`")
    return problems


def ensure_table(conn: Any, table: str = TABLE) -> bool:
    """Create the table when it is missing; an existing one is verified, never altered."""
    created = not table_exists(conn, table)
    if created:
        with conn.cursor() as cur:
            cur.execute(ddl(table))
        conn.commit()
    problems = schema_problems(conn, table)
    if problems:
        raise SchemaError(f"`{table}` does not match this job: " + "; ".join(problems))
    return created


def _same(stored: Any, new: Any, column: str) -> bool:
    if isinstance(new, Decimal) and stored is not None:
        return Decimal(stored) == new
    return stored == new


def classify(existing: dict[str, tuple], batch: Sequence[Row], compare: Sequence[str],
             report_created: dt.datetime | None) -> tuple[list[Row], list[str], Counts]:
    """Split a batch into rows to write and unchanged keys whose report date should advance.
    `existing` maps row_key -> (report_created_at, *compare columns)."""
    write: list[Row] = []
    touch: list[str] = []
    counts = Counts()
    for row in batch:
        stored = existing.get(row.key)
        if stored is None:
            counts.inserted += 1
            write.append(row)
            continue
        stored_created = stored[0]
        if report_created and stored_created and report_created < stored_created:
            counts.stale += 1
        elif all(_same(old, row.values.get(c), c) for c, old in zip(compare, stored[1:])):
            counts.unchanged += 1
            if report_created and (stored_created is None or report_created > stored_created):
                touch.append(row.key)
        else:
            counts.updated += 1
            write.append(row)
    return write, touch, counts


def _write_batch(conn: Any, table: str, batch: Sequence[Row], present: Sequence[str], report_id: str,
                 created: dt.datetime | None, loaded: dt.datetime, dry_run: bool) -> Counts:
    # Only columns the report supplies are compared and updated: a report without an optional
    # column leaves the stored value alone.
    compare = [c for c in present if c not in KEY_COLUMNS]
    marks = ", ".join(["%s"] * len(batch))
    names = "".join(f", `{c}`" for c in compare)
    with conn.cursor() as cur:
        cur.execute(f"SELECT `row_key`, `report_created_at`{names} FROM `{table}` WHERE `row_key` IN ({marks})",
                    [r.key for r in batch])
        existing = {r[0]: r[1:] for r in cur.fetchall()}
        write, touch, counts = classify(existing, batch, compare, created)
        if dry_run:
            return counts
        if write:
            columns = ["date", "hour", *present, "report_id", "report_created_at", "loaded_at", "row_key"]
            one = "(" + ", ".join(["%s"] * len(columns)) + ")"
            update = ", ".join(f"`{c}` = VALUES(`{c}`)"
                               for c in (*compare, "report_id", "report_created_at", "loaded_at"))
            meta = {"report_id": report_id or None, "report_created_at": created, "loaded_at": loaded}
            values = [meta[c] if c in meta else r.key if c == "row_key" else r.values.get(c)
                      for r in write for c in columns]
            cur.execute(f"INSERT INTO `{table}` ({', '.join(f'`{c}`' for c in columns)}) VALUES "
                        f"{', '.join([one] * len(write))} ON DUPLICATE KEY UPDATE {update}", values)
        if touch:
            cur.execute(f"UPDATE `{table}` SET `report_created_at` = %s WHERE `row_key` IN "
                        f"({', '.join(['%s'] * len(touch))})", [created, *touch])
    return counts


def _batches(rows: Iterable[Row], size: int) -> Iterator[list[Row]]:
    iterator = iter(rows)
    while batch := list(islice(iterator, size)):
        yield batch


class _Writer:
    """Writes batches; each thread that calls it keeps its own connection."""

    def __init__(self, s: Settings, args: tuple, dry_run: bool, log: Callable[[str], None]) -> None:
        self.s, self.args, self.dry_run, self.log = s, args, dry_run, log
        self._local = threading.local()
        self._opened: list[Any] = []
        self._lock = threading.Lock()
        self._failed = threading.Event()  # after one batch fails, queued batches are not started

    def _connection(self) -> Any:
        conn = getattr(self._local, "conn", None)
        if conn is None or not conn.open:
            conn = connect(self.s, log=self.log)
            with conn.cursor() as cur:  # fewer gap locks between parallel inserts
                cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
            self._local.conn = conn
            with self._lock:
                self._opened.append(conn)
        return conn

    def __call__(self, batch: list[Row]) -> tuple[Counts, int]:
        if self._failed.is_set():
            return Counts(), 0
        try:
            return self._write(batch)
        except BaseException:
            self._failed.set()
            raise

    def _write(self, batch: list[Row]) -> tuple[Counts, int]:
        table, present, report_id, created, loaded = self.args
        attempt = 0
        while True:
            attempt += 1
            conn = self._connection()
            try:
                counts = _write_batch(conn, table, batch, present, report_id, created, loaded, self.dry_run)
                if self.dry_run:
                    conn.rollback()
                else:
                    conn.commit()
                return counts, len(batch)
            except pymysql.MySQLError as exc:
                code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else -1
                try:
                    conn.rollback()
                except pymysql.MySQLError:
                    pass
                locked = code in LOCK_ERRORS
                if code not in RETRY_ERRORS or attempt >= (LOCK_ATTEMPTS if locked else self.s.max_retries):
                    raise
                if locked:
                    time.sleep(0.2 * attempt)
                    continue
                self.log(f"database error {code}, retrying batch in {5 * attempt}s")
                time.sleep(5 * attempt)
                if conn.open:
                    conn.close()

    def close(self) -> None:
        for conn in self._opened:
            if conn.open:
                conn.close()


def upsert(s: Settings, rows: Iterable[Row], present: Sequence[str], *, report_id: str = "",
           report_created: dt.datetime | None = None, dry_run: bool = False,
           log: Callable[[str], None] = lambda _: None, advance: Callable[[int], None] = lambda _: None,
           table: str = TABLE) -> Counts:
    """Store rows batch by batch. A failed batch is rolled back and retried; batches already
    committed stay, and re-running the report is safe because the write is idempotent. In a dry
    run nothing is written (not even the table)."""
    total = Counts()
    if report_created:
        report_created = report_created.replace(microsecond=0, tzinfo=None)
    loaded = dt.datetime.now(dt.timezone.utc).replace(microsecond=0, tzinfo=None)
    conn = connect(s, log=log)
    try:
        if dry_run:
            if not table_exists(conn, table):
                for batch in _batches(rows, s.batch_size):
                    total.inserted += len(batch)
                    advance(len(batch))
                return total
        elif ensure_table(conn, table):
            log(f"created table {table}")
    finally:
        if conn.open:
            conn.close()

    writer = _Writer(s, (table, present, report_id, report_created, loaded), dry_run, log)

    def collect(done: Iterable[Future]) -> None:
        for future in done:
            counts, size = future.result()  # re-raises a batch's failure here
            total.add(counts)
            advance(size)

    pool = ThreadPoolExecutor(max_workers=s.db_workers, thread_name_prefix="upsert")
    pending: set[Future] = set()
    try:
        for batch in _batches(rows, s.batch_size):
            pending.add(pool.submit(writer, batch))
            if len(pending) >= s.db_workers * 2:  # keep only a few batches in memory
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                collect(done)
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            collect(done)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        writer.close()
    return total


def summary(s: Settings, table: str = TABLE) -> str:
    """Connect and describe the table - reads only."""
    conn = connect(s, attempts=1)
    try:
        if not table_exists(conn, table):
            return f"connected; `{table}` does not exist yet (the first load creates it)"
        problems = schema_problems(conn, table)
        if problems:
            raise SchemaError(f"`{table}`: " + "; ".join(problems))
        with conn.cursor() as cur:
            cur.execute("SELECT table_rows FROM information_schema.tables WHERE table_schema = DATABASE() "
                        "AND table_name = %s", (table,))
            approx = cur.fetchone()[0] or 0
            cur.execute(f"SELECT MIN(`date`), MAX(`date`) FROM `{table}`")  # both ends of an index
            first, last = cur.fetchone()
            cur.execute(f"SELECT `loaded_at` FROM `{table}` ORDER BY `id` DESC LIMIT 1")
            newest = cur.fetchone()
        loaded = newest[0] if newest else None
        return f"connected; `{table}` ~{approx:,} rows, dates {first} .. {last}, last insert {loaded} UTC"
    finally:
        conn.close()


def find_duplicates(s: Settings, date_from: dt.date, date_to: dt.date, table: str = TABLE,
                    progress: Callable[[str], None] = lambda _: None) -> tuple[int, list[tuple]]:
    """(rows checked, natural keys stored more than once) - reads only. The unique key makes the
    list empty unless the same dimensions were hashed two different ways. Read one hour at a time,
    so a large table stays within the server's statement time limit."""
    parts = ", ".join(f"COALESCE(`{c}`, '')" for c in KEY_COLUMNS)
    group = f"SHA2(CONCAT_WS(CHAR(31), {parts}), 256)"
    checked = 0
    found: list[tuple] = []
    conn = connect(s, attempts=1)
    try:
        if not table_exists(conn, table):
            return 0, []
        with conn.cursor() as cur:
            cur.execute("SET SESSION max_execution_time = 0")
            day = date_from
            while day <= date_to:
                for hour in range(24):
                    progress(f"{day} hour {hour:02d}")
                    cur.execute(f"SELECT COUNT(*), MIN(`campaign_id`), MIN(`id`), MAX(`id`) FROM `{table}` "
                                f"WHERE `date` = %s AND `hour` = %s GROUP BY {group}", (day, hour))
                    for copies, campaign, first_id, last_id in cur.fetchall():
                        checked += copies
                        if copies > 1 and len(found) < 50:
                            found.append((day, hour, campaign, copies, first_id, last_id))
                    conn.commit()
                day += dt.timedelta(days=1)
        return checked, found
    finally:
        conn.close()
