# O2C E2E Performance Monitor: current state and handover

Last updated: 2026-12-14

## Next session: start here

1. Read [README.md](README.md), especially "Metric definition (baseline principle)".
2. Work through [OPEN_ITEMS.md](OPEN_ITEMS.md) top-down, starting with **#1 (revert `b1129ae`)**.
3. Per item: create a branch from `feat/bigquery-migration` (the default branch), fix it, run the tests and a `--dry-run` on the server, then open a PR. Update the item's `Status` in OPEN_ITEMS.md and add the result to this file.
4. Business decisions taken on 2026-12-14:
   - **#3:** keep the copied regional XI values and mark them as regional.
   - **#7:** order count = unique customer orders invoiced in the month. BRIM uses distinct `ZZ_PO_NUMBER` per country with a date filter; SD uses distinct `BSTNK` per country.
   - If a new business decision comes up, prepare the options with data from DP1 and ask the user. Don't choose yourself.
5. Don't deploy or reload BigQuery without the user's confirmation. Never print credentials.

## Decision 2026-12-14: metric principle

- **Purpose of the dashboard:** compare markets (SD/BRIM, different business logic) against one baseline, for example to judge a new market's performance.
- **Agreed metric:** **processing seconds per order = total job-seconds of all parallel jobs ÷ orders.**
  - Elapsed time is not used: a market must not look faster because it runs 40 parallel jobs instead of 10.
  - Polling designs keep their full cost.
- **Consequence:** the payment fix `b1129ae` (below) contradicts this principle and is to be reverted (OPEN_ITEMS #1).
- **Business review of the current logic, gaps found:**
  - XI and rating are sampled from one day, and the Aug–Nov values are all from Dec 7.
  - Regional XI is copied to every member country.
  - The Total treats missing data as 0.
  - XI and rating are per message, not per order.
  - The order definitions differ between SD and BRIM.
  - Stage coverage is incomplete.
  - Details are in OPEN_ITEMS #2–#11.

## Issue

Looker Studio dashboard "O2C E2E Performance Monitor" shows no data after July 2026. The monthly table also shows "No data" for Jan 1 - Dec 7 2026.

## Architecture (verified)

- Loader: `o2c_e2e_perf_monitor.py`. Reads DP1 HANA, streams rows into BigQuery `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots`.
- Views `v_o2c_monthly_table` and `v_o2c_historical` (latest row per month/country/sid/flow/stage by `load_ts`) feed the dashboard. Views were checked and are fine.
- Runs on `dlhs6055ai.dlh.msgcloud.de` as user `dlhadm` (not the local username), dir `/datafs/home/dlhadm/fs-o2c-e2e-perf-monitor`.
- Cron: `0 7 2 * *`, python3.11, log `log/o2c_e2e_<timestamp>.log` plus `log/o2c_e2e_DP1.log`. Each run loads the previous month.
- SSH: `ssh -i /Users/eduard.zaynullin/secure/rsa2.pem dlhadm@dlhs6055ai.dlh.msgcloud.de` (key must be loaded with `ssh-add`, it has a passphrase).
- CLI: `--dry-run`, `--month YYYYMM`, `--only`. `connect_db` runs `SET SCHEMA SAPDAT`.

## Findings

1. BigQuery holds data for months 2026-04 to 2026-07. Last successful load: 2026-08-02 (July data, 190 rows).
2. Runs on Sep 2, Oct 2, Nov 2 and Dec 2 all failed at HANA login (`authentication failed`, error 10). Nothing was loaded. Code and cron are unchanged and not at fault.
3. On 2026-12-08 the HANA user/password in the server's `config.json` (`HANA_DB_cred`) were replaced with the `DATADOG_MONI` user (credentials taken from another script on the server, by the user). Login works.
4. `DATADOG_MONI` lacks privileges (HANA error 258). Table check in schema SAPDAT:
   - OK: SXMSPMAST, SXMSPEMAS, T001, TBTCO, VBAK (XI flow works)
   - Denied: VBRK, VBRP (SD invoiced orders), ZBC_JOBMON (BRIM/SD runtimes), `/1FE/0GC004IT<NN>` and `/1FE/0RB004IT<NN>` (BRIM invoiced orders; monthly tables, about 150 exist)
5. A dry-run for 202611 completed with exit 0 but produced XI rows only. The SD/BRIM queries swallow the error and log it (532+ errors), so a real run would load partial data and still end with "Done".

## Resolved

- Privileges: `DATADOG_MONI` was granted SELECT on all required tables (2026-12-11 check on the server: 158 of 158 tables OK, including VBRK, VBRP, ZBC_JOBMON and all 150 `/1FE/0GC004IT*` / `/1FE/0RB004IT*`). Grants are object-level, so a new monthly `/1FE/` table may need its own grant.
- Fail-loudly fix (PR #1, `2da5a67`) is merged into `feat/bigquery-migration` and deployed to the server (2026-12-11, md5 of local and server file match). The old file is kept as `o2c_e2e_perf_monitor.py.bak_20261211`.
- Backfill: months 202608 to 202611 were loaded on 2026-12-08 (14:11 to 14:39 UTC) with another user. Validated in BigQuery on 2026-12-11:
  - Each month has one load_id, with brim (53-57 rows, 13-14 countries), sd (66 rows, 23 countries) and xi (76 rows, 38 countries). Same shape as the Jun/Jul loads.
  - No NULL, zero or negative values in avg_seconds / order_count.
  - `v_o2c_monthly_table` returns brim and sd for every month 2026-05 to 2026-11 (it has no xi rows; check that this is by design).
  - A dry-run for 202608 on the server with the new code gave 195 rows, exit 0, no privilege errors.

## Payment metric fix (2026-12-14)

Dashboard showed SD payments of 18.6 s for PY (others 0.01-0.4 s). Investigated on DP1 (`ZBC_JOBMON`, tcode `FPY1`, Nov 2026).

- Country parsing from the job name is correct (`PAYP<date><CC><suffix>`, PY is real).
- Cause: runtime was `SUM(avgdur*jobcount)`. Payment jobs run as 10-50 parallel jobs per run, so this overstated elapsed time by the parallelism for every country. PY also runs payments as continuous polling (about 287 runs/day x 20 jobs = 27.65M job-seconds).
- Polling countries (>5000 runs/month): PY, CL, UY, DO, GT, HN, NI. A per-order payment time is not meaningful for them. Batch countries have 1-120 runs/month.
- Fix (commit `b1129ae`, pushed directly to `main`, no PR): for `FPY1` use `SUM(maxdur)` per run; countries with more than 1000 `FPY1` runs in the month (`PAYMENT_POLLING_MIN_RUNS`) get NULL runtime and no payment row. Other tcodes unchanged. Applies to both BRIM and SD flows. SQL validated on DP1 for Nov; 30 tests pass.
- Effect on Nov values: PH 2.70M -> 67.6k s, SG 1.92M -> 96k s, AR 317k -> 16k s runtime; PY/CL/UY/DO/GT/HN/NI get no row.

### Superseded (2026-12-14): do not deploy, revert

- The same day, the user clarified the dashboard's purpose (see "Decision 2026-12-14" above). `SUM(maxdur)` is elapsed time and depends on parallelism, so it breaks the cross-market baseline. PY's 18.6 s/order is a real cost of its polling design.
- **Action:** revert `b1129ae` (OPEN_ITEMS #1).
- `b1129ae` is only on `main` (`origin/main` = `620606f`) and **not** on `feat/bigquery-migration`. It was never deployed: the server and BigQuery still have `SUM(avgdur*jobcount)`. So no BigQuery delete or reload is needed.
- Checked on DP1 2026-12-14: `ZBC_JOBMON` has the columns `CLIENT, EXTRUNID, STARTTS, ENDTS, TCODE, COUNTRY, SMTP_ADDR, JOBCOUNT, MINDUR, MAXDUR, AVGDUR`. There is no items-processed column, so idle polling runs can't be separated out.

## Progress 2026-12-14

- OPEN_ITEMS #1: `b1129ae` reverted locally on `main` (`6101714`). Loader and tests are identical to `feat/bigquery-migration`; 29 tests pass. Not pushed. Server md5 not compared yet (SSH key not loaded). Local md5: `663c78deb457ec625c673b1964311f1b`.

## Window sampling for XI and rating (2026-12-14)

- New mode `python3 o2c_e2e_perf_monitor.py --samples [--day YYYYMMDD] [--dry-run]` loads raw sums for two windows (EXETIMEST 00:00–02:00 and 10:00–12:00, the LATAM and APAC peaks) into `o2c_window_samples` (DDL: `bigquery/o2c_window_samples.sql`, not created yet).
- Cron added by the user and verified on the server 2026-12-14: `0 3 * * 4,0 cd /datafs/home/dlhadm/fs-o2c-e2e-perf-monitor && /usr/bin/python3.11 o2c_e2e_perf_monitor.py --samples >> log/o2c_samples_$(date +\%Y\%m\%d_\%H\%M\%S).log 2>&1` (Thursday and Sunday, loads yesterday = Wednesday / Saturday).
- 2026-12-14: table `o2c_window_samples` created in BigQuery (`sample_window` column, since WINDOW is reserved). Loader deployed to the server (md5 `eddacb119f7ef1b3b3aacb109ebb9da0`, backup `o2c_e2e_perf_monitor.py.bak_20261214`). First real run for 2026-12-12 loaded 84 rows (exit 0, one load_id).
- Dry-run on DP1 for 2026-12-12: 84 sample rows. Observation: `GLOVO_ES_ORDERS` (212 s/message) and `GLOVO_PT_ORDERS` (54 s/message) are far above all others (about 3 s/message), probably queue waiting in INIT→EXE. Review before they enter the Total.
- The monthly run now reads the samples of the target month from `o2c_window_samples` (Σ seconds ÷ Σ messages per country; latest load per day and window). Without samples (months before Dec 2026, dry-run) it falls back to the single-day sample with a warning. Not deployed yet (PR `feat/monthly-from-samples`).

## Views: proposed version (2026-12-14)

- `bigquery/v_o2c_historical.view.sql` is the deployed definition (exported). `bigquery/v_o2c_monthly_table.view.sql` is the new version, **applied**.
- **Applied to BigQuery on 2026-12-14** (previous definition kept in `bigquery/previous/`). Before: the deployed view took XI from `xi_median`. The sampling mode writes no median, so after the monthly run reads samples (PR #7), new months lose their XI in the Total until the new view (which uses `xi_avg`) is applied. Apply the view together with deploying PR #7.
- Nov 2026 check with the new view: brim 4 of 14 rows complete (10 miss `rating`, loaded for 5 countries only); sd 21 of 23 complete (DE misses xi and payment, 2 miss payment).

## Not done yet

All open work is tracked in [OPEN_ITEMS.md](OPEN_ITEMS.md):

- **Correctness:** #1–#4
- **Baseline comparability:** #5–#11
- **Dashboard:** #12–#14
- **Operations:**
  - #13 Looker "No data"
  - #15 BigQuery DDL not in the repo
  - #16 alert on failed runs
  - #17 grants for new `/1FE/` tables
  - #18 confirm the December run on 2027-01-02
  - #19 repo hygiene

## Notes

- Never print credentials. Local `config.json` and the service-account JSON are untracked/ignored; keep them out of commits.
- Repo state: default branch `feat/bigquery-migration` (local `main` is stale). Server has no git; deploy is a file copy of the loader to `o2c_e2e_perf_monitor.py` (Latin "c").
