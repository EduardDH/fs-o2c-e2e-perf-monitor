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
    MAX(IF(stage_code='xi_median', avg_seconds, NULL)) AS xi_median_seconds,
    MAX(IF(stage_code='xi_median', order_count, NULL)) AS xi_message_count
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
  xi.xi_median_seconds,
  f.rating_seconds, f.billing_seconds, f.invoicing_seconds,
  f.printing_seconds, f.payment_seconds,
  ( COALESCE(xi.xi_median_seconds, 0)
  + COALESCE(f.rating_seconds,     0)
  + COALESCE(f.billing_seconds,    0)
  + COALESCE(f.invoicing_seconds,  0)
  + COALESCE(f.printing_seconds,   0)
  + COALESCE(f.payment_seconds,    0)
  )                                                                  AS total_seconds
FROM flow_rows f
LEFT JOIN xi USING (month, country, sid)