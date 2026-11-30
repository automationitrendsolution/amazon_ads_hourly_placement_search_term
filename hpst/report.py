"""Downloaded file -> validated hourly rows.

Hourly figures are only ever read from the file: a report without an hour column (or a
date-with-time column) is rejected, never spread over hours. A key conflict inside one file
(same dimensions, different figures) rejects the whole file, so nothing is silently merged.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import ReportError

# table column -> (kind, size, header spellings once normalised)
COLUMNS: dict[str, tuple[str, int, tuple[str, ...]]] = {
    "account_id": ("str", 64, ("accountid", "advertiseraccountid", "entityid", "advertiserid")),
    "campaign_id": ("id", 0, ("campaignid",)),
    "campaign_name": ("str", 500, ("campaignname", "campaign")),
    "campaign_budget_amount": ("dec", 0, ("campaignbudgetamount",)),
    "campaign_delivery_status": ("str", 100, ("campaigndeliverystatus",)),
    "campaign_country": ("str", 100, ("campaigncountry", "country", "countrycode")),
    "advertised_product_id": ("str", 100, ("advertisedproductid", "advertisedasin")),
    "advertised_product_marketplace": ("str", 100, ("advertisedproductmarketplace",)),
    "placement_classification": ("str", 255, ("placementclassification", "placement", "placementtype")),
    "target_id": ("str", 64, ("targetid", "targetingid", "keywordid")),
    "target_type": ("str", 100, ("targettype",)),
    "target_bid": ("dec", 0, ("targetbid",)),
    "target_status": ("str", 100, ("targetstatus",)),
    "targeting": ("text", 65535, ("targeting", "targetingexpression", "targetvalue", "target")),
    "keyword": ("text", 65535, ("keyword", "keywordtext")),
    "budget_currency": ("str", 20, ("budgetcurrency", "currency", "budgetcurrencycode", "campaignbudgetcurrencycode")),
    "targeting_match_type": ("str", 100, ("targetingmatchtype", "targetmatchtype", "matchtype")),
    "ad_group_id": ("id", 0, ("adgroupid",)),
    "ad_group_name": ("str", 500, ("adgroupname", "adgroup")),
    "portfolio_id": ("signed", 0, ("portfolioid",)),  # -1 as Amazon writes it for some campaigns
    "portfolio_name": ("str", 500, ("portfolioname", "portfolio")),
    "search_term": ("text", 65535, ("searchterm", "customersearchterm", "matchedsearchterm")),
    "impressions": ("int", 0, ("impressions",)),
    "clicks": ("int", 0, ("clicks",)),
    "spend": ("dec", 0, ("spend", "totalcost", "cost")),
    "purchases": ("int", 0, ("purchases", "orders", "7daytotalorders")),
    "purchases_multi_touch": ("dec", 0, ("purchasesmultitouch",)),
    "sales": ("dec", 0, ("sales", "7daytotalsales")),
    "sales_multi_touch": ("dec", 0, ("salesmultitouch",)),
    "units_sold": ("int", 0, ("unitssold", "units", "7daytotalunits")),
    "units_sold_multi_touch": ("dec", 0, ("unitssoldmultitouch",)),
}
TIME_HEADERS: dict[str, tuple[str, ...]] = {
    "date": ("date", "reportdate", "day"),
    "hour": ("hour", "hourofday", "starthour"),
    "datetime": ("datetime", "datehour", "starttime", "startdatetime", "hourstart", "timestamp", "dateandhour"),
}
# The row's identity: date + hour + these. Verified unique on a full day of the daily table.
KEY_COLUMNS = ("campaign_country", "campaign_id", "ad_group_id", "advertised_product_id",
               "advertised_product_marketplace", "placement_classification", "targeting",
               "targeting_match_type", "search_term")
REQUIRED = KEY_COLUMNS + ("impressions", "clicks", "spend")
_BLANK = {"", "-", "--", "—", "–", "n/a", "null", "none"}
_MAX_DECIMAL = Decimal("99999999999999.9999")
_MAX_INT = 2**63 - 1


class RowError(ValueError):
    pass


@dataclass
class Row:
    values: dict[str, Any]
    key: str
    line: int


@dataclass
class Parsed:
    path: Path
    sha256: str
    headers: list[str]
    mapping: dict[str, str]  # file header -> column
    unmapped: list[str]
    present: list[str]  # table columns this file supplies, besides date / hour
    source_records: int = 0
    valid: int = 0
    duplicates: int = 0
    skipped: int = 0  # outside the wanted countries or dates
    invalid: int = 0
    rejects: list[str] = field(default_factory=list)
    first_date: dt.date | None = None
    last_date: dt.date | None = None
    hours: set[int] = field(default_factory=set)


def normalise(header: str) -> str:
    text = str(header or "").replace("﻿", "").strip().lower()
    text = re.sub(r"\((usd|cad|gbp|eur|mxn|inr|jpy|aud|\$|£|€|converted)\)", "", text)
    text = re.sub(r"^metric[._]", "", text)
    text = re.sub(r"[._]value$", "", text)
    return re.sub(r"[^a-z0-9]", "", text)


def map_headers(headers: list[str], overrides: dict[str, str]) -> tuple[dict[int, str], list[int]]:
    """{column position: table column or date/hour/datetime}, plus the positions not mapped."""
    names = set(COLUMNS) | set(TIME_HEADERS)
    chosen: dict[str, int] = {}
    wanted = {normalise(h): c for h, c in overrides.items()}
    unknown = sorted(set(wanted.values()) - names)
    if unknown:
        raise ReportError(f"AMAZON_ADS_COLUMN_MAP names unknown columns: {', '.join(unknown)}")
    flat = [normalise(h) for h in headers]
    for position, header in enumerate(flat):
        if header in wanted:
            chosen[wanted[header]] = position
    spellings = {**{c: spec[2] for c, spec in COLUMNS.items()}, **TIME_HEADERS}
    for column, options in spellings.items():  # the earlier spelling wins when a file has both
        if column in chosen:
            continue
        for option in options:
            if option in flat and flat.index(option) not in chosen.values():
                chosen[column] = flat.index(option)
                break
    mapped = {position: column for column, position in chosen.items()}
    return mapped, [i for i, h in enumerate(headers) if i not in mapped and str(h).strip()]


def check_headers(headers: list[str], mapped: dict[int, str]) -> None:
    have = set(mapped.values())
    listing = "File headers: " + ", ".join(repr(str(h)) for h in headers)
    if "datetime" not in have and "hour" not in have:
        raise ReportError("The report has no hour column, so it holds no hourly data; hours are never invented. "
                          "Add the Hour time dimension to the Amazon report (see README, 'Hourly data'). " + listing)
    if "datetime" not in have and "date" not in have:
        raise ReportError("The report has no date column. " + listing)
    missing = [c for c in REQUIRED if c not in have]
    if missing:
        raise ReportError(f"Required columns are missing: {', '.join(missing)}. Add them to the Amazon report, or "
                          "map their headers with AMAZON_ADS_COLUMN_MAP. " + listing)


# -- file formats -------------------------------------------------------------
def _csv_rows(stream: io.TextIOBase) -> Iterator[list[Any]]:
    first = stream.readline()
    delimiter = max(",\t;", key=first.count)
    stream.seek(0)
    csv.field_size_limit(10_000_000)
    yield from csv.reader(stream, delimiter=delimiter, strict=True)


def _xlsx_rows(source: Any) -> Iterator[list[Any]]:
    import openpyxl

    book = openpyxl.load_workbook(source, read_only=True, data_only=True)
    try:
        for row in book.worksheets[0].iter_rows(values_only=True):
            yield list(row)
    finally:
        book.close()


def read_rows(path: Path) -> Iterator[list[Any]]:
    """Header row, then data rows, from CSV / TSV / gzip / zip / xlsx. The format is told by
    the file's bytes, not its name."""
    with path.open("rb") as handle:
        head = handle.read(512)
    if not head:
        raise ReportError(f"{path.name} is empty.")
    if head.lstrip(b"\xef\xbb\xbf \r\n\t").startswith((b"<", b"{")):
        raise ReportError(f"{path.name} is not a report (it looks like a web page or an error message).")
    try:
        if head.startswith(b"\x1f\x8b"):
            with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as text:
                yield from _csv_rows(text)
        elif head.startswith(b"PK"):
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                if "[Content_Types].xml" in names:
                    yield from _xlsx_rows(path)
                    return
                members = [n for n in names if n.lower().endswith((".csv", ".tsv", ".txt", ".xlsx"))]
                if len(members) != 1:
                    raise ReportError(f"{path.name} must hold exactly one report file, found {len(members)}.")
                with archive.open(members[0]) as inner:
                    if members[0].lower().endswith(".xlsx"):
                        yield from _xlsx_rows(io.BytesIO(inner.read()))
                    else:
                        yield from _csv_rows(io.TextIOWrapper(inner, encoding="utf-8-sig", newline=""))
        else:
            encoding = "utf-16" if head.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            with path.open("r", encoding=encoding, newline="") as text:
                yield from _csv_rows(text)
    except (csv.Error, UnicodeError, EOFError, gzip.BadGzipFile, zipfile.BadZipFile, OSError) as exc:
        raise ReportError(f"{path.name} is corrupt or truncated: {exc}") from exc


# -- values -------------------------------------------------------------------
def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    if text.startswith('="') and text.endswith('"'):
        text = text[2:-1]
    return text or None


def _decimal(value: Any, column: str) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _BLANK:
        return None
    text = re.sub(r"^(?:[A-Z]{1,3})?[$£€₹¥]\s*|\s*[$£€₹¥]$", "", text)
    if "," in text:
        if not re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", text):
            raise RowError(f"{column}: ambiguous number {str(value)!r}")
        text = text.replace(",", "")
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise RowError(f"{column}: not a number: {str(value)!r}") from None
    if not number.is_finite() or number < 0 or number > _MAX_DECIMAL:
        raise RowError(f"{column}: out of range: {str(value)!r}")
    return number


def convert(value: Any, column: str) -> Any:
    kind, size, _ = COLUMNS[column]
    if kind in ("str", "text"):
        text = _text(value)
        if text is not None and (len(text) > size or kind == "text" and len(text.encode()) > size):
            raise RowError(f"{column}: longer than the column allows")
        return text
    if kind in ("id", "signed"):
        if kind == "signed" and (value is None or str(value).strip().lower() in _BLANK):
            return None
        if isinstance(value, float):
            if not value.is_integer() or abs(value) >= 2**53:
                raise RowError(f"{column}: the spreadsheet rounded this ID; export CSV instead")
            value = int(value)
        text = _text(value)
        pattern = r"-?\d+" if kind == "signed" else r"0*[1-9]\d*"
        if text is None or not re.fullmatch(pattern, text) or abs(int(text)) > _MAX_INT:
            raise RowError(f"{column}: not an ID: {text!r}")
        return int(text)
    number = _decimal(value, column)
    if number is None:
        return None
    if kind == "int":
        if number != number.to_integral_value() or number > _MAX_INT:
            raise RowError(f"{column}: not a whole number: {str(value)!r}")
        return int(number)
    return number.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def parse_date(value: Any, order: str = "MDY") -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value or "").strip()
    slash = "%m/%d/%Y" if order == "MDY" else "%d/%m/%Y"
    for fmt in ("%Y-%m-%d", "%Y%m%d", slash, "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d-%b-%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise RowError(f"date: not a date: {text!r}")


def parse_hour(value: Any) -> int:
    """0-23 from 13, "13:00", "13:00 - 14:00", "1 PM", or a time cell."""
    if isinstance(value, (dt.time, dt.datetime)):
        return value.hour
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value if value is not None else "").strip().upper().replace(".", "")
    match = re.fullmatch(r"(\d{1,2})(?::00(?::00)?)?\s*(AM|PM)?(?:\s*[-–]\s*[\d: APM]+)?", text)
    if not match:
        raise RowError(f"hour: not an hour: {str(value)!r}")
    hour, half = int(match[1]), match[2]
    if half:
        if not 1 <= hour <= 12:
            raise RowError(f"hour: not an hour: {str(value)!r}")
        hour = hour % 12 + (12 if half == "PM" else 0)
    if hour > 23:
        raise RowError(f"hour: out of range: {str(value)!r}")
    return hour


def parse_datetime(value: Any, order: str = "MDY") -> tuple[dt.date, int]:
    """The wall-clock date and hour as the report writes them (no zone conversion)."""
    if isinstance(value, dt.datetime):
        return value.date(), value.hour
    text = str(value or "").strip()
    match = re.fullmatch(r"(.+?)(?:T|,?\s+)(\d{1,2}(?::\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:\s*[APap][Mm])?)"
                         r"(?:\s*(?:Z|[+-]\d{2}:?\d{2}))?", text)
    if not match:
        raise RowError(f"datetime: no date and hour in {text!r}")
    clock = re.sub(r"^(\d{1,2}):\d{2}(:\d{2}(\.\d+)?)?", r"\1", match[2])
    return parse_date(match[1], order), parse_hour(clock)


def row_key(values: dict[str, Any]) -> str:
    parts = [values["date"].isoformat(), str(values["hour"])]
    parts += ["" if values.get(c) is None else str(values[c]) for c in KEY_COLUMNS]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# -- the file -----------------------------------------------------------------
class Report:
    """One downloaded file. `validate()` reads it once and decides whether it may be loaded;
    `rows()` then streams the accepted rows."""

    def __init__(self, path: Path, settings: Settings, date_from: dt.date | None = None,
                 date_to: dt.date | None = None) -> None:
        self.path, self.settings = path, settings
        self.date_from, self.date_to = date_from, date_to
        self.parsed: Parsed | None = None

    def validate(self) -> Parsed:
        raw = read_rows(self.path)
        headers = [str(h if h is not None else "") for h in next(raw, [])]
        raw.close()  # type: ignore[attr-defined]
        if not headers:
            raise ReportError(f"{self.path.name} has no header row.")
        mapped, unmapped = map_headers(headers, self.settings.column_map)
        check_headers(headers, mapped)
        self._headers, self._mapped = headers, mapped
        present = [c for c in COLUMNS if c in mapped.values()]
        parsed = Parsed(path=self.path, sha256=sha256_of(self.path), headers=headers,
                        mapping={headers[i]: c for i, c in sorted(mapped.items())},
                        unmapped=[headers[i] for i in unmapped], present=present)
        seen: dict[str, bytes] = {}
        for row, problem in self._scan(parsed):
            if row is None:
                parsed.invalid += 1
                if len(parsed.rejects) < 200:
                    parsed.rejects.append(problem)
                continue
            fingerprint = hashlib.sha1(repr([row.values.get(c) for c in parsed.present]).encode()).digest()
            if row.key in seen:
                if seen[row.key] != fingerprint:
                    raise ReportError(
                        f"Line {row.line} has the same date, hour and dimensions as an earlier line but different "
                        "figures: the report holds a dimension this job does not key on. Nothing was written.")
                parsed.duplicates += 1
                continue
            seen[row.key] = fingerprint
            parsed.valid += 1
            day, hour = row.values["date"], row.values["hour"]
            parsed.first_date = min(parsed.first_date or day, day)
            parsed.last_date = max(parsed.last_date or day, day)
            parsed.hours.add(hour)
        checked = parsed.source_records - parsed.skipped
        if parsed.invalid and parsed.invalid * 100 > checked * self.settings.max_invalid_pct:
            raise ReportError(f"{parsed.invalid:,} of {checked:,} rows are invalid (limit "
                              f"{self.settings.max_invalid_pct:g}%). Nothing was written. First: {parsed.rejects[0]}")
        self.parsed = parsed
        return parsed

    def _scan(self, parsed: Parsed) -> Iterator[tuple[Row | None, str]]:
        raw = read_rows(self.path)
        next(raw, None)
        parsed.source_records = parsed.skipped = 0
        order = self.settings.date_order
        for line, cells in enumerate(raw, start=2):
            if not any(str(c).strip() for c in cells if c is not None):
                continue
            parsed.source_records += 1
            try:
                if len(cells) != len(self._headers):
                    raise RowError(f"has {len(cells)} fields, the header has {len(self._headers)}")
                values: dict[str, Any] = {}
                source = {column: cells[i] for i, column in self._mapped.items()}
                if "datetime" in source:
                    values["date"], values["hour"] = parse_datetime(source["datetime"], order)
                else:
                    values["date"] = parse_date(source["date"], order)
                    values["hour"] = parse_hour(source["hour"])
                for column in COLUMNS:
                    if column in source:
                        values[column] = convert(source[column], column)
            except RowError as exc:
                yield None, f"line {line}: {exc}"
                continue
            if self._unwanted(values):
                parsed.skipped += 1
                continue
            yield Row(values, row_key(values), line), ""

    def _unwanted(self, values: dict[str, Any]) -> bool:
        countries = self.settings.countries
        if countries and str(values.get("campaign_country") or "").upper() not in countries:
            return True
        return bool(self.date_from and values["date"] < self.date_from
                    or self.date_to and values["date"] > self.date_to)

    def rows(self) -> Iterator[Row]:
        assert self.parsed is not None, "validate() first"
        if sha256_of(self.path) != self.parsed.sha256:
            raise ReportError(f"{self.path.name} changed while it was being processed.")
        counts = Parsed(self.path, "", [], {}, [], [])
        seen: set[str] = set()
        for row, _ in self._scan(counts):
            if row is not None and row.key not in seen:
                seen.add(row.key)
                yield row
