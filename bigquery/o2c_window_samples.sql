-- DDL exported from BigQuery on 2026-12-14 (OPEN_ITEMS #15)
CREATE TABLE `dh-fs-sap-development-8865.o2c_e2e_perf.o2c_window_samples`
(
  sample_date DATE NOT NULL,
  sample_window STRING NOT NULL,
  country STRING NOT NULL,
  sid STRING NOT NULL,
  flow STRING NOT NULL,
  stage_code STRING NOT NULL,
  runtime_seconds FLOAT64 NOT NULL,
  message_count INT64,
  load_id STRING NOT NULL,
  load_ts TIMESTAMP NOT NULL
)
PARTITION BY sample_date
CLUSTER BY country, flow;
