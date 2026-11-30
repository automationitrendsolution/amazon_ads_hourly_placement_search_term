# Existing schema validation and column mapping

Inspected read-only on 30 Nov 2026: MySQL 8.0.46, database `itrend`.

## Existing table `search_term_placement_data`

About 1.76 million rows (estimate), 1.15 GB. **It is not modified by this job.**

- Primary key `id`; unique key `uk_row_key (row_key)`; indexes `(date, campaign_id)` and `(campaign_id)`.
- `row_key` is described as "SHA-256 of the natural key (upsert key), NULL on rows loaded before 2026-11-20".
- Every column except `id` is nullable.
- **Daily grain:** a `date` column and no hour column, so it cannot hold hourly rows. A separate table,
  `search_term_placement_data_hourly`, was requested; it did not exist at inspection time.
- Read by the PPC backend (`targeting_360`). The program that loads it was not found in the local workspace.

## Natural key check

One day of the daily table (`2026-11-27`, 102,351 rows, one `report_id`):

| Key used | Repeated rows |
| --- | --- |
| all nine dimensions below | **0** |
| without `search_term` | 15,740 |
| without `advertised_product_id` | 22,756 |
| without `placement_classification` | 29,156 |
| without `targeting` | 47,328 |
| without `targeting_match_type` | 190 |
| without `campaign_country`, `campaign_id`, `ad_group_id` or `advertised_product_marketplace` | 0 |

The last four add nothing on that day but are kept as identity dimensions. Blank values occur in the product,
placement, targeting, match type and search term columns. 84,440 of the rows had search term `(Other)`.

The hourly key is `date`, `hour` and: `campaign_country`, `campaign_id`, `ad_group_id`, `advertised_product_id`,
`advertised_product_marketplace`, `placement_classification`, `targeting`, `targeting_match_type`, `search_term`.
It is stored as `row_key` (SHA-256), because `targeting` and `search_term` are too long for a composite index.
Names, bid, status and metrics are not part of it, so revising them updates the row.

This check is on the daily data. The hourly report is checked on every load: two rows with one key and different
figures reject the file.

## Column mapping

**Confirmed against the live report on 30 Nov 2026** (31 headers). The report has no account ID or keyword column. All 2,192,851 rows of the seven-day file (23-29 Nov, 24 hours) were
valid with no repeated key. The table lists every accepted spelling; matching ignores case, spaces, punctuation
and a currency suffix such as `(USD)`.

| Table column | Type | Report header accepted | Required | In daily table |
| --- | --- | --- | --- | --- |
| `date` | DATE | Date, Report date, Day, or from Start time / Date hour | yes | yes |
| `hour` | TINYINT | Hour, Hour of day, Start hour, or from Start time / Date hour | yes | **new** |
| `account_id` | VARCHAR(64) | Account ID, Advertiser account ID, Entity ID | | **new** |
| `campaign_id` | BIGINT | Campaign ID | yes, key | yes |
| `campaign_name` | VARCHAR(500) | Campaign name | | yes |
| `campaign_budget_amount` | DECIMAL(18,4) | Campaign budget amount | | **new** |
| `campaign_delivery_status` | VARCHAR(100) | Campaign delivery status | | **new** |
| `campaign_country` | VARCHAR(100) | Campaign country, Country | yes, key | yes |
| `advertised_product_id` | VARCHAR(100) | Advertised product ID, Advertised ASIN | yes, key | yes |
| `advertised_product_marketplace` | VARCHAR(100) | Advertised product marketplace | yes, key | yes |
| `placement_classification` | VARCHAR(255) | Placement classification, Placement | yes, key | yes |
| `target_id` | VARCHAR(64) | Target ID, Targeting ID, Keyword ID | | **new** |
| `target_type` | VARCHAR(100) | Target type | | **new** |
| `target_bid` | DECIMAL(18,4) | Target bid | | yes |
| `target_status` | VARCHAR(100) | Target status | | yes |
| `targeting` | TEXT | Targeting, Targeting expression, Target value | yes, key | yes |
| `keyword` | TEXT | Keyword, Keyword text | | **new** |
| `budget_currency` | VARCHAR(20) | Budget currency, Currency | | yes |
| `targeting_match_type` | VARCHAR(100) | Targeting match type, Match type | yes, key | yes |
| `ad_group_id` | BIGINT | Ad group ID | yes, key | yes |
| `ad_group_name` | VARCHAR(500) | Ad group name | | yes |
| `portfolio_id` | BIGINT | Portfolio ID (`-1` kept as written) | | **new** |
| `portfolio_name` | VARCHAR(500) | Portfolio name | | yes |
| `search_term` | TEXT | Search term, Customer search term, Matched search term | yes, key | yes |
| `impressions` | BIGINT | Impressions | yes | yes |
| `clicks` | BIGINT | Clicks | yes | yes |
| `spend` | DECIMAL(18,4) | Spend, Total cost, Cost | yes | yes |
| `purchases` | BIGINT | Purchases, Orders | | yes |
| `purchases_multi_touch` | DECIMAL(18,4) | Purchases (multi-touch) | | yes |
| `sales` | DECIMAL(18,4) | Sales, 7 Day Total Sales | | yes |
| `sales_multi_touch` | DECIMAL(18,4) | Sales (multi-touch) | | yes |
| `units_sold` | BIGINT | Units sold, Units | | yes |
| `units_sold_multi_touch` | DECIMAL(18,4) | Units sold (multi-touch) | | yes |
| `report_id` | VARCHAR(36) | from the download link or report URL, when present | | yes |
| `report_created_at` | DATETIME | "Date created" in report history | | **new** |
| `loaded_at` | DATETIME | UTC time the row was inserted or changed | | yes |
| `row_key` | CHAR(64) | computed | | yes |

A report column with no table column is not stored; the run warns and names it.

Blank, `-` and `N/A` metrics become NULL. An optional column missing from a report leaves stored values unchanged.
