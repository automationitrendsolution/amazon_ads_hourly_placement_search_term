# amazon_ads_hourly_placement

The Amazon Ads report **`hourly_placment_search_term_Automation`** (spelled that way in Amazon), downloaded from Report history
and upserted into **`search_term_placement_data_hourly`** (database `itrend`).

| | |
| --- | --- |
| Source | Amazon Ads console, Reporting → Report history (Playwright, saved browser session) |
| Writes | `search_term_placement_data_hourly`: one row per date, hour and report dimensions |
| Schedule | every 20 minutes; it loads only when a new completed report is there |
| Write model | upsert on the natural key; unchanged rows are left alone; nothing is deleted |
| Log | `logs/cron.log` only (scheduled and manual runs) |
| Does not touch | the daily `search_term_placement_data` table |

> **Live status (30 Nov 2026).** Sign-in with OTP, finding the report, both downloads and validation
> of the real files worked from a Windows PC. A real database load, an unattended run with the saved
> session, and the cron server have **not** been verified yet.

**Real file sizes.** *Today*: 0.4 MB, 1,182 rows. *Last seven days*: 755 MB, 2,192,851 rows (no
invalid rows, no repeated keys; about 4 minutes and 435 MB of memory to validate). Allow disk for
the downloads (`AMAZON_ADS_KEEP_DOWNLOAD_DAYS`, 14 days of that size is about 11 GB) and for a table
that grows by millions of rows a week.

## Setup

```bash
uv sync                                              # builds .venv/ from uv.lock
.venv/bin/python -m playwright install --with-deps chromium
cp .env.example .env && chmod 600 .env               # then fill it in
chmod +x run_amazon_ads_hourly_placement.sh
./run_amazon_ads_hourly_placement.sh --check         # settings, Chromium, database; writes nothing
```

On Windows use `uv run python update_hourly_placement.py <options>`.

A minimal Linux image can also need `sudo apt-get install libatomic1` (Playwright's bundled Node
fails to start without it).

`AMAZON_ADS_REPORT_URL` is the report-history page, copied from the browser while the right
advertising account is selected. Its `entityId` pins the account: a run that lands on another one
stops.

## First live run

```bash
./run_amazon_ads_hourly_placement.sh --login                  # type the OTP here (typing is hidden)
./run_amazon_ads_hourly_placement.sh --check-report           # the history table should be listed
./run_amazon_ads_hourly_placement.sh --download               # saves the file under data/downloads/
./run_amazon_ads_hourly_placement.sh --ingest-file data/downloads/<file> --dry-run
```

The dry run prints the column mapping and the row counts and writes nothing. When they look right:

```bash
./run_amazon_ads_hourly_placement.sh --init-db                # creates the table
./run_amazon_ads_hourly_placement.sh                          # first real load
./run_amazon_ads_hourly_placement.sh --reprocess              # again: 0 inserted is expected
./run_amazon_ads_hourly_placement.sh --duplicates
```

- If `--check-report` cannot find the report or its rows, run `--probe`: it prints what the job
  sees and saves a screenshot. Page selectors are in `hpst/auth.py` and `hpst/history.py`.
- If the file is rejected for a missing column, the message lists the file's headers. Add them with
  `AMAZON_ADS_COLUMN_MAP="Header in file=table_column; ..."` or to `COLUMNS` in `hpst/report.py`.

## Commands

| Option | What it does | Writes |
| --- | --- | --- |
| (none) | the cron run | table |
| `--login` / `--check-session` | sign in with OTP / is the session still valid | session |
| `--check-report` | list the report's runs | no |
| `--download` | save the newest completed report | file |
| `--ingest-file PATH` | load a file already on disk (`--as-of` sets its creation time) | table |
| `--from D [--to D]` | backfill: every completed run covering the dates, oldest first | table |
| `--reprocess` | load again even if already loaded | table |
| `--mark-loaded` | remember the listed completed reports as loaded, without downloading | state |
| `--dry-run` | preview a run, backfill, `--ingest-file`, `--download` or `--init-db` | no |
| `--check`, `--check-schema`, `--status`, `--duplicates`, `--probe` | diagnostics | no |
| `--init-db`, `--print-sql`, `--print-cron` | table and schedule | table |

```bash
./run_amazon_ads_hourly_placement.sh --dry-run                   # download, validate, show changes
./run_amazon_ads_hourly_placement.sh --download --dry-run        # which report would be downloaded
./run_amazon_ads_hourly_placement.sh --ingest-file FILE --dry-run
./run_amazon_ads_hourly_placement.sh --init-db --dry-run         # would the table be created
```

A dry run writes nothing to the database and does not mark a report as loaded. Like a real run, it
skips reports already loaded (add `--reprocess` to preview them anyway). A full dry run still
saves the downloaded file under `data/downloads/`.

A backfill can only load runs that are still listed in Amazon's report history.

Exit status: 0 ok, 1 failed, 2 configuration error, 3 manual sign-in needed, 130 interrupted.

## How a run behaves

1. **Lock.** If a run is already in progress, the new one logs that and exits 0.
2. **Session.** Any command run in a terminal asks for the OTP there; cron never prompts.
   The browser profile in `data/browser-profile/` is reused. If Amazon asks for an
   OTP, approval or CAPTCHA, the run stops with status 3. Later scheduled runs only look at the
   saved session and do **not** resubmit the password until `--login` succeeds. How long a session
   lasts is Amazon's decision; plan to sign in again from time to time.
3. **Report.** The newest run of the exact report name. *Processing*: polled for up to 10 minutes,
   otherwise left to the next run. *Failed* / *Cancelled*: logged and alerted; an earlier completed
   run that was never loaded is still loaded. The job never creates or schedules reports in Amazon.
4. **Once only.** A history entry or an identical file that was already loaded is skipped
   (`data/state.json`). That memory belongs to one machine: after moving to a new one whose
   database rows are already there, run `--mark-loaded` once.
5. **Validation.** Nothing is written if the file is corrupt, has no hour column, lacks a key
   column, holds two different figures for one key, or has more than 5% invalid rows. Fewer invalid
   rows are skipped and listed in the log with their line numbers (up to 200).
6. **Load.** Batches of 2,000, one transaction each, over 6 database connections at once
   (`AMAZON_ADS_BATCH_SIZE`, `AMAZON_ADS_DB_WORKERS`). A failed batch rolls back and no further batch
   starts; committed batches stay, and the next run completes the load without duplicating them.
7. **Clean up.** A downloaded file is deleted as soon as it is loaded (or found already loaded).
   It is kept when the load fails, when rows were rejected, after `--download` and after a dry run;
   those are removed after `AMAZON_ADS_KEEP_DOWNLOAD_DAYS`. Screenshots and saved pages in
   `data/screenshots/` are removed every Sunday (by the first run on or after it). `AMAZON_ADS_DELETE_LOADED_FILES=false`
   keeps loaded files. A file given from outside the download folder is never removed.

## Errors

| Fixed automatically | How |
| --- | --- |
| Network or page timeout | retried with a longer wait each time |
| Database busy or connection lost | batch rolled back, reconnected, retried |
| Session ends during a run | signed in again once, if no person is needed |
| One report fails | the others still load; the failed one is retried next run |
| Browser lock left by a killed run | removed |
| Chromium missing after an upgrade | installed |
| Run hangs | stopped after 180 minutes; the next run starts normally |

**Needs a person** (logged, and alerted when `CRON_ALERT_WEBHOOK` is set): OTP, approval or CAPTCHA;
a wrong password; Amazon changing its page or report columns; a table that no longer matches; wrong
`.env` values; a full disk. The job does not rewrite its own code.

## Hourly data

Hours are read from the file and never derived. A report with only dates is rejected. In the
Amazon report, the time unit must include **Hour** (or a date-and-time column). Whether Amazon
offers Hour together with Search term and Placement for your account is shown by the report itself;
if it does not, this table cannot be filled from that report.

Why a browser and not the API: to our knowledge the Sponsored Products v3 reporting API offers only
daily or summary time units, and Amazon Marketing Stream is hourly but carries no search term.
Re-check Amazon's current API documentation before relying on either point.

`date` and `hour` are stored as the report writes them (marketplace time); no zone conversion.
`report_created_at` is UTC. Rows loaded on 30 Nov 2026 before this was introduced hold India time.

## Reading the table

The upsert never deletes. If Amazon revises a day and a row **disappears** (for example its traffic
moves into `(Other)`), the old row remains. Rows confirmed by the latest report have the newest
`report_created_at` for their country and date, so reports that must match Amazon exactly should
filter on it:

```sql
SELECT t.*
FROM search_term_placement_data_hourly t
JOIN (SELECT campaign_country, `date`, MAX(report_created_at) AS latest
      FROM search_term_placement_data_hourly
      WHERE `date` BETWEEN '2026-11-23' AND '2026-11-29'
      GROUP BY campaign_country, `date`) l
  ON l.campaign_country <=> t.campaign_country AND l.`date` = t.`date` AND l.latest = t.report_created_at;
```

**Size.** The daily table had about 100,000 rows for one day. An hourly table will grow faster;
watch disk space and decide on a retention period.

## Production (cron server)

Run as the cron user. The path below follows the other cron jobs and is an assumption; use your
checkout's real path.

```bash
cd /home/cronhander/workspace/amazon_ads_hourly_placement_search_term
# Setup and First live run, as above. Sign in ON the server: a browser profile copied from
# another machine or operating system does not stay signed in.
./run_amazon_ads_hourly_placement.sh --print-cron       # prints the line with the real path
crontab -e
```

```cron
*/20 * * * * /home/cronhander/workspace/amazon_ads_hourly_placement_search_term/run_amazon_ads_hourly_placement.sh
```

- Do not add `>> cron.log`: the job writes the log itself.
- The log stays one file; past 20 MB it keeps its newest half. No logrotate rule is needed.
- Set `CRON_ALERT_WEBHOOK` for Teams alerts: one on first failure, a reminder every 12 hours, one
  on recovery. A configuration error (status 2) is only logged.
- If a CAPTCHA appears, `--login --headed` needs a display (X forwarding, VNC or `xvfb-run`).
- Run it on one host only.
- **Database user.** Prefer one limited to this table:
  `GRANT SELECT, INSERT, UPDATE, CREATE, INDEX ON itrend.search_term_placement_data_hourly TO ...`

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| Status 3, "needs a person" | `--login` in a terminal |
| "Report ... was not found" | check the name and URL; `--probe` |
| "no hour column" | add Hour to the Amazon report |
| "Required columns are missing" | add them in Amazon, or `AMAZON_ADS_COLUMN_MAP` |
| "same date, hour and dimensions ... different figures" | the report has an extra breakdown column; remove it, or extend the key in `hpst/report.py` before loading anything |
| "does not match this job" | the existing table differs from `schema.sql`; it is never altered automatically |
| Download did not start | see the screenshot in `data/screenshots/` |
| Nothing in the log from cron | check the wrapper is executable and `uv sync` was run |

## Tests

```bash
docker run -d --name hpst-test-mysql -e MYSQL_ROOT_PASSWORD=hpst-test -e MYSQL_DATABASE=hpst_test \
  -p 127.0.0.1:33316:3306 mysql:8.0
HPST_TEST_DB=127.0.0.1:33316:root:hpst-test:hpst_test uv run pytest
uv run ruff check . && uv run mypy
```

Use a throwaway database only: the tests drop the table. Without `HPST_TEST_DB` the database tests
are skipped.

## Files

| Path | Contents |
| --- | --- |
| `update_hourly_placement.py` | command line |
| `run_amazon_ads_hourly_placement.sh` | cron wrapper |
| `schema.sql` | table DDL (`--print-sql`) |
| `hpst/auth.py`, `browser.py` | sign-in, saved session |
| `hpst/history.py` | report history, status, download |
| `hpst/report.py` | file reading, column mapping, validation |
| `hpst/warehouse.py` | upsert |
| `hpst/pipeline.py` | the run, in order |
| `hpst/console.py`, `runtime.py`, `config.py` | terminal UI and log, lock and alerts, settings |
| `migrations/001_extra_json_to_columns.py` | one-off table change of 30 Nov 2026 (new installs do not need it) |
| [`docs/schema_and_mapping.md`](docs/schema_and_mapping.md) | existing-table inspection and column mapping |
