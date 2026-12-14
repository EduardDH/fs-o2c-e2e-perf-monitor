-- Raw XI / BRIM-rating samples from fixed 2-hour windows (see SAMPLE_WINDOWS in
-- o2c_e2e_perf_monitor.py). One row per sample_date, sample_window, country, flow, stage.
-- Replace <project>.<dataset> before running. NOT yet created (needs approval).
CREATE TABLE IF NOT EXISTS `<project>.<dataset>.o2c_window_samples` (
  sample_date     DATE      NOT NULL,
  sample_window   STRING    NOT NULL,  -- '00-02' or '10-12' (EXETIMEST hours)
  country         STRING    NOT NULL,
  sid             STRING    NOT NULL,
  flow            STRING    NOT NULL,  -- 'xi' or 'brim'
  stage_code      STRING    NOT NULL,  -- 'xi_avg' or 'rating'
  runtime_seconds FLOAT64   NOT NULL,  -- XI: sum of INIT->EXE seconds; rating: sum of job seconds
  message_count   INT64,               -- XI messages in the window (rating: same country, same window)
  load_id         STRING    NOT NULL,
  load_ts         TIMESTAMP NOT NULL
)
PARTITION BY sample_date
CLUSTER BY country, flow;
