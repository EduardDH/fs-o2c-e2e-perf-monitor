-- DDL exported from BigQuery on 2026-12-14 (OPEN_ITEMS #15)
CREATE TABLE `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots`
(
  month DATE NOT NULL,
  country STRING NOT NULL,
  sid STRING NOT NULL,
  flow STRING NOT NULL,
  stage_code STRING NOT NULL,
  avg_seconds FLOAT64,
  order_count INT64,
  runtime_seconds FLOAT64,
  load_ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP(),
  load_id STRING
)
PARTITION BY month
CLUSTER BY country, flow, stage_code;
