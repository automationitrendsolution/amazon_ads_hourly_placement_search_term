"""File reading, header mapping, hourly values and validation."""

from __future__ import annotations

import datetime as dt
import gzip
import zipfile
from decimal import Decimal

import openpyxl
import pytest
from conftest import HEADERS, record

from hpst.errors import ReportError
from hpst.report import Report, normalise, parse_datetime, parse_hour


def load(path, settings, **kwargs):
    report = Report(path, settings, **kwargs)
    return report.validate(), report


def test_hourly_mapping_and_values(write_csv, settings):
    parsed, report = load(write_csv([record(), record(Hour="14")]), settings)
    rows = list(report.rows())
    assert (parsed.valid, parsed.hours) == (2, {13, 14})
    first = rows[0].values
    assert first["date"] == dt.date(2026, 11, 29) and first["hour"] == 13
    assert first["spend"] == Decimal("1.2345") and first["impressions"] == 1200
    assert first["campaign_id"] == 562945034735248
    assert first["search_term"] == "outdoor lights für haus"
    assert rows[0].key != rows[1].key  # hours are never merged


def test_blank_values_become_null(write_csv, settings):
    _, report = load(write_csv([record(**{"Target bid": "", "Sales (USD)": "-", "Search term": ""})]), settings)
    values = next(report.rows()).values
    assert values["target_bid"] is None and values["sales"] is None and values["search_term"] is None


def test_daily_report_is_rejected(write_csv, settings):
    headers = [h for h in HEADERS if h != "Hour"]
    with pytest.raises(ReportError, match="no hour column"):
        load(write_csv([record()], headers=headers), settings)


def test_missing_required_column(write_csv, settings):
    headers = [h for h in HEADERS if h != "Search term"]
    with pytest.raises(ReportError, match="search_term"):
        load(write_csv([record()], headers=headers), settings)


def test_missing_optional_column_is_not_supplied(write_csv, settings):
    parsed, _ = load(write_csv([record()], headers=[h for h in HEADERS if h != "Target bid"]), settings)
    assert "target_bid" not in parsed.present


def test_unknown_column_is_reported_not_stored(write_csv, settings):
    parsed, report = load(write_csv([record(**{"New metric": "7"})], headers=HEADERS + ["New metric"]), settings)
    assert parsed.unmapped == ["New metric"] and "New metric" not in parsed.present
    assert "7" not in next(report.rows()).values.values()


def test_budget_delivery_target_type_and_portfolio_columns(write_csv, settings):
    extra = {"Campaign budget amount": "3", "Campaign delivery status": "ENABLED", "Target type": "",
             "Portfolio ID": "-1"}
    rows = [record(**extra), record(Hour="14", **{**extra, "Portfolio ID": "197057634333604", "Target type": "rsf"})]
    parsed, report = load(write_csv(rows, headers=HEADERS + list(extra)), settings)
    first, second = [r.values for r in report.rows()]
    assert not parsed.unmapped
    assert first["campaign_budget_amount"] == Decimal("3.0000") and first["campaign_delivery_status"] == "ENABLED"
    assert (first["target_type"], first["portfolio_id"]) == (None, -1)
    assert (second["target_type"], second["portfolio_id"]) == ("rsf", 197057634333604)


def test_column_override(write_csv, settings):
    headers = ["Shopper query" if h == "Search term" else h for h in HEADERS]
    settings.column_map = {"Shopper query": "search_term"}
    _, report = load(write_csv([record(**{"Shopper query": "abc"})], headers=headers), settings)
    assert next(report.rows()).values["search_term"] == "abc"


def test_duplicates_counted_once(write_csv, settings):
    parsed, report = load(write_csv([record(), record()]), settings)
    assert (parsed.valid, parsed.duplicates, len(list(report.rows()))) == (1, 1, 1)


def test_conflicting_key_rejects_the_file(write_csv, settings):
    with pytest.raises(ReportError, match="different"):
        load(write_csv([record(), record(Clicks="9")]), settings)


def test_a_few_bad_rows_are_skipped_and_listed(write_csv, settings):
    rows = [record(**{"Search term": f"t{i}"}) for i in range(40)] + [record(Hour="25")]
    parsed, report = load(write_csv(rows), settings)
    assert (parsed.valid, parsed.invalid) == (40, 1)
    assert "hour" in parsed.rejects[0] and len(list(report.rows())) == 40


def test_many_bad_rows_reject_the_file(write_csv, settings):
    with pytest.raises(ReportError, match="Nothing was written"):
        load(write_csv([record(), record(**{"Campaign ID": "5.6E+14", "Hour": "2"})]), settings)


def test_country_and_date_filters(write_csv, settings):
    settings.countries = ("US",)
    rows = [record(), record(**{"Campaign country": "GB"}), record(Date="2026-11-01")]
    parsed, report = load(write_csv(rows), settings, date_from=dt.date(2026, 11, 28))
    assert (parsed.valid, parsed.skipped, len(list(report.rows()))) == (1, 2, 1)


@pytest.mark.parametrize("value,hour", [("0", 0), (13, 13), ("13:00", 13), ("13:00 - 14:00", 13), ("1 PM", 13),
                                        ("12 AM", 0), ("12:00 PM", 12), (dt.time(7), 7)])
def test_hour_formats(value, hour):
    assert parse_hour(value) == hour


@pytest.mark.parametrize("value", ["", "24", "13:30", "noon", None, "13 PM"])
def test_bad_hours(value):
    with pytest.raises(ValueError):
        parse_hour(value)


def test_datetime_column(write_csv, settings):
    assert parse_datetime("2026-11-29T13:00:00Z") == (dt.date(2026, 11, 29), 13)
    assert parse_datetime("11/29/2026, 1:00 PM") == (dt.date(2026, 11, 29), 13)
    with pytest.raises(ValueError):
        parse_datetime("2026-11-29")
    headers = ["Start time"] + HEADERS[2:]
    _, report = load(write_csv([record(**{"Start time": "2026-11-29 05:00"})], headers=headers), settings)
    assert next(report.rows()).values["hour"] == 5


def test_api_style_headers():
    assert normalise("metric.totalCost") == "totalcost"
    assert normalise("hour.value") == "hour"
    assert normalise("Purchases (multi-touch)") == "purchasesmultitouch"
    assert normalise("Total cost (USD)") == "totalcost"


def test_gzip_zip_and_xlsx(write_csv, settings, tmp_path):
    source = write_csv([record()])
    packed = tmp_path / "report.csv.gz"
    packed.write_bytes(gzip.compress(source.read_bytes()))
    zipped = tmp_path / "report.zip"
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.write(source, "report.csv")
    book = openpyxl.Workbook()
    book.active.append(HEADERS)
    values = record(Date=dt.datetime(2026, 11, 29), Hour=13, **{"Campaign ID": 562945034735248})
    book.active.append([values[h] for h in HEADERS])
    excel = tmp_path / "report.xlsx"
    book.save(excel)
    keys = {next(load(path, settings)[1].rows()).key for path in (source, packed, zipped, excel)}
    assert len(keys) == 1


@pytest.mark.parametrize("content", [b"", b"<html>Sign in</html>", b"PK\x03\x04broken",
                                     gzip.compress(b"Date,Hour\n" * 500)[:60]])
def test_corrupt_downloads(content, settings, tmp_path):
    path = tmp_path / "bad.csv"
    path.write_bytes(content)
    with pytest.raises(ReportError):
        load(path, settings)


def test_truncated_row_is_invalid(write_csv, settings):
    path = write_csv([record()])
    with path.open("a", encoding="utf-8") as handle:
        handle.write("2026-11-29,13,562\n")
    with pytest.raises(ReportError, match="fields"):
        load(path, settings)
