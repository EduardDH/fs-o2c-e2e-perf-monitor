-- v_o2c_monthly_table (OPEN_ITEMS #3, #4, #9, #12)
-- Changes against the deployed view:
--   * XI uses xi_avg (seconds per message, Σ seconds ÷ Σ messages). The window
--     sampler writes no median, and the median is no longer part of the Total.
--   * xi_scope: 'country', or 'region:LATAM' / 'region:CLM' when the XI value is
--     the regional average copied to every member country (decision 2026-12-14).
--   * missing_stages / is_complete: expected stages per flow
--       brim: xi, rating, billing, invoicing, printing, payment
--       sd:   xi, invoicing, printing, payment
--     rating/billing do not exist for SD (n/a), they are not "missing".
--   * total_complete_seconds: Total only when is_complete; use it for ranking.
--   * total_seconds is kept (sum of the stages that exist) for compatibility.
--   * na_stages: stages that do not exist for a flow/country (investigated on DP1
--     2026-12-14), so they are neither missing nor part of the completeness check:
--       - brim rating: only CT, CY, GR, PL, TR run the 8105* rating jobs; every other
--         BRIM market (BD, ES, HK, MY, PH, PK, PT, SG, TW) has none.
--       - brim CT: only rating jobs carry the CT code; the other stages are not
--         visible under CT (ASSUMPTION: TRNC runs on the TR jobs, not verified).
--       - sd HU: no FPY1 payment jobs.  sd DE: no XI ob_system and no FPY1 jobs.
-- Keep the region lists in sync with _REGION_FAN_OUT in o2c_e2e_perf_monitor.py.
-- Dashboard columns added on top of the base query (2026-12-14, #12, #9, #2), so Looker needs no
-- calculated fields:
--   * <stage>_display (text): number with 3 decimals, 'n/a' stages as '–', expected but missing
--     as 'no data'. xi_display gets the suffix ' ᴿ' for regional values (xi_scope <> 'country').
--     total_display: total_complete_seconds, or 'incomplete'.
--   * rank_complete: rank of the Total among complete rows per month and flow (1 = cheapest).
--   * baseline_seconds: median total_complete_seconds across complete markets per month and flow.
--     index_vs_baseline: 100 * total_complete_seconds / baseline_seconds (100 = baseline).
--   * total_per_1000_orders: total_complete_seconds * 1000, for readable small values.
--   * volume_band / volume_band_sort: order volume class (compare small markets with small ones).
--   * jobmon_coverage / jobmon_unmapped_seconds / coverage_flag (#8): share of the country's
--     zbc_jobmon job-seconds that belong to a counted stage (0..1); flag 'low coverage' below 0.95.
--     Rows come from the loader (flow 'coverage'); NULL for months loaded before it existed.
--   * legend_note: constant legend text for the dashboard, including the assumption
--     1 XI message = 1 order (decision 2026-12-14, OPEN_ITEMS #5, #6).
--   * xi_sample_days / xi_sample_note: number of distinct sample days of the month in
--     o2c_window_samples; 0 = months loaded before the sampler (single-day sample).
WITH base AS (
WITH latest AS (
  SELECT * EXCEPT(rn) FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY month, country, sid, flow, stage_code
      ORDER BY load_ts DESC
    ) AS rn
    FROM `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots`
  ) WHERE rn = 1
),
xi AS (
  SELECT month, country, sid,
    MAX(IF(stage_code='xi_avg',    avg_seconds, NULL)) AS xi_seconds,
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
),
na AS (
  SELECT * FROM UNNEST([
    STRUCT('brim' AS flow, 'BD' AS country, 'rating' AS stage), ('brim','ES','rating'),
    ('brim','HK','rating'), ('brim','MY','rating'), ('brim','PH','rating'),
    ('brim','PK','rating'), ('brim','PT','rating'), ('brim','SG','rating'),
    ('brim','TW','rating'),
    ('brim','CT','billing'), ('brim','CT','invoicing'), ('brim','CT','printing'), ('brim','CT','payment'),
    ('sd','HU','payment'),
    ('sd','DE','xi'), ('sd','DE','payment')
  ])
),
joined AS (
  SELECT
    f.month, f.country, f.sid, f.flow,
    f.no_of_orders,
    xi.xi_message_count,
    xi.xi_seconds,
    xi.xi_median_seconds,
    CASE
      WHEN xi.xi_seconds IS NULL THEN NULL
      WHEN f.country IN ('AR','BO','CL','CR','DO','EC','GT','HN','NI',
                         'PA','PE','PY','SV','UY','VZ') THEN 'region:LATAM'
      WHEN f.country IN ('KH','MM','LA') THEN 'region:CLM'
      ELSE 'country'
    END AS xi_scope,
    f.rating_seconds, f.billing_seconds, f.invoicing_seconds,
    f.printing_seconds, f.payment_seconds
  FROM flow_rows f
  LEFT JOIN xi USING (month, country, sid)
)
SELECT
  j.* EXCEPT (rating_seconds, billing_seconds, invoicing_seconds, printing_seconds, payment_seconds),
  j.rating_seconds, j.billing_seconds, j.invoicing_seconds,
  j.printing_seconds, j.payment_seconds,
  ( COALESCE(j.xi_seconds, 0)
  + COALESCE(j.rating_seconds,     0)
  + COALESCE(j.billing_seconds,    0)
  + COALESCE(j.invoicing_seconds,  0)
  + COALESCE(j.printing_seconds,   0)
  + COALESCE(j.payment_seconds,    0)
  ) AS total_seconds,
  m.missing_stages,
  ARRAY_TO_STRING(x.na_list, ',') AS na_stages,
  (m.missing_stages = '') AS is_complete,
  IF(m.missing_stages = '',
     COALESCE(j.xi_seconds, 0) + COALESCE(j.rating_seconds, 0) + COALESCE(j.billing_seconds, 0)
     + COALESCE(j.invoicing_seconds, 0) + COALESCE(j.printing_seconds, 0) + COALESCE(j.payment_seconds, 0),
     NULL) AS total_complete_seconds
FROM joined j,
UNNEST([STRUCT(
  ARRAY(SELECT n.stage FROM na n WHERE n.flow = j.flow AND n.country = j.country ORDER BY n.stage) AS na_list
)]) AS x,
UNNEST([STRUCT(ARRAY_TO_STRING(ARRAY_CONCAT(
  IF(j.xi_seconds        IS NULL AND 'xi'        NOT IN UNNEST(x.na_list), ['xi'],        []),
  IF(j.flow = 'brim' AND j.rating_seconds  IS NULL AND 'rating'  NOT IN UNNEST(x.na_list), ['rating'],  []),
  IF(j.flow = 'brim' AND j.billing_seconds IS NULL AND 'billing' NOT IN UNNEST(x.na_list), ['billing'], []),
  IF(j.invoicing_seconds IS NULL AND 'invoicing' NOT IN UNNEST(x.na_list), ['invoicing'], []),
  IF(j.printing_seconds  IS NULL AND 'printing'  NOT IN UNNEST(x.na_list), ['printing'],  []),
  IF(j.payment_seconds   IS NULL AND 'payment'   NOT IN UNNEST(x.na_list), ['payment'],   [])
), ',') AS missing_stages)]) AS m
),
samples AS (
  SELECT sid, DATE_TRUNC(sample_date, MONTH) AS month, COUNT(DISTINCT sample_date) AS xi_sample_days
  FROM `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_window_samples`
  GROUP BY sid, month
),
cov AS (
  SELECT month, country, sid,
    ARRAY_AGG(avg_seconds ORDER BY load_ts DESC LIMIT 1)[OFFSET(0)]     AS jobmon_coverage,
    ARRAY_AGG(runtime_seconds ORDER BY load_ts DESC LIMIT 1)[OFFSET(0)] AS jobmon_unmapped_seconds
  FROM `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots`
  WHERE flow = 'coverage' AND stage_code = 'jobmon_coverage'
  GROUP BY month, country, sid
),
enriched AS (
  SELECT b.*, COALESCE(sm.xi_sample_days, 0) AS xi_sample_days,
         cv.jobmon_coverage, cv.jobmon_unmapped_seconds,
         CASE WHEN cv.jobmon_coverage IS NULL THEN 'no coverage data'
              WHEN cv.jobmon_coverage < 0.95 THEN 'low coverage' ELSE 'ok' END AS coverage_flag
  FROM base b
  LEFT JOIN samples sm ON sm.sid = b.sid AND sm.month = b.month
  LEFT JOIN cov cv ON cv.sid = b.sid AND cv.month = b.month AND cv.country = b.country
),
ranked AS (
  SELECT e.*,
    IF(total_complete_seconds IS NOT NULL,
       RANK() OVER (PARTITION BY month, flow, (total_complete_seconds IS NULL) ORDER BY total_complete_seconds), NULL) AS rank_complete,
    PERCENTILE_CONT(total_complete_seconds, 0.5 IGNORE NULLS) OVER (PARTITION BY month, flow) AS baseline_seconds
  FROM enriched e
)
SELECT
  r.* ,
  total_complete_seconds * 1000 AS total_per_1000_orders,
  SAFE_DIVIDE(total_complete_seconds, baseline_seconds) * 100 AS index_vs_baseline,
  CASE WHEN no_of_orders < 100000 THEN '1: < 100k'
       WHEN no_of_orders < 1000000 THEN '2: 100k - 1M'
       WHEN no_of_orders < 5000000 THEN '3: 1M - 5M'
       ELSE '4: > 5M' END AS volume_band,
  CASE WHEN no_of_orders < 100000 THEN 1 WHEN no_of_orders < 1000000 THEN 2
       WHEN no_of_orders < 5000000 THEN 3 ELSE 4 END AS volume_band_sort,
  CASE WHEN xi_sample_days = 0 THEN 'single-day sample'
       WHEN xi_sample_days < 8 THEN CONCAT('thin sample (', CAST(xi_sample_days AS STRING), ' days)')
       ELSE CONCAT('sample (', CAST(xi_sample_days AS STRING), ' days)') END AS xi_sample_note,
  CASE WHEN xi_seconds IS NOT NULL THEN CONCAT(FORMAT('%.3f', xi_seconds), IF(xi_scope = 'country', '', ' ᴿ'))
       WHEN CONTAINS_SUBSTR(na_stages, 'xi') THEN '–'
       WHEN CONTAINS_SUBSTR(missing_stages, 'xi') THEN 'no data' ELSE '–' END AS xi_display,
  CASE WHEN rating_seconds IS NOT NULL THEN FORMAT('%.3f', rating_seconds)
       WHEN CONTAINS_SUBSTR(na_stages, 'rating') THEN '–'
       WHEN CONTAINS_SUBSTR(missing_stages, 'rating') THEN 'no data'
       ELSE '–' END AS rating_display,
  CASE WHEN billing_seconds IS NOT NULL THEN FORMAT('%.3f', billing_seconds)
       WHEN CONTAINS_SUBSTR(na_stages, 'billing') THEN '–'
       WHEN CONTAINS_SUBSTR(missing_stages, 'billing') THEN 'no data'
       ELSE '–' END AS billing_display,
  CASE WHEN invoicing_seconds IS NOT NULL THEN FORMAT('%.3f', invoicing_seconds)
       WHEN CONTAINS_SUBSTR(na_stages, 'invoicing') THEN '–'
       WHEN CONTAINS_SUBSTR(missing_stages, 'invoicing') THEN 'no data'
       ELSE '–' END AS invoicing_display,
  CASE WHEN printing_seconds IS NOT NULL THEN FORMAT('%.3f', printing_seconds)
       WHEN CONTAINS_SUBSTR(na_stages, 'printing') THEN '–'
       WHEN CONTAINS_SUBSTR(missing_stages, 'printing') THEN 'no data'
       ELSE '–' END AS printing_display,
  CASE WHEN payment_seconds IS NOT NULL THEN FORMAT('%.3f', payment_seconds)
       WHEN CONTAINS_SUBSTR(na_stages, 'payment') THEN '–'
       WHEN CONTAINS_SUBSTR(missing_stages, 'payment') THEN 'no data'
       ELSE '–' END AS payment_display,
  IF(total_complete_seconds IS NOT NULL, FORMAT('%.3f', total_complete_seconds), 'incomplete') AS total_display,
  'Total = processing seconds per order, all parallel jobs added up. XI and rating are seconds per XI message, counted as per order (assumption: 1 message = 1 order). ᴿ = regional XI value (LATAM / CLM), the same for all member countries. XI and rating come from samples (see xi_sample_note). "no data" = expected but missing, "–" = does not apply.' AS legend_note
FROM ranked r
