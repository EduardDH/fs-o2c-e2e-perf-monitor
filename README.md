# O2C End-to-End Performance Monitor

A monthly loader that measures how much SAP processing time one order costs, per market (country) and per technology (SD or BRIM). It reads the DP1 HANA database and writes to BigQuery. The dashboard page `/o2c-e2e-perf` on the LATAM Billing Dashboard BTP app reads from there (it replaces the Looker Studio report).

- Open items and known gaps: [OPEN_ITEMS.md](OPEN_ITEMS.md)
- Operational state, history and server access: [HANDOVER.md](HANDOVER.md)

## Purpose

The dashboard compares the system performance of markets against one baseline, for example to judge a newly launched market. Markets differ in technology (SD or BRIM) and in business logic. The logic can sit in order creation, billing, invoicing, printing or payment. So the comparison has to be normalised per order.

## Metric definition (baseline principle)

**Processing seconds per order = total job-seconds of all jobs in a stage ÷ number of orders in the month.**

- **Job-seconds add up every parallel job.** For example, 40 jobs × 10 min = 400 job-minutes. A market must not look faster because it runs 40 parallel jobs instead of 10. Elapsed (wall-clock) time is therefore **not** used.
- **Every stage is in the same unit,** so the stages can be added up into a Total per order.
- **A stage that does not exist in a technology** (for example rating in SD) counts as 0 (n/a). A stage with no data is a gap, not a 0.
- **Polling designs** (for example payments every ~5 min in PY) keep their full cost. A high value is a real finding about the design.

> Not all stages follow this principle yet. XI and Rating, the order count and stage coverage have known gaps. See [OPEN_ITEMS.md](OPEN_ITEMS.md).

## Stages and sources

| Flow | Stage (`stage_code`) | Runtime source | Order count source |
|---|---|---|---|
| xi | `xi_avg`, `xi_median` | `SXMSPMAST` + `SXMSPEMAS` (INIT→EXE of successful messages) | XI message count |
| brim | `rating` | `TBTCO` jobs `8105*` (country = `substring(jobname,13,2)`) | XI message count |
| brim | `billing` | `ZBC_JOBMON` tcode `FKKBIX_MA` | `/1FE/0GC004IT<NN>` + `/1FE/0RB004IT<NN>`, distinct `ZZ_PO_NUMBER` per country, filtered on `BILLCRDATE` |
| brim | `invoicing` | `ZBC_JOBMON` tcode `FKKINV_MA` | same |
| brim | `printing` | `ZBC_JOBMON` tcode `FPCOPARA` | same |
| brim / sd | `payment` | `ZBC_JOBMON` tcode `FPY1` | flow order count |
| sd | `invoicing` | `ZBC_JOBMON` tcode `ZSD_VF06` | `VBRK`/`VBRP`/`VBAK`, distinct `BSTNK` per country (all company codes of the country together) |
| sd | `printing` | `ZBC_JOBMON` tcode `ZSD_VF31F` | same |

**XI and rating unit (decision 2026-12-14):** both are computed per XI message (XI = Σ seconds ÷ Σ messages in the sample windows; rating = rating job-seconds ÷ XI messages) and are shown as per order under the assumption **1 XI message = 1 order**. This understates markets that send several messages per order. The view column `legend_note` carries this text for the dashboard legend.

**Order definition (both flows):** unique customer orders invoiced in the month, per country. A PO or order number used in several company codes or billing documents counts once. The loader fails if the BRIM monthly tables do not cover the month.

The `ZBC_JOBMON` columns are `CLIENT, EXTRUNID, STARTTS, ENDTS, TCODE, COUNTRY, SMTP_ADDR, JOBCOUNT, MINDUR, MAXDUR, AVGDUR`. The table has no "items processed" column. Runtime per run = `AVGDUR * JOBCOUNT`.

## Architecture

```
DP1 HANA (schema SAPDAT)
   │  o2с_e2e_perf_monitor.py   (cron 0 7 2 * * on dlhs6055ai, user dlhadm)
   ▼
BigQuery dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots   (append-only, one load_id per run)
   │  views v_o2c_monthly_table, v_o2c_historical  (latest row per month/country/sid/flow/stage by load_ts)
   ▼
BTP page /o2c-e2e-perf in the LATAM Billing Dashboard app (replaces the Looker Studio report, see OPEN_ITEMS #20)
```

- **Snapshot row:** `month, country, sid, flow, stage_code, avg_seconds, order_count, runtime_seconds, load_id` (`load_ts` is set by BigQuery).
- **BigQuery views:** the dataset and view SQL are managed outside this repo (see OPEN_ITEMS).
- **Reloading a month:** this appends a new `load_id`. The views pick the latest row per key. A row that is no longer produced is **not** removed by a reload; delete it explicitly.

## Repository

| File | Purpose |
|---|---|
| `o2с_e2e_perf_monitor.py` | Loader. **Note:** the "с" in the file name is Cyrillic. On the server the file is called `o2c_e2e_perf_monitor.py` (Latin "c"). |
| `tests/test_o2c_e2e_perf_monitor.py` | pytest unit tests (HANA/BigQuery mocked) |
| `requirements.txt`, `requirements-dev.txt` | `hdbcli`, `google-cloud-bigquery`; `pytest` |
| `HANDOVER.md` | State, history, server access |
| `OPEN_ITEMS.md` | Work list of gaps and fixes |

- **Default branch:** `main` (push directly, no PRs).

## Configuration

`config.json` sits next to the script. It is not committed (`*.json` is ignored). Keys:

- `HANA_DB_cred`: `address`, `port`, `user`, `password`, `SID`
- `bigquery`: `project_id`, `dataset_id`, `credentials_file` (service-account JSON, relative to the script)
- `LogFile.path`: log directory

Never commit or print credentials.

## Running

```bash
pip install -r requirements-dev.txt

python3 o2с_e2e_perf_monitor.py --dry-run                 # previous month, print rows, no BigQuery calls
python3 o2с_e2e_perf_monitor.py --month 202611 --dry-run  # specific month
python3 o2с_e2e_perf_monitor.py --month 202611            # load into BigQuery
python3 o2с_e2e_perf_monitor.py --only sd --dry-run       # SD stages only

python3 -m pytest tests/
```

The loader exits non-zero if any HANA query fails, so partial data is never loaded.

## Deployment

The server has no git. Copy the loader to `/datafs/home/dlhadm/fs-o2c-e2e-perf-monitor/o2c_e2e_perf_monitor.py` (Latin "c") as user `dlhadm`, keep a `.bak_<date>` copy of the old file, and check that the md5 sums match. Access details are in [HANDOVER.md](HANDOVER.md).
