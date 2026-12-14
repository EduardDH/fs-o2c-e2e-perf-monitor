# Open items and gaps

Work list for the O2C E2E Performance Monitor. It was created from the business review on 2026-12-14.

- **Goal of every item:** one cross-market baseline, **processing seconds per order** with all parallel jobs added up (see [README.md](README.md#metric-definition-baseline-principle)).
- **How to work it:** `main` is the default branch; commit and push directly to `main`, no PRs (user decision 2026-12-14). Go top-down. Update `Status` when an item starts or finishes. Record the result (commit, validation) in the item, and record the state in [HANDOVER.md](HANDOVER.md).
- **Status values:** `open`, `in progress`, `blocked (reason)`, `done (date, commit)`.
- **Priority:**
  - **P1:** the dashboard shows wrong or misleading numbers.
  - **P2:** the baseline is not comparable across markets.
  - **P3:** dashboard usability and operations.

Line references point to the loader (then still named `o2с_e2e_perf_monitor.py`) as of commit `620606f`; the file is now `o2c_e2e_perf_monitor.py` and the line numbers have moved.

---

## P1: wrong or misleading numbers

### 1. Revert FPY1 elapsed-time change (`b1129ae`)
- **Status:** done (2026-12-14, `6101714`, merged via PR #2; tests pass; server md5 matched the reverted loader before any redeploy)
- **Problem:**
  - `b1129ae` (only on `main`) changed FPY1 runtime to `SUM(maxdur)` (elapsed time) and set it to NULL for polling countries (more than 1000 runs per month).
  - Elapsed time depends on how many jobs run in parallel, so a market with 40 jobs looks faster than one with 10. That breaks the baseline principle.
  - The NULL also hides the real cost of polling designs (PY 18.6 s/order).
- **Fix:**
  - Revert `b1129ae`, so FPY1 uses `SUM(avgdur*jobcount)` like the other tcodes. Remove `PAYMENT_TCODE` / `PAYMENT_POLLING_MIN_RUNS` and the related tests.
  - Keep the README note that polling countries (PY, CL, UY, DO, GT, HN, NI) run payments as polling.
  - Merge to `feat/bigquery-migration` (default branch) by PR.
- **Data:**
  - Nothing to delete or reload. The change was never deployed, so BigQuery already holds `SUM(avgdur*jobcount)` values.
  - Do **not** deploy `b1129ae`.
- **Done when:** the revert is merged, tests pass, and the server file md5 still matches the reverted code.

### 2. XI and Rating are sampled from one day, not the month
- **Status:** in progress (2026-12-14): decided on two fixed windows (00:00–02:00, 10:00–12:00) on Wednesday and Saturday instead of a daily load. Done: table `o2c_window_samples` in BigQuery, `--samples` mode, cron `0 3 * * 4,0` on the server (verified), monthly run reads the samples, loader deployed (server md5 `c955d3bdf6d42ef0d27b62db810b7bac` = `main`), first load for 2026-12-12 (84 rows). Remaining: samples accumulate (first thin month is Dec 2026, full from Jan 2027); mark XI/rating as "sample" in Looker until a month has at least 8 sample days
- **Problem:**
  - `xi_day = date.today() - 1` (L565) is used for XI (L566) and rating (L588).
  - The cron runs on the 2nd, so "month M" gets the traffic of day 1 of month M+1.
  - The Aug–Nov 2026 backfill (run 2026-12-08) holds **Dec 7** values for all four months.
  - Cause: `SXMSPMAST` and rating `TBTCO` rows are kept only for a short time, so a full month can't be queried afterwards.
- **Fix:**
  - Add a daily mode (for example `--daily [YYYYMMDD]`) that loads XI and rating for one day into a new daily table (for example `o2c_daily_snapshots`, with runtime seconds and order/message count per country and stage).
  - Add a daily cron (for example `15 6 * * *`).
  - Build the monthly XI and rating values from the daily table as Σ seconds ÷ Σ orders, in the view or in the monthly run.
  - Until full months exist: mark XI and rating as "sample" in the dashboard, or exclude them from Total and the trend.
- **Data (checked on DP1, 2026-12-14):**
  - `SXMSPMAST` with `MSGSTATE='003'` exists only from 2026-12-11 (about 5–8M messages/day). Older rows are purged, apart from small leftovers, so a daily XI backfill reaches back about 4 days only.
  - `TBTCO` jobs `8105*` start at 2026-11-29 (about 2 weeks).
  - Consequence: a daily load must start as soon as possible. The first full month of XI/rating data will be January 2027 at the earliest if the daily cron starts in December.
- **Done when:** the daily load has run for a full month, and the monthly XI and rating values come from at least 28 days.

### 3. Regional XI copied to every member country
- **Status:** view part done (2026-12-14: `xi_scope` applied in the view). Dashboard: done on the BTP page (2026-12-14, item 20): regional XI cells carry a ᴿ marker and the footnote explains it. Looker is no longer the target
- **Problem:**
  - `_REGION_FAN_OUT` (L81-86) gives every country in a region the full regional XI average and message count. LATAM covers 15 countries; CLM covers KH, MM and LA.
  - The dashboard shows identical XI values (1.04 for all LATAM, 0.59 for KH and LA).
  - Message counts are duplicated, and rating per message uses the regional denominator.
- **Fix options:**
  - (a) Find a country field in the message (payload, sender party or receiver interface) and split by it.
  - (b) Report the region as one row (`LATAM`, `CLM`) and spread it in the view by each country's order share.
  - (c) Accept the copied values and mark them as regional in the dashboard.
- **Decision (user, 2026-12-14):** option (c). Keep `_REGION_FAN_OUT` as it is, and mark the copied values as regional.
- **Fix:**
  - **Loader:** no change to the copy logic.
  - **View or Looker:** add a field `xi_scope` with `country` or `region:LATAM` / `region:CLM`, derived from the country lists in `_REGION_FAN_OUT`. Prefer the view (item 15) over a Looker calculated field, so the list is versioned in one place.
  - **Dashboard:**
    - Mark XI cells of regional countries (for example "1.04 ᴿ" or a different colour).
    - Add a footnote: "LATAM / CLM: regional XI value, the same for all member countries".
  - **Don't add XI message counts across countries:** they are copied for regional countries. Any total must count each region once.
  - **Rating per regional message count:** resolved by item 6 (rating per order), not here.
- **Done when:** regional XI values are visibly marked in the table and the trend, and no dashboard total adds up the copied message counts.

### 4. Total treats missing data as 0
- **Status:** done in BigQuery (2026-12-14: view `v_o2c_monthly_table` applied with `missing_stages`, `na_stages`, `is_complete`, `total_complete_seconds`). Dashboard: done on the BTP page (item 20): rank by `total_complete_seconds`, n/a as "–", incomplete rows greyed with "incomplete" as Total. Looker is no longer the target. (Original Looker remaining list: rank by `total_complete_seconds`, show n/a as "–" and missing as "no data"
- **Problem:**
  - The Total adds only the non-null stages. A market with missing data looks cheaper; for example, DE sd shows 3.0 with no XI and no payment.
  - "n/a" (the stage does not exist for the flow) and "no data" (expected but missing) are not distinguished.
- **Fix:**
  - Define the expected stages per flow:
    - brim: `xi`, `rating`, `billing`, `invoicing`, `printing`, `payment`
    - sd: `xi`, `invoicing`, `printing`, `payment`
  - In the view, add `is_complete` per month/country/flow and a list of missing stages.
  - In the dashboard, show the Total only when `is_complete`, or show it as "incomplete". Show n/a as "–" and missing data as "no data".
- **Done when:** incomplete rows are visibly marked, and the ranking by Total uses complete rows only.

---

## P2: baseline not comparable across markets

### 5. Express XI per order, not per message
- **Status:** done as assumption (2026-12-14, user): 1 XI message = 1 order, so the per-message value is shown as per order. Marked in the view column `legend_note` and in the README. The exact solution (orders counted in the same windows) is not built; revisit if the assumption proves wrong
- **Problem:**
  - `xi_avg` is average seconds per message. If a market sends several messages per order, its order-creation cost per order is understated.
  - It is also a different unit from the job stages.
- **Fix:**
  - XI seconds per order = Σ (avg time × message count) ÷ orders. Use the same order count as the other stages of the flow.
  - Store `runtime_seconds` = total XI seconds on the XI rows (currently NULL, L575).
  - Keep the median as information, not in the Total.
- **Note:** `INIT→EXE` includes waiting in the queue, not only processing. Accept this as an approximation, and document it in the README.

### 6. Express Rating per order, not per XI message
- **Status:** done as assumption (2026-12-14, user): same assumption as item 5; rating stays job-seconds ÷ XI messages of the sample windows
- **Problem:** rating runtime is divided by the XI message count (L598-606). That denominator is regional for LATAM and CLM, and not an order count.
- **Fix:** divide by the same order count as the other BRIM stages, using the monthly sum from the daily table (item 2).

### 7. One order definition for SD and BRIM
- **Status:** done (2026-12-14, `a443b50`): loader deployed (server md5 `ebf6d73af8674ad57f19724ba04d2512`), BRIM and SD stages for 202604–202611 reloaded with `--only jobs` (XI and rating untouched). Nov 2026: all 37 market rows complete, VZ payment now present. Result of the validation below
- **Result (DP1, 202611, new counts):**
  - BRIM date field: `BILLCRDATE` (billing creation date, never empty). Each monthly table holds exactly one month (GC13 Nov 02–26, RB45 Nov 01–30). The loader reads the formula table and its neighbours only when their `BILLCRDATE` range overlaps the month, and raises `HanaQueryError` if the GC or RB formula table does not cover the month.
  - BRIM orders: TR 22.3M (was 52.6M), TW 14.0M, PK 12.1M, PH 11.9M, GR 9.8M, MY 8.7M, ES 6.6M, HK 4.4M, PL 4.3M, BD 3.0M, SG 2.9M, CY 1.2M, PT 0.8M, Z1 0.4M. Runtime 44 s.
  - SD orders (distinct `BSTNK` per country, one query per country): AR 13.3M (was 23.7M), CL 3.4M, PE 3.6M, DE 8,455, and 19 more countries. The per-country query does not hit the memory limit (AR checked). Runtime about 14 min for 23 countries, so the monthly run is slower; accepted.
  - Not needed: the weekly-split fallback.
- **Problem:**
  - **SD** counts `COUNT(DISTINCT BSTNK)` per company code, then adds them up per country (L368-388). A PO number used in two company codes of one country is counted twice.
  - **BRIM** counts distinct `(BUKRS, ZZ_PO_NUMBER, BILLDOCNO)` (L415-419), so an order with several billing documents counts several times. This lowers BRIM's per-order value.
  - The BRIM table is chosen from a suffix formula only (L406-409), with no date filter. A shifted suffix would silently give another month.
- **Decision (user, 2026-12-14):**
  - **Definition:** order count = **unique customer orders invoiced in the month**, for both flows.
  - **BRIM:** count distinct `ZZ_PO_NUMBER` per country, with a date filter on the posting or billing date. Check that the table really covers the month (min/max date).
  - **SD:** count distinct `BSTNK` per country, not per company code.
- **Fix steps:**
  1. **BRIM, find the date column:** list the columns of `/1FE/0GC004IT<NN>` and `/1FE/0RB004IT<NN>` on DP1 (`TABLE_COLUMNS`) and pick the posting or billing date field. Confirm the choice with the user if it is unclear.
  2. **BRIM SQL:**
     - Change `fetch_invoiced_order_count_per_country` (L398-436) to `COUNT(DISTINCT ZZ_PO_NUMBER)` per `LAND1`, over the union of both tables, with the date filter `[month start, next month start)`.
     - A PO that appears in both GC and RB counts once, so take the distinct over the union, not per table.
  3. **BRIM month check:**
     - Before counting, query min/max of the date field per table.
     - If the table doesn't overlap the target month, raise `HanaQueryError` (fail loudly).
     - If the table holds only part of the month, also check the tables for the previous and next suffix, because the month may span two tables.
  4. **SD SQL:**
     - Change `fetch_sd_invoiced_order_count_per_country` (L341-395) to count distinct `BSTNK` per country, with all company codes of the country in one query (`k.BUKRS IN (...)`).
     - **Memory risk:** the query was split per company code because the single query hit the HANA statement memory limit. Per-country queries may still be too large for big countries (AR, PH).
     - **Fallback:** split by date range (for example per week). Distinct counts can't be added across weeks, so instead collect the distinct `BSTNK` values per week, or pre-aggregate with `GROUP BY BSTNK` per week into a temporary table, then count. Test on Nov 2026 on DP1 first.
  5. **Tests:** update the unit tests for both functions.
  6. **Validate:** compare old and new counts per country for 202611 with `--dry-run`. Also check TR brim (52.6M) and AR sd (23.7M) against known order volumes. Expect BRIM counts to drop.
  7. **Reload:** after the user confirms, reload 202604–202611. All `avg_seconds` values of both flows change, because the order count is the denominator of every stage.

### 8. Stage coverage: unmapped jobs
- **Status:** partly done (2026-12-14): coverage KPI in loader and view. Variant-to-country mapping added in the loader (`_VARIANT_COUNTRY`, `PGOW*` = PH; confirmed by the user). Nov 2026 effect on DP1: TR `FPCOPARA` 2.0M to 4.9M job-seconds, TW 0.74M to 1.99M, HK 0.31M to 0.84M, GR, ES, PT, CY, PH, CZ also up; 0.92M job-seconds stay without country (payment variants such as `ACH01`, and `BW*`, `RD*`, `PMO*`, `I_PSPO`). Not deployed or reloaded yet. Still open: unmapped variants, `8110*` jobs, `ZSD_INVOICE_TO_S3`, tcode config
- **Problem:**
  - Only the tcodes `FKKBIX_MA`, `FKKINV_MA`, `FPCOPARA`, `FPY1`, `ZSD_VF06`, `ZSD_VF31F` and the `8105*` jobs are counted.
  - Market-specific logic in other jobs (custom Z-jobs, output, posting, clearing) is invisible, so such a market looks cheaper.
- **Fix:**
  - Move the mappings (tcode or job-name pattern → flow and stage) into a config or mapping table instead of code (`_BRIM_INVOICING_TCODE_TO_STAGE`, `_SD_TCODE_TO_STAGE`).
  - Add a coverage KPI: **unmapped O2C job-seconds per country** compared with mapped job-seconds, from `ZBC_JOBMON` / `TBTCO`.
  - Review the top unmapped jobs with O2C/BRIM experts and add them to stages.
- **Done when:** coverage is shown per country, and countries below an agreed threshold (for example 90%) are marked.

### 9. Fixed overhead distorts small and new markets
- **Status:** open (enhancement)
- **Problem:** every job run has a fixed overhead, so low-volume markets look expensive per order (DE sd: 8,455 orders). This affects the new-market use case directly.
- **Fix:**
  - Show order volume next to seconds per order, and compare markets within volume bands.
  - Optional: split cost into fixed (per run) and variable (seconds per order) by regression of runtime against orders over runs or days. Use the variable part as the main comparison KPI for new markets.

### 10. XI excludes failed and retried messages
- **Status:** closed, negligible (2026-12-14): status texts verified in `SXMSMSTATT` (dictionary domain `SXMSPMSTAT`, table `SXMSMSTAT`): `003` Processed, `021` Canceled Manually, `017` Application Error - Manual Restart Possible, `014` System Error - Manual Restart Possible, `023` System Error - Restart Not Possible, `001` Scheduled. On 2026-12-13 order interfaces (`_SO_`/`_ORDERS_`) had 6,045,128 `003` and only 2 error messages (`014`: 1, `017`: 1); the other errors and all 86,875 `021` are on non-order interfaces. Error rate for orders about 0.00003%, no KPI needed. Revisit only if the error counts grow
- **Problem:** only `MSGSTATE = '003'` counts (L246). Errors and retries also use system time and are a performance signal.
- **Fix:** add an error rate per country (failed ÷ total messages) as a separate KPI. Decide whether to include the processing time of messages that were reprocessed.

### 11. XI ob_systems with `_ORDERS_` map to UNKNOWN
- **Status:** done (2026-12-14, no code change needed)
- **Result (DP1, Nov–Dec 2026):** the only `_ORDERS_` ob_systems are `GLOVO_ES_ORDERS_PRD`, `GLOVO_PL_ORDERS_PRD`, `GLOVO_PT_ORDERS_PRD`. The `GLOVO_` rule already parses them to ES/PL/PT (test exists), and no `_ORDERS_` ob_system lacks `_SO_`/`GLOVO_`. Nothing maps to UNKNOWN. Side finding: `DHSF_SO_WWC_PRD` (16 msgs) parses to country `WWC`, which is not a real country.
- **Problem:** the SQL selects `%_ORDERS_%` (L248), but `derive_countries_from_ob_system` parses only `_SO_` and `GLOVO_` (L106-111). Those messages land in country `UNKNOWN`.
- **Fix:** list the `_ORDERS_` ob_systems on DP1 and add parsing rules or a mapping. Add a test.

---

## P3: dashboard and operations

### 12. Dashboard redesign for the baseline
- **Status:** replaced by the BTP page (item 20). Done there: stacked bar per market, index vs baseline with amber/red, rank, month selector, flow toggle, ᴿ marker. Also done there (2026-12-14, second release): Trend tab with legend (toggle per market, default top 5 by volume, dashed baseline), New-market tab (months since first data vs baseline, orders per month), unit toggle (s per order / s per 1,000 orders), coverage column (amber below 95%, from the `coverage` snapshot rows), visible "sample" badge on XI/rating headers plus a note under the table. Still open there: a shared month control across tabs, and a real go-live date per market (the New-market tab uses the first month in the data, which starts 2026-04). Data side (applied to BigQuery):  `*_display` text columns, `rank_complete`, `baseline_seconds`, `index_vs_baseline`, `total_per_1000_orders`, `volume_band`, `xi_sample_note`. Remaining: build the Looker layout (stacked bar, new-market view, trend legend, shared date control)
- **Changes:**
  - Name the unit: "processing seconds per order (all parallel jobs)".
  - Add a baseline per flow (median across markets). Show each market as an index against it (100 = baseline), with amber/red thresholds.
  - Show a stacked bar per market by stage instead of only the Total.
  - Add a new-market view: seconds per order and order volume over the months since go-live, against the baseline.
  - Trend: add a legend, one panel per flow or the top N markets, and start only with months that have real monthly XI and rating data (item 2).
  - Use one shared date control for the table and the trend.
  - Show small values readably (ms, or seconds per 1,000 orders).
  - Add a coverage column (item 8) and a completeness marker (item 4).

### 13. Looker "No data" for the Jan–Dec range
- **Status:** obsolete if Looker is retired (item 20). Keep open only until the user confirms the Looker report is switched off or kept as a fallback
- **Check:** the Looker data source field mapping and cached schema against `v_o2c_monthly_table`, and the date range and controls. Jan–Mar 2026 have no data (the first month loaded is 2026-04).

### 14. `v_o2c_monthly_table` has no XI rows
- **Status:** done (2026-12-14): by design, XI is joined per country into the flow rows (`xi_seconds`, `xi_message_count`, `xi_scope`); the view has no xi rows. Documented in the header of `bigquery/v_o2c_monthly_table.view.sql`
- **Check:** whether this is by design (XI joined per country into the flow rows, as the screenshot suggests) or a gap. Document the view logic.

### 15. BigQuery schema and view SQL not in the repo
- **Status:** done (2026-12-14): DDL of all three tables and both views is in `bigquery/` (exported from BigQuery through the service account)
- **Fix:** export the DDL of `o2c_metric_snapshots`, `v_o2c_monthly_table` and `v_o2c_historical` (and the new daily table, item 2) into `bigquery/` in the repo. View changes for items 4, 5 and 12 should then be versioned.

### 16. Alert when a run fails or loads no rows
- **Status:** code done (2026-12-14): `--check [--month YYYYMM]` fails with a non-zero exit when brim, sd or xi rows are missing for the month. Needs a cron entry on the server and a channel for the alert (cron mail or other, user decides)
- **Problem:** the Sep–Nov 2026 failures went unnoticed for 4 months. The non-zero exit code is visible only in cron.
- **Fix:** cron wrapper or mail on non-zero exit, and/or a scheduled BigQuery check ("no `load_id` for the previous month by the 3rd").

### 17. New monthly `/1FE/` tables need grants
- **Status:** code done (2026-12-14): `--check` also tries to read the `/1FE/` tables of the month and the next two months; an existing table without SELECT (error 258) is reported. Needs the same cron entry. Basis may still be asked for a role-based grant
- **Problem:** `DATADOG_MONI` has object-level grants. Each new monthly `/1FE/0GC004IT<NN>` / `/1FE/0RB004IT<NN>` table may need a new grant, otherwise the monthly run fails.
- **Fix:** ask Basis for a schema-level or role-based grant, or for a monthly grant step. At minimum, check the grant before the 2nd of each month.

### 18. December 2026 run
- **Status:** open (also add the `--check` cron entry, see 16) (note: the run on 2027-01-02 is the first to read window samples; December will have only the sample days loaded by then, so XI/rating are thin. Also check the Thursday/Sunday sample runs in `log/o2c_samples_*.log`)
- **Check:** after the cron run on 2027-01-02 07:00, check `log/` on the server and the rows for 202612 in BigQuery.

### 19. Repo hygiene
- **Status:** done (2026-12-14): Latin filename, INFO logging, `tests/*` tracked (PR #3); `main` is the default branch, all stale branches deleted locally and on the remote
- **Changes:**
  - Rename the loader to a Latin `o2c_e2e_perf_monitor.py`. The Cyrillic "с" breaks shell completion and grep, and differs from the server name.
  - Make `main` and `feat/bigquery-migration` consistent, then delete the stale branches (`docs/handover-update`, `fix/*`).
  - Remove `tests/*` from `.gitignore`.
  - Set logging to INFO (L33).

---

### 20. BTP page replaces Looker (proof of concept)
- **Status:** done as PoC (2026-12-14, dashboard repo `fs-latam-billing-dashboard`, commit `2665194`): live at `https://latam-billing.cfapps.eu10.hana.ondemand.com/o2c-e2e-perf`, same users as the LATAM dashboard (`Viewer` scope, no separate auth), reachable by link only (no navigation entry), existing LATAM dashboard unchanged. Verified by the user from screenshots (BRIM 14 markets, SD 23 markets, Nov 2026).
- **How it works:** the app reads `v_o2c_monthly_table` from BigQuery through CF user-provided service `o2c-bq` (service-account key of `fs-sap-license-measurement`, approved by the user; key only in the CF service, not in git). 30-minute cache, 200 MB bytes-billed cap per query. BTP egress to Google checked with a throwaway app (2026-12-14).
- **Remaining:**
  - **Key scope:** the key is wider than needed (license measurement). Replace it with a read-only account (`bigquery.dataViewer` on `o2c_e2e_perf`, `bigquery.jobUser`) via `cf update-user-provided-service o2c-bq`. No code change.
  - **Access decision:** the page is open to everyone who has `Viewer`, and `sap_subaccount_everyone` grants it to all subaccount users. Confirm that is wanted for these numbers.
  - **Dashboard gaps:** see item 12 (shared month control, go-live dates).
  - **Access (decided 2026-12-14):** open to everyone with `Viewer`, confirmed by the user. Looker stays in parallel for now.
  - **Data to look at (trend tab):** every BRIM market dips in 2026-07 and PK jumps from about 5 s to about 26 s in 2026-08 and stays there. Check whether the July dip is a loader/sample artefact (single-day XI sample) and what changed for PK in August (XI per message).
  - **Dashboard repo docs:** done (2026-12-14, `docs/OPEN_ITEMS.md` and `CLAUDE.md` in `fs-latam-billing-dashboard`).
  - **Findings to explain in the footnote or a note:** SD markets cluster at index 100 because 17 of 23 share one regional XI value (2.749 s, ᴿ), so their ranking is not meaningful until item 3 is resolved. PY payment is 18.6 s per order (polling design, a real finding, index 728).
  - **History view:** only `v_o2c_monthly_table` is used. `v_o2c_historical` is not read yet.
  - **Looker:** kept in parallel (user, 2026-12-14); decide the switch-off date later, then close item 13.
  - **Dependabot alert:** the push reported alert 48 on `fs-latam-billing-dashboard`; not looked at.

## Findings 2026-12-14 (view completeness check)

- **BRIM rating:** the `8105*` rating jobs exist only for CT, CY, GR, PL, TR (DP1 `TBTCO`, 2 weeks, daily runs). BD, ES, HK, MY, PH, PK, PT, SG, TW have none, so rating is n/a there (set in the view).
- **BRIM CT:** only rating jobs carry the code CT; other stages are n/a under CT (assumption: TRNC runs on the TR jobs, not verified).
- **SD:** VZ payment ran under the jobmon code `VE`: fixed in the loader (`_JOBMON_COUNTRY_ALIASES`), applies to new loads. VZ payment for Aug–Nov is still missing until a reload. HU has no FPY1 jobs and DE has neither XI nor FPY1 jobs, so those stages are n/a.
- **Item 8 input:** `8110*` jobs run for PL (13,000 in 2 weeks) and TR (2,180), unmapped. About 6,875 `FKKBIX_MA` jobs in Nov have an empty country in `ZBC_JOBMON`, so their cost is not attributed to any market.

## Findings 2026-12-14 (coverage, Nov 2026, DP1)

- `ZBC_JOBMON` holds only 7 tcodes. The 6 mapped ones cover almost all job-seconds. The only unmapped one is `ZSD_INVOICE_TO_S3` (about 90k s in 11 countries), so coverage below 97% shows only for DE, KH, MM, NO, SE and a few more.
- **Jobs without country:** about 7.6M job-seconds (roughly 10% of all `ZBC_JOBMON` time) have an empty country, so they are in no market's per-order figure. Needs a decision on how to attribute them (by job name, by variant, or by the order share).
- `8110*` jobs (PL, TR) are outside `ZBC_JOBMON` and still unmapped.

## Decisions 2026-12-14 (end of session)

- **`--check` cron:** on hold, no crontab change (user).
- **#5 / #6:** on hold (user asked for a detailed explanation, given in the session; the open question is the messages-per-order assumption).
- **Looker:** the dashboard moves to `https://latam-billing.cfapps.eu10.hana.ondemand.com/o2c-e2e-perf` (user, 2026-12-14). Items 12 and 13 will be done there; BigQuery stays the source.
- **#18:** stays open.
- **Jobs without country (#8), Nov 2026, job-seconds:** `FPCOPARA` 5.9M, `FKKINV_MA` 1.06M, `FPY1` 0.43M, `FKKBIX_MA` 0.25M (the 6,875 jobs from the first finding are small in seconds). The run ID (`EXTRUNID`) carries the variant as its third word. Top variants without country: `VPTR00` 2.92M s (probably TR), `YTW002` 1.25M (TW), `VPGR0` 0.56M (GR), `YHK002` 0.53M (HK), `VPES` 0.28M (ES), `VP_PT` 0.24M (PT), `I_ICCY` 0.35M (CY, FKKINV_MA), `PSP_CZ` 0.16M (CZ, FKKBIX_MA), `PGOW*` (PH, FKKINV_MA, about 0.4M), `ACH01` (FPY1 payments). User checks the variants in the system to confirm the country; then attribute by variant (a mapping table) in the loader.
