-- v_o2c_monthly_table (proposed version, OPEN_ITEMS #3, #4)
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
