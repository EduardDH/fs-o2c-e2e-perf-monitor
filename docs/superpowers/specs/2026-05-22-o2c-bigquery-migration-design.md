# O2C E2E Performance Monitor — Migration to BigQuery

**Status:** Draft
**Date:** 2026-05-22
**Owner:** Eduard Zaynullin

## Goal

Convert the existing OTel-based monthly monitor (`o2с_e2e_perf_monitor.py`) into a
BigQuery loader so that end-to-end Order-to-Cash performance can be served by a
Looker report instead of OTel-backed dashboards.

The Looker report (built later, out of scope here) will have two views:

1. **Monthly table** — one row per `(country, flow)` for the previous month, with
   columns for No of Orders, XI processing time, Rating, Billing, Invoicing,
   Printing, Payment, and Total.
2. **Historical chart** — time-series of stage averages across months for trend
   analysis.

## Scope

- Strip all OpenTelemetry code from the script.
- Add BigQuery writer + schema bootstrap.
- Create the BigQuery dataset, fact table, dim table, and two views in GCP
  project `dh-fs-sap-development-8865`, dataset `o2c_e2e_perf`.
- Preserve existing CLI flags: `--dry-run`, `--only {all,sd}`, `--month YYYYMM`.

## Non-goals

- Building the Looker report itself.
- Changing the HANA queries' fundamental logic (only the date window is
  generalised to a configurable month).
- Backfill of historical months (operator-driven via `--month` flag, not
  automated).

## Architecture

### What goes away

- `setup_otel`, `_DryRunGauge`, `_DryRunProvider`.
- All `opentelemetry.*` imports.
- `otel_exporter` and `DH_tags` config keys.

### What gets added

- `setup_bigquery(config, dry_run) -> BQWriter | _DryRunWriter`
- `ensure_schema(client, dataset_id)` — idempotent
  `CREATE SCHEMA / TABLE IF NOT EXISTS` for fact + dim, `CREATE OR REPLACE VIEW`
  for both views, `MERGE` seed of `o2c_metric_names`. Skipped in dry-run.
- `BQWriter.add_row(...)` / `BQWriter.flush()` — buffers rows; one
  `insert_rows_json` streaming insert at the end. Append-only.
- `_DryRunWriter` — prints `INSERT [table] VALUES (...)` style lines instead.
- `resolve_month(arg: str | None) -> date` — returns first-day-of-month for
  the target reporting month (previous month by default).
- New config block (replaces `otel_exporter`):

  ```json
  "bigquery": {
    "project_id": "dh-fs-sap-development-8865",
    "dataset_id": "o2c_e2e_perf",
    "credentials_file": "dh-fs-sap-development-8865-f67dab5c69c4.json"
  }
  ```

### What stays the same

- Single-file standalone script. Filename unchanged.
- Pure-function + small `main()` style.
- `connect_db`, `derive_country_from_ob_system`, and the `fetch_*` SQL
  functions (only their date window changes).
- Logging setup.

### Renamed entry points

- `collect_and_set_metrics` → `collect_rows`. Same control flow, but appends
  rows to a writer instead of calling `gauge.set(...)`.

## BigQuery Schema

### Dataset

- Project: `dh-fs-sap-development-8865`
- Dataset: `o2c_e2e_perf`

### Fact table — `o2c_e2e_perf.o2c_metric_snapshots`

| Column | Type | Notes |
|---|---|---|
| `month` | `DATE` | First day of reporting month, e.g. `2026-04-01`. |
| `country` | `STRING` | ISO-2 (`AR`, `DE`, …) or `UNKNOWN`. |
| `sid` | `STRING` | SAP system ID, e.g. `DP1`. |
| `flow` | `STRING` | `xi` \| `brim` \| `sd`. XI is upstream and shared across BRIM and SD. |
| `stage_code` | `STRING` | FK to `o2c_metric_names.stage_code`. Values: `xi_avg`, `xi_median`, `rating`, `billing`, `invoicing`, `printing`, `payment`. |
| `avg_seconds` | `FLOAT64` | Per-message (XI) or per-order (BRIM/SD) average. Nullable. |
| `order_count` | `INT64` | Denominator used. XI → message count; BRIM → BRIM invoiced order count; SD → SD unique `BSTNK` count. |
| `runtime_seconds` | `FLOAT64` | Raw numerator. NULL for XI (no job runtime; avg comes from `SXMSPMAST` timestamps). |
| `load_ts` | `TIMESTAMP` | `DEFAULT CURRENT_TIMESTAMP()`. Used by views to dedupe re-runs. |
| `load_id` | `STRING` | UUID per script invocation. Traceability for any row. |

- `PARTITION BY month`
- `CLUSTER BY country, flow, stage_code`

### Dim table — `o2c_e2e_perf.o2c_metric_names`

| Column | Type | Notes |
|---|---|---|
| `stage_code` | `STRING` | PK. |
| `display_name` | `STRING` | `"XI (avg)"`, `"XI (median)"`, `"Rating"`, `"Billing"`, `"Invoicing"`, `"Printing"`, `"Payment"`. |
| `sort_order` | `INT64` | `10, 11, 20, 30, 40, 50, 60` — controls column/legend order in Looker. |
| `category` | `STRING` | `integration` (xi_*), `brim` (rating, billing), `shared` (invoicing, printing, payment). |

Seeded by `MERGE` on every script run so adding a stage is self-healing.

### Why these columns

- Keeping `order_count` and `runtime_seconds` (not just `avg_seconds`) lets
  anyone debugging a number in Looker verify both numerator and denominator
  without re-querying HANA.
- `load_ts` + `load_id` make append-only safe: views always pick latest load
  per natural key.
- XI gets two separate `stage_code` values (`xi_avg`, `xi_median`) rather than
  a `metric_type` column — keeps the schema flat and the pivot view simple.

## Views

Both views read from a shared CTE that dedupes append-only writes by
`MAX(load_ts)` per natural key.

### `v_o2c_monthly_table` — Looker view 1

Pivots into one row per `(month, country, sid, flow)`. XI is joined in by
`(month, country, sid)` so a country running both BRIM and SD shows the same XI
time on both rows.

```sql
CREATE OR REPLACE VIEW o2c_e2e_perf.v_o2c_monthly_table AS
WITH latest AS (
  SELECT * EXCEPT(rn) FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY month, country, sid, flow, stage_code
      ORDER BY load_ts DESC
    ) AS rn
    FROM o2c_e2e_perf.o2c_metric_snapshots
  ) WHERE rn = 1
),
xi AS (
  SELECT month, country, sid,
    MAX(IF(stage_code='xi_avg',    avg_seconds, NULL)) AS xi_avg_seconds,
    MAX(IF(stage_code='xi_median', avg_seconds, NULL)) AS xi_median_seconds,
    MAX(IF(stage_code='xi_avg',    order_count, NULL)) AS xi_message_count
  FROM latest WHERE flow = 'xi'
  GROUP BY month, country, sid
),
flow_rows AS (
  SELECT month, country, sid, flow,
    ANY_VALUE(order_count)                                          AS no_of_orders,
    MAX(IF(stage_code='rating',    avg_seconds, NULL))              AS rating_seconds,
    MAX(IF(stage_code='billing',   avg_seconds, NULL))              AS billing_seconds,
    MAX(IF(stage_code='invoicing', avg_seconds, NULL))              AS invoicing_seconds,
    MAX(IF(stage_code='printing',  avg_seconds, NULL))              AS printing_seconds,
    MAX(IF(stage_code='payment',   avg_seconds, NULL))              AS payment_seconds
  FROM latest WHERE flow IN ('brim','sd')
  GROUP BY month, country, sid, flow
)
SELECT
  f.month, f.country, f.sid, f.flow,
  f.no_of_orders,
  xi.xi_message_count,
  xi.xi_avg_seconds,
  f.rating_seconds, f.billing_seconds, f.invoicing_seconds,
  f.printing_seconds, f.payment_seconds,
  ( COALESCE(xi.xi_avg_seconds,    0)
  + COALESCE(f.rating_seconds,     0)
  + COALESCE(f.billing_seconds,    0)
  + COALESCE(f.invoicing_seconds,  0)
  + COALESCE(f.printing_seconds,   0)
  + COALESCE(f.payment_seconds,    0)
  )                                                                  AS total_seconds
FROM flow_rows f
LEFT JOIN xi USING (month, country, sid);
```

In Looker the user filters `month = previous_month` to get the per-country/flow
table directly.

### `v_o2c_historical` — Looker view 2

Long format, joined to `o2c_metric_names` for display name and sort order.
Powers the time-series chart.

```sql
CREATE OR REPLACE VIEW o2c_e2e_perf.v_o2c_historical AS
WITH latest AS (
  SELECT * EXCEPT(rn) FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY month, country, sid, flow, stage_code
      ORDER BY load_ts DESC
    ) AS rn
    FROM o2c_e2e_perf.o2c_metric_snapshots
  ) WHERE rn = 1
)
SELECT
  l.month, l.country, l.sid, l.flow,
  l.stage_code,
  m.display_name AS stage,
  m.sort_order,
  m.category,
  l.avg_seconds, l.order_count, l.runtime_seconds
FROM latest l
LEFT JOIN o2c_e2e_perf.o2c_metric_names m USING (stage_code);
```

### Notes

- Both views are `CREATE OR REPLACE` and re-issued on every script run, so
  view definition changes ship with code.
- Total in view 1 uses `COALESCE(..., 0)`, so a missing stage doesn't NULL out
  the whole total. Trade-off: a country missing a stage will silently
  under-report Total.

## Run-time flow

```
load_config()
setup_logging()
writer = setup_bigquery(config, dry_run)          # BQWriter or _DryRunWriter
  └─ ensure_schema(client, dataset_id)            # skipped in dry-run
conn, cursor = connect_db(config)
month_date = resolve_month(args.month)            # DATE: first day of (args.month or prev month)
load_id    = uuid4().hex
collect_rows(cursor, writer, sid, month_date, load_id, only)
  ├─ XI block (skipped if only='sd'):
  │   rows = fetch_xi_performance_metrics(cursor, month_date)
  │   aggregate per country:
  │     - weighted avg of avg_time    by message_count
  │     - weighted avg of median_time by message_count
  │     - sum message_count
  │   add_row(flow='xi', stage_code='xi_avg',    avg_seconds=..., order_count=msg_count, runtime_seconds=NULL)
  │   add_row(flow='xi', stage_code='xi_median', avg_seconds=..., order_count=msg_count, runtime_seconds=NULL)
  ├─ BRIM block (skipped if only='sd'):
  │   rating_rows = fetch_brim_rating_jobs_runtime(cursor, month_date)
  │   jobmon_rows = fetch_jobmon_runtime(cursor, BRIM∪SD tcodes, month_date)
  │   brim_order_count_by_country = fetch_invoiced_order_count_per_country(cursor, month_date)
  │   rating: divide runtime by per-country XI message_count (from XI aggregation above)
  │   billing/invoicing/printing/payment: divide runtime by BRIM order count
  │   add_row(flow='brim', stage_code=..., ...)
  └─ SD block:
      sd_order_count_by_country = fetch_sd_invoiced_order_count_per_country(cursor, month_date)
      for each SD stage row → add_row(flow='sd', stage_code=..., avg=runtime/order_count, ...)
writer.flush()                                    # streaming insert; dry-run prints
conn.close()
```

## HANA query changes for monthly window

The existing XI and BRIM rating queries are hardcoded to "yesterday". They need
to filter on the full target month:

- `fetch_xi_performance_metrics(cursor, month_date)` — change `EXETIMEST` range
  to `[first_day_of_month, first_day_of_next_month)`.
- `fetch_brim_rating_jobs_runtime(cursor, month_date)` — change `t.strtdate`
  filter to range across the month.
- `fetch_jobmon_runtime`, `fetch_sd_invoiced_order_count_per_country`,
  `fetch_invoiced_order_count_per_country` — already accept/derive month, but
  standardise on a single `month_date: date` parameter rather than mixing
  `YYYYMM` strings and `None`.

## XI per-country aggregation

The current OTel script calls `gauge.set()` once per `ob_system`. Multiple
`ob_system` values map to the same country, so the gauge effectively
last-write-wins. For BigQuery we aggregate per country **before** writing:

- `xi_avg_seconds` = sum(`avg_time` × `message_count`) / sum(`message_count`)
- `xi_median_seconds` = sum(`median_time` × `message_count`) / sum(`message_count`)
  (Not a true median across systems, but a defensible weighted approximation.
  A true cross-system median would need raw timestamps.)
- `xi_message_count` = sum(`message_count`)

## Edge cases & decisions

| Case | Decision |
|---|---|
| Country in BRIM runtime but not in BRIM order count | Skip row, log warning. |
| BRIM order count = 0 | Skip row, log warning. |
| XI message count = 0 for a country (BRIM rating divides by it) | Skip rating row, log warning. |
| `derive_country_from_ob_system` returns `UNKNOWN` | Written with `country='UNKNOWN'` so it's visible in Looker, not silently dropped. |
| Streaming insert partial failure | `insert_rows_json` returns per-row errors; log all and `raise` so cron alerts. No retry — re-run the job. |
| Service account JSON path | Relative to script directory (same pattern as `config.json`). |
| `--dry-run` | `_DryRunWriter.add_row` prints rows; `ensure_schema` is also skipped to avoid creating GCP resources during a test. |
| `--only sd` | Skips XI and BRIM blocks; SD block runs alone. View 1 will show only SD rows for that month. |
| `--month 202604` | Backfill works; append-only means each backfill adds new rows, views always show latest by `load_ts`. |

## Dependencies

- Add `google-cloud-bigquery`.
- Remove `opentelemetry-*`.

## Out of scope (follow-ups)

- The Looker report itself.
- Automated cron / Airflow scheduling.
- Automated backfill across multiple months.
- A "delete old loads after N days" cleanup job (append-only growth is small —
  ~tens of rows per country per month — so deferred).
