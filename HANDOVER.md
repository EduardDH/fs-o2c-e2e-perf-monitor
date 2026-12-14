# O2C E2E Performance Monitor: current state and handover

Last updated: 2026-12-14 (end of second session)

## Next session: start here

1. Read [README.md](README.md), especially "Metric definition (baseline principle)".
2. Check the SD reload below (is VZ payment present for Aug–Nov in `v_o2c_monthly_table`?).
3. Continue [OPEN_ITEMS.md](OPEN_ITEMS.md). Open P1/P2 items: #5, #6, #7 (code done, reload pending user confirmation), #8–#10. Dashboard: item 20 (BTP page is live, replaces Looker; remaining list there) and #12 gaps. Operations: #16–#18.
4. Workflow (user decision 2026-12-14): `main` is the default branch. Commit and push directly to `main`, no PRs. Run the tests and a `--dry-run` first. Update the item's `Status` in OPEN_ITEMS.md and add the result to this file.
5. Business decisions taken on 2026-12-14:
   - **#3:** keep the copied regional XI values and mark them as regional.
   - **#7:** order count = unique customer orders invoiced in the month. BRIM uses distinct `ZZ_PO_NUMBER` per country with a date filter; SD uses distinct `BSTNK` per country.
   - **#2:** XI and rating come from two fixed windows (00:00–02:00 and 10:00–12:00) on Wednesday and Saturday.
   - If a new business decision comes up, prepare the options with data from DP1 and ask the user. Don't choose yourself.
6. Ask before deploying, reloading BigQuery or deleting things. Never print credentials. DP1 may be queried read-only (user confirmed 2026-12-14).

## Dashboard moved to BTP (2026-12-14)

The Looker report is replaced by a page in the LATAM Billing Dashboard app: `https://latam-billing.cfapps.eu10.hana.ondemand.com/o2c-e2e-perf` (repo `fs-latam-billing-dashboard`, commit `2665194`, route `/o2c-e2e-perf`, API `/api/v1/o2c/monthly`). Same users as the LATAM dashboard, link only. Data: `v_o2c_monthly_table` through CF service `o2c-bq`. Second release the same day added Trend, New market, unit toggle, coverage column and the sample label. Looker stays in parallel. Remaining work: OPEN_ITEMS #20.

## State at the end of the session (2026-12-14)

- **Repo:** only `main` exists (default, local and remote). Loader is `o2c_e2e_perf_monitor.py`; 35 tests pass.
- **Server:** runs the current `main` loader (md5 `c955d3bdf6d42ef0d27b62db810b7bac`, includes window sampling and the VE to VZ fix). Backups: `o2c_e2e_perf_monitor.py.bak_20261211`, `.bak_20261214`, `.bak_pr7`, `.bak_main`; crontab backup `crontab.bak_20261214`.
- **Cron:** `0 7 2 * *` monthly run, and `0 3 * * 4,0 ... --samples` (Thursday/Sunday, loads Wednesday/Saturday).
- **BigQuery:** new table `o2c_window_samples` (84 rows for 2026-12-12). `v_o2c_monthly_table` replaced with the new view (xi_scope, missing_stages, na_stages, is_complete, total_complete_seconds); old definition in `bigquery/previous/`.
- **SD reload (pending at the time of writing):** the user approved reloading Aug–Nov to fix VZ payment (payment jobs are logged as `VE`). Plan: `--only sd --month 2026MM` for 202608–202611, so XI and rating stay untouched. A dry-run for 202611 was started on the server and had not reported yet; the real reload had **not** been run. Verify before repeating.
- **Item 7 (2026-12-14, later in the session):** loader changed to the agreed order definition (BRIM distinct `ZZ_PO_NUMBER` per country with `BILLCRDATE` filter; SD distinct `BSTNK` per country). Tested on DP1 for 202611, details in OPEN_ITEMS #7. **Deployed (server md5 `ebf6d73af8674ad57f19724ba04d2512`, commit `a443b50`) and reloaded** for 202604–202611 with `--only jobs` (new mode: BRIM and SD stages plus coverage, no XI/rating). This also fixed VZ payment for Aug–Nov. Old files: `o2c_e2e_perf_monitor.py.bak_pre_order_def` on the server.
- **Also done this session:** view `v_o2c_monthly_table` has dashboard columns (`*_display`, `rank_complete`, `index_vs_baseline`, `volume_band`, `xi_sample_note`, `coverage_flag`), applied in BigQuery; coverage KPI (flow `coverage`) in the loader; `--check` mode (load and grant check, #16/#17); DDL of all tables in `bigquery/`. Looker table was switched to the new fields by the user.
- **Open for the user:** (1) add the `--check` cron entry on the server and choose the alert channel (suggested `30 8 3 * *`, output to log, non-zero exit); (2) #10 needs the meaning of the `MSGSTATE` values; (3) #5/#6 need an agreed messages-per-order assumption (samples have no order count per window); (4) 7.6M job-seconds (10%) in `ZBC_JOBMON` have no country (#8); (5) Looker layout (#12, #13), trend legend, date control.
- **Not done:** Looker changes (regional marker and footnote, `total_complete_seconds` ranking, n/a as "–", sample label for XI/rating, dashboard redesign #12), item 7 and the per-order XI/rating (#5, #6).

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

- OPEN_ITEMS #1 done: `b1129ae` reverted (`6101714`). #11 closed (no change needed). #19 done. #4 and #14 done in BigQuery; #2, #3, #15 in progress (see OPEN_ITEMS).

## Window sampling for XI and rating (2026-12-14)

- New mode `python3 o2c_e2e_perf_monitor.py --samples [--day YYYYMMDD] [--dry-run]` loads raw sums for two windows (EXETIMEST 00:00–02:00 and 10:00–12:00, the LATAM and APAC peaks) into `o2c_window_samples` (DDL: `bigquery/o2c_window_samples.sql`, not created yet).
- Cron added by the user and verified on the server 2026-12-14: `0 3 * * 4,0 cd /datafs/home/dlhadm/fs-o2c-e2e-perf-monitor && /usr/bin/python3.11 o2c_e2e_perf_monitor.py --samples >> log/o2c_samples_$(date +\%Y\%m\%d_\%H\%M\%S).log 2>&1` (Thursday and Sunday, loads yesterday = Wednesday / Saturday).
- 2026-12-14: table `o2c_window_samples` created in BigQuery (`sample_window` column, since WINDOW is reserved). Loader deployed to the server (md5 `eddacb119f7ef1b3b3aacb109ebb9da0`, backup `o2c_e2e_perf_monitor.py.bak_20261214`). First real run for 2026-12-12 loaded 84 rows (exit 0, one load_id).
- Dry-run on DP1 for 2026-12-12: 84 sample rows. Observation: `GLOVO_ES_ORDERS` (212 s/message) and `GLOVO_PT_ORDERS` (54 s/message) are far above all others (about 3 s/message), probably queue waiting in INIT→EXE. Review before they enter the Total.
- The monthly run now reads the samples of the target month from `o2c_window_samples` (Σ seconds ÷ Σ messages per country; latest load per day and window). Without samples (months before Dec 2026, dry-run) it falls back to the single-day sample with a warning. Not deployed yet (PR `feat/monthly-from-samples`).

## Views (applied 2026-12-14)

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
- Repo state: default branch `main`. Server has no git; deploy is a file copy of the loader to `o2c_e2e_perf_monitor.py` (Latin "c").
