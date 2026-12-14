# O2C E2E Performance Monitor: current state and handover

Last updated: 2026-12-14

## Issue

Looker Studio dashboard "O2C E2E Performance Monitor" shows no data after July 2026. The monthly table also shows "No data" for Jan 1 - Dec 7 2026.

## Architecture (verified)

- Loader: `o2с_e2e_perf_monitor.py` (note: Cyrillic "с" in the filename). Reads DP1 HANA, streams rows into BigQuery `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots`.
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

### Not done yet (payment fix)

- Deploy `o2с_e2e_perf_monitor.py` to the server (not deployed; server still has the old logic).
- Delete old `payment` rows for the 7 polling countries in `o2c_metric_snapshots` for 2026-08..2026-11. The views take the latest row per key, so a reload alone will not remove the old PY 18.6.
- Reload 202608..202611 with `--month` (all payment values for batch countries change).

## Not done yet

- December data: the next cron run (2027-01-02 07:00) loads 202612. Confirm the run in `log/` and that rows appear.
- The "No data" in the monthly table in Looker Studio for the Jan-Dec range. Not investigated. Data now exists in the views, so check the Looker Studio data source (field mapping and cached schema vs `v_o2c_monthly_table`), the date range control and the country/flow controls. Jan-Mar 2026 may simply have no data.
- Consider an alert for runs with no insert (the loader now exits non-zero on HANA errors, so cron failures are visible in the exit code only).

## Notes

- Never print credentials. Local `config.json` and the service-account JSON are untracked/ignored; keep them out of commits.
- Repo state: default branch `feat/bigquery-migration` (local `main` is stale). Server has no git; deploy is a file copy of the loader to `o2c_e2e_perf_monitor.py` (Latin "c").
