WITH latest AS (
  SELECT * EXCEPT(rn) FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY month, country, sid, flow, stage_code
      ORDER BY load_ts DESC
    ) AS rn
    FROM `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots`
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
LEFT JOIN `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_names` m USING (stage_code)