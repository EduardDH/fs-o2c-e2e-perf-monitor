#!/usr/bin/python

# It is a a single standalone monitor, please keep it a pure‑function + small main() style

import argparse
import logging
from logging.handlers import TimedRotatingFileHandler
import time
from datetime import date, timedelta
from hdbcli import dbapi
from hdbcli.dbapi import Error, ProgrammingError
import json
import pathlib
import uuid
from google.cloud import bigquery
from google.oauth2 import service_account
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import set_meter_provider, get_meter

# --- Config and Logging ---

def load_config():
    path = pathlib.Path(__file__).parent.resolve()
    with open(str(path) + '/config.json', 'r') as f:
        return json.load(f)

def setup_logging(path_log):
    """Sets up rotating file logging."""
    logger = logging.getLogger()
    # Use INFO for production as DEBUG can be very noisy.
    logger.setLevel(logging.DEBUG)
    handler = TimedRotatingFileHandler(path_log, when='midnight', interval=1, backupCount=5)
    handler.setFormatter(logging.Formatter(
        '%(asctime)s.%(msecs)03d %(levelname)s %(module)s - %(funcName)s: %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    ))
    if logger.hasHandlers():
        logger.handlers.clear()
    logger.addHandler(handler)


def resolve_month(arg):
    """Return the first day of the target reporting month.

    arg=None  -> previous calendar month relative to today.
    arg='YYYYMM' string -> that month.
    Raises ValueError on bad input.
    """
    if arg is None:
        today = date.today()
        first_of_this = today.replace(day=1)
        last_of_prev = first_of_this - timedelta(days=1)
        return last_of_prev.replace(day=1)
    if len(arg) != 6 or not arg.isdigit():
        raise ValueError(f"month must be a YYYYMM string, got: {arg!r}")
    year, month = int(arg[:4]), int(arg[4:])
    if not 1 <= month <= 12:
        raise ValueError(f"invalid month value: {month}")
    return date(year, month, 1)


def _first_of_next_month(month_date):
    """Return the first day of the month after ``month_date``.

    Uses the day-28 + 4-day trick so the addition always lands in the next
    month regardless of which month we started in.
    """
    return (month_date.replace(day=28) + timedelta(days=4)).replace(day=1)

# --- Database Query Functions ---
# These functions fetch raw data from the HANA database.
# Error handling is added to return an empty list to prevent crashes.

def derive_country_from_ob_system(ob_system: str) -> str:
    """
    Derive country code from OB_SYSTEM name using naming convention:
    - If it contains '_SO_', take letters after '_SO_' and before the next '_'.
    - Else if it starts with 'GLOVO_', take letters after 'GLOVO_' and before the next '_'.
    - Otherwise return 'UNKNOWN'.
    """
    if not ob_system:
        return "UNKNOWN"

    # Pattern 1: *_SO_<COUNTRY>_*
    if "_SO_" in ob_system:
        after = ob_system.split("_SO_", 1)[1]
        country = after.split("_", 1)[0] or "UNKNOWN"
        return country

    # Pattern 2: GLOVO_<COUNTRY>_*
    if ob_system.startswith("GLOVO_"):
        after = ob_system.split("GLOVO_", 1)[1]
        country = after.split("_", 1)[0] or "UNKNOWN"
        return country

    return "UNKNOWN"


def aggregate_xi_per_country(rows):
    """Aggregate per-ob_system XI rows into per-country weighted metrics.

    rows: iterable of (ob_system, message_count, avg_time, median_time).
    Returns dict: country -> {'message_count', 'xi_avg_seconds', 'xi_median_seconds'}.
    Rows with message_count None or <=0 are skipped entirely.
    None values in avg_time/median_time are skipped from that metric's numerator
    and from that metric's denominator (so a missing value never dilutes the avg).
    """
    accum = {}
    for ob_system, message_count, avg_time, median_time in rows:
        if message_count is None or message_count <= 0:
            continue
        country = derive_country_from_ob_system(ob_system)
        bucket = accum.setdefault(country, {
            "message_count": 0,
            "_avg_num": 0.0,
            "_avg_den": 0,
            "_median_num": 0.0,
            "_median_den": 0,
        })
        n = int(message_count)
        bucket["message_count"] += n
        if avg_time is not None:
            bucket["_avg_num"] += float(avg_time) * n
            bucket["_avg_den"] += n
        if median_time is not None:
            bucket["_median_num"] += float(median_time) * n
            bucket["_median_den"] += n

    out = {}
    for country, b in accum.items():
        out[country] = {
            "message_count": b["message_count"],
            "xi_avg_seconds": (b["_avg_num"] / b["_avg_den"]) if b["_avg_den"] > 0 else None,
            "xi_median_seconds": (b["_median_num"] / b["_median_den"]) if b["_median_den"] > 0 else None,
        }
    return out


class BQWriter:
    """Buffers rows for a single streaming insert into the fact table."""

    def __init__(self, client, project_id, dataset_id):
        self._client = client
        self._table_id = f"{project_id}.{dataset_id}.o2c_metric_snapshots"
        self._rows = []

    def add_row(self, *, month, country, sid, flow, stage_code,
                avg_seconds, order_count, runtime_seconds, load_id):
        self._rows.append({
            "month": month.isoformat(),
            "country": country,
            "sid": sid,
            "flow": flow,
            "stage_code": stage_code,
            "avg_seconds": float(avg_seconds) if avg_seconds is not None else None,
            "order_count": int(order_count) if order_count is not None else None,
            "runtime_seconds": float(runtime_seconds) if runtime_seconds is not None else None,
            "load_id": load_id,
        })

    def flush(self):
        if not self._rows:
            logging.warning("BQWriter.flush: no rows to insert.")
            return
        errors = self._client.insert_rows_json(self._table_id, self._rows)
        if errors:
            logging.error("BigQuery insert errors: %s", errors)
            raise RuntimeError(f"BigQuery insert failed: {errors}")
        logging.info("Inserted %d rows into %s", len(self._rows), self._table_id)
        self._rows.clear()


class _DryRunWriter:
    """Stand-in for BQWriter that prints rows instead of inserting them."""

    def __init__(self):
        self._count = 0

    def add_row(self, *, month, country, sid, flow, stage_code,
                avg_seconds, order_count, runtime_seconds, load_id):
        self._count += 1
        print(
            f"[DRY-RUN] INSERT o2c_metric_snapshots VALUES("
            f"month={month.isoformat()}, country={country}, sid={sid}, flow={flow}, "
            f"stage_code={stage_code}, avg_seconds={avg_seconds}, "
            f"order_count={order_count}, runtime_seconds={runtime_seconds}, "
            f"load_id={load_id})"
        )

    def flush(self):
        print(f"[DRY-RUN] flush() called: {self._count} rows would be inserted")


# --- BigQuery schema bootstrap ---

_DDL_FACT_TABLE = """
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.o2c_metric_snapshots` (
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
CLUSTER BY country, flow, stage_code
"""

_DDL_DIM_TABLE = """
CREATE TABLE IF NOT EXISTS `{project}.{dataset}.o2c_metric_names` (
  stage_code STRING NOT NULL,
  display_name STRING NOT NULL,
  sort_order INT64 NOT NULL,
  category STRING NOT NULL
)
"""

_DDL_DIM_SEED = """
MERGE `{project}.{dataset}.o2c_metric_names` T
USING (
  SELECT 'xi_avg' AS stage_code, 'XI (avg)' AS display_name, 10 AS sort_order, 'integration' AS category
  UNION ALL SELECT 'xi_median', 'XI (median)', 11, 'integration'
  UNION ALL SELECT 'rating',    'Rating',      20, 'brim'
  UNION ALL SELECT 'billing',   'Billing',     30, 'brim'
  UNION ALL SELECT 'invoicing', 'Invoicing',   40, 'shared'
  UNION ALL SELECT 'printing',  'Printing',    50, 'shared'
  UNION ALL SELECT 'payment',   'Payment',     60, 'shared'
) S
ON T.stage_code = S.stage_code
WHEN MATCHED THEN UPDATE SET
  display_name = S.display_name,
  sort_order   = S.sort_order,
  category     = S.category
WHEN NOT MATCHED THEN INSERT (stage_code, display_name, sort_order, category)
  VALUES (S.stage_code, S.display_name, S.sort_order, S.category)
"""

_DDL_VIEW_MONTHLY = """
CREATE OR REPLACE VIEW `{project}.{dataset}.v_o2c_monthly_table` AS
WITH latest AS (
  SELECT * EXCEPT(rn) FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY month, country, sid, flow, stage_code
      ORDER BY load_ts DESC
    ) AS rn
    FROM `{project}.{dataset}.o2c_metric_snapshots`
  ) WHERE rn = 1
),
xi AS (
  SELECT month, country, sid,
    MAX(IF(stage_code='xi_avg',    avg_seconds, NULL)) AS xi_avg_seconds,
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
)
SELECT
  f.month, f.country, f.sid, f.flow,
  f.no_of_orders,
  xi.xi_message_count,
  xi.xi_avg_seconds,
  f.rating_seconds, f.billing_seconds, f.invoicing_seconds,
  f.printing_seconds, f.payment_seconds,
  ( COALESCE(xi.xi_avg_seconds,    0)
  + COALESCE(f.rating_seconds,     0)
  + COALESCE(f.billing_seconds,    0)
  + COALESCE(f.invoicing_seconds,  0)
  + COALESCE(f.printing_seconds,   0)
  + COALESCE(f.payment_seconds,    0)
  )                                                                  AS total_seconds
FROM flow_rows f
LEFT JOIN xi USING (month, country, sid)
"""

_DDL_VIEW_HISTORICAL = """
CREATE OR REPLACE VIEW `{project}.{dataset}.v_o2c_historical` AS
WITH latest AS (
  SELECT * EXCEPT(rn) FROM (
    SELECT *, ROW_NUMBER() OVER (
      PARTITION BY month, country, sid, flow, stage_code
      ORDER BY load_ts DESC
    ) AS rn
    FROM `{project}.{dataset}.o2c_metric_snapshots`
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
LEFT JOIN `{project}.{dataset}.o2c_metric_names` m USING (stage_code)
"""


def ensure_schema(client, project_id, dataset_id, location="EU"):
    """Create dataset, tables, views, and seed the dim table. Idempotent."""
    dataset_ref = bigquery.Dataset(f"{project_id}.{dataset_id}")
    dataset_ref.location = location
    client.create_dataset(dataset_ref, exists_ok=True)
    logging.info("Ensured dataset %s.%s exists in %s.", project_id, dataset_id, location)

    for label, ddl in [
        ("fact table",   _DDL_FACT_TABLE),
        ("dim table",    _DDL_DIM_TABLE),
        ("dim seed",     _DDL_DIM_SEED),
        ("view monthly", _DDL_VIEW_MONTHLY),
        ("view history", _DDL_VIEW_HISTORICAL),
    ]:
        sql = ddl.format(project=project_id, dataset=dataset_id)
        client.query(sql).result()
        logging.info("Applied DDL: %s", label)


def fetch_xi_performance_metrics(cursor, month_date):
    """
    Avg and Median processing time (in seconds) for OB_SYSTEMs matching
    '*_ORDERS_*' or '*_SO_*', over messages with EXETIMEST in the target month.
    """
    next_month = _first_of_next_month(month_date)
    start_str = month_date.strftime('%Y%m%d') + '000000'
    end_str = next_month.strftime('%Y%m%d') + '000000'

    sql = f"""
        SELECT
            i.ob_system,
            COUNT(*) AS message_count,
            AVG(
                nano100_BETWEEN(
                    TO_TIMESTAMP(TO_NVARCHAR(h.INITTIMEST, '00000000000000.0000000'), 'YYYYMMDDHH24MISS.FF7'),
                    TO_TIMESTAMP(TO_NVARCHAR(h.EXETIMEST, '00000000000000.0000000'), 'YYYYMMDDHH24MISS.FF7')
                ) / 10000000.0
            ) AS avg_time,
            MEDIAN(
                nano100_BETWEEN(
                    TO_TIMESTAMP(TO_NVARCHAR(h.INITTIMEST, '00000000000000.0000000'), 'YYYYMMDDHH24MISS.FF7'),
                    TO_TIMESTAMP(TO_NVARCHAR(h.EXETIMEST, '00000000000000.0000000'), 'YYYYMMDDHH24MISS.FF7')
                ) / 10000000.0
            ) AS median_time
        FROM SXMSPMAST h
        LEFT JOIN SXMSPEMAS i ON h.MSGGUID = i.MSGGUID
        WHERE
            h.EXETIMEST >= '{start_str}'
            AND h.EXETIMEST < '{end_str}'
            AND h.MSGSTATE = '003'
            AND (
                i.ob_system LIKE '%_ORDERS_%'
                OR i.ob_system LIKE '%_SO_%'
            )
        GROUP BY i.ob_system
    """

    try:
        cursor.execute(sql)
        return cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching XI performance metrics: %s', e)
        return []


def fetch_brim_rating_jobs_runtime(cursor, month_date):
    """BRIM Rating jobs runtime per country across the target month."""
    next_month = _first_of_next_month(month_date)
    start_str = month_date.strftime('%Y%m%d')
    end_str = next_month.strftime('%Y%m%d')

    sql = f"""
        SELECT
            substring(t.jobname, 13, 2) AS country,
            SUM(seconds_between(
                to_timestamp(CONCAT(t.strtdate, t.strttime), 'YYYYMMDDHH24MISS'),
                to_timestamp(CONCAT(t.enddate, t.endtime), 'YYYYMMDDHH24MISS')
            )) AS runtime
        FROM tbtco t
        WHERE t.jobname LIKE '8105%'
          AND t.strtdate >= '{start_str}'
          AND t.strtdate < '{end_str}'
        GROUP BY substring(t.jobname, 13, 2)
    """

    try:
        cursor.execute(sql)
        return cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching BRIM rating jobs runtime: %s', e)
        return []


def fetch_jobmon_runtime(cursor, tcodes, month_date):
    """zbc_jobmon runtime per (country, TCODE) for the target month."""
    if not tcodes:
        return []
    month_str = month_date.strftime('%Y%m')
    tcode_list = ",".join(f"'{t}'" for t in tcodes)
    sql = f"""
        SELECT
            country,
            TCODE,
            SUM(avgdur * jobcount) AS runtime
        FROM zbc_jobmon
        WHERE
          LEFT(startts, 6) = '{month_str}'
          AND TCODE IN ({tcode_list})
        GROUP BY country, TCODE
    """
    try:
        cursor.execute(sql)
        return cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching jobmon runtime: %s', e)
        return []


def fetch_sd_invoiced_order_count_per_country(cursor, month_date):
    """
    Count of unique customer purchase orders (VBAK.BSTNK) invoiced in the
    target month, grouped by country.
    """
    month_str = month_date.strftime('%Y%m')
    sql = f"""
        SELECT t.LAND1, COUNT(DISTINCT a.BSTNK) AS order_count
        FROM VBRP v
        JOIN VBRK k ON v.VBELN = k.VBELN
        JOIN T001 t ON k.BUKRS = t.BUKRS
        JOIN VBAK a ON v.AUBEL = a.VBELN
        WHERE LEFT(v.ERDAT, 6) = '{month_str}'
          AND v.AUBEL <> ''
          AND a.BSTNK <> ''
          AND t.LAND1 IS NOT NULL AND t.LAND1 <> ''
        GROUP BY t.LAND1
    """
    try:
        cursor.execute(sql)
        return cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching SD invoiced order count per country: %s', e)
        return []


def fetch_invoiced_order_count_per_country(cursor, month_date):
    """
    Invoiced order count per country from /1FE/0GC004IT<NN> and /1FE/0RB004IT<NN>
    tables for the target month. NN derived from the month using:
      GC: November 2025 = 01  =>  suffix = (year - 2025) * 12 + month - 10
      RB: March 2023    = 01  =>  suffix = (year - 2023) * 12 + month - 2
    """
    year, month = month_date.year, month_date.month
    gc_suffix = (year - 2025) * 12 + month - 10
    rb_suffix = (year - 2023) * 12 + month - 2
    gc_table = f'/1FE/0GC004IT{gc_suffix:02d}'
    rb_table = f'/1FE/0RB004IT{rb_suffix:02d}'

    sql = f"""
        SELECT t.LAND1, SUM(combined.order_count) AS total_orders
        FROM (
            SELECT BUKRS, COUNT(*) AS order_count
            FROM (SELECT DISTINCT BUKRS, ZZ_PO_NUMBER, BILLDOCNO FROM "{gc_table}")
            GROUP BY BUKRS
            UNION ALL
            SELECT BUKRS, COUNT(*) AS order_count
            FROM (SELECT DISTINCT BUKRS, ZZ_PO_NUMBER, BILLDOCNO FROM "{rb_table}")
            GROUP BY BUKRS
        ) combined
        JOIN T001 t ON combined.BUKRS = t.BUKRS
        WHERE t.LAND1 IS NOT NULL AND t.LAND1 <> ''
        GROUP BY t.LAND1
    """

    try:
        logging.info(
            "Fetching invoiced order counts from tables: %s, %s",
            gc_table, rb_table,
        )
        cursor.execute(sql)
        return cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching invoiced order count per country: %s', e)
        return []

# --- Core Monitoring Logic (functional style) ---

class _DryRunGauge:
    """Stand-in for an OTel gauge that prints values instead of exporting them."""

    def __init__(self, name):
        self._name = name

    def set(self, value, attributes=None):
        print(f"[DRY-RUN] {self._name} = {value} attrs={attributes or {}}")


class _DryRunProvider:
    """Stand-in for MeterProvider used in dry-run mode."""

    def force_flush(self, timeout_millis=None):
        print("[DRY-RUN] force_flush() called (no-op)")
        return True

    def shutdown(self):
        print("[DRY-RUN] shutdown() called (no-op)")


def setup_otel(config, dry_run=False):
    """Configure OTEL MeterProvider and create gauges.

    In dry-run mode, no OTLP exporter is created and gauges print values
    to stdout instead of pushing them to OTLP.
    """
    gauge_names = [
        "s4h.o2c.xi.message_processing_count",
        "s4h.o2c.xi.message_processing_time.avg",
        "s4h.o2c.xi.message_processing_time.median",
        "s4h.o2c.brim.avg_rating_time_per_message",
        "s4h.o2c.brim.avg_billing_time_per_order",
        "s4h.o2c.avg_invoicing_time_per_order",
        "s4h.o2c.avg_printing_time_per_order",
        "s4h.o2c.avg_payment_time_per_order",
    ]

    if dry_run:
        logging.info("Dry-run mode: skipping OTLP exporter setup.")
        print("[DRY-RUN] OTLP exporter NOT configured. Metrics will be printed only.")
        gauges = {name: _DryRunGauge(name) for name in gauge_names}
        return _DryRunProvider(), gauges

    resource_attributes = config.get("DH_tags", {})
    logging.debug(resource_attributes)
    resource = Resource.create(resource_attributes)

    exporter = OTLPMetricExporter(
        endpoint=config["otel_exporter"]["endpoint"],
        headers={"Authorization": config["otel_exporter"]["auth"]},
        timeout=10,
    )
    reader = PeriodicExportingMetricReader(
        exporter, export_interval_millis=30000
    )

    provider = MeterProvider(metric_readers=[reader], resource=resource)
    set_meter_provider(provider)
    logging.info("OpenTelemetry MeterProvider configured.")

    meter = get_meter("s4hana_monitoring", "0.0.1")

    gauges = {
        "s4h.o2c.xi.message_processing_count": meter.create_gauge(
            name="s4h.o2c.xi.message_processing_count",
            description="Total number of XI messages in the selected period.",
        ),
        "s4h.o2c.xi.message_processing_time.avg": meter.create_gauge(
            name="s4h.o2c.xi.message_processing_time.avg",
            description="Average XI message processing time in seconds.",
        ),
        "s4h.o2c.xi.message_processing_time.median": meter.create_gauge(
            name="s4h.o2c.xi.message_processing_time.median",
            description="Median XI message processing time in seconds.",
        ),
        "s4h.o2c.brim.avg_rating_time_per_message": meter.create_gauge(
            name="s4h.o2c.brim.avg_rating_time_per_message",
            description="Average Rating time per message in seconds (Rating runtime / message count).",
        ),
        "s4h.o2c.brim.avg_billing_time_per_order": meter.create_gauge(
            name="s4h.o2c.brim.avg_billing_time_per_order",
            description="Average BRIM Billing time per order in seconds (FKKBIX_MA runtime / invoiced order count).",
        ),
        "s4h.o2c.avg_invoicing_time_per_order": meter.create_gauge(
            name="s4h.o2c.avg_invoicing_time_per_order",
            description="Average Invoicing time per order in seconds. flow=brim (FKKINV_MA / BRIM order count) or flow=sd (ZSD_VF06 / unique VBAK BSTNK).",
        ),
        "s4h.o2c.avg_printing_time_per_order": meter.create_gauge(
            name="s4h.o2c.avg_printing_time_per_order",
            description="Average Printing time per order in seconds. flow=brim (FPCOPARA / BRIM order count) or flow=sd (ZSD_VF31F / unique VBAK BSTNK).",
        ),
        "s4h.o2c.avg_payment_time_per_order": meter.create_gauge(
            name="s4h.o2c.avg_payment_time_per_order",
            description="Average Payment time per order in seconds (FPY1 runtime). flow=brim uses BRIM order count; flow=sd uses unique VBAK BSTNK.",
        ),
    }

    logging.info("OpenTelemetry gauges registered for XI performance metrics.")
    return provider, gauges


def connect_db(config):
    """Establish a connection to the HANA database."""
    try:
        conn = dbapi.connect(
            address=config["HANA_DB_cred"]["address"],
            port=config["HANA_DB_cred"]["port"],
            user=config["HANA_DB_cred"]["user"],
            password=config["HANA_DB_cred"]["password"],
            connectTimeout=5000,
        )
        cursor = conn.cursor()
        cursor.execute("SET SCHEMA SAPDAT")
        logging.info("HANA DB connected successfully")
        return conn, cursor
    except (Error, ProgrammingError) as e:
        logging.exception("Cannot connect to HANA DB: %s", e)
        return None, None


_BRIM_INVOICING_TCODE_TO_METRIC = {
    "FKKINV_MA": "s4h.o2c.avg_invoicing_time_per_order",
    "FKKBIX_MA": "s4h.o2c.brim.avg_billing_time_per_order",
    "FPCOPARA": "s4h.o2c.avg_printing_time_per_order",
    "FPY1": "s4h.o2c.avg_payment_time_per_order",
}

_SD_TCODE_TO_METRIC = {
    "ZSD_VF06": "s4h.o2c.avg_invoicing_time_per_order",
    "ZSD_VF31F": "s4h.o2c.avg_printing_time_per_order",
    "FPY1": "s4h.o2c.avg_payment_time_per_order",
}


def _collect_sd_invoicing(cursor, gauges, sid, month=None, runtime_rows=None):
    """Collect SD metrics (Invoicing/Printing/Payment) per country.

    Divides each TCODE runtime by the unique invoiced sales order count
    (BSTNK from VBAK joined via VBRP/VBRK). If ``runtime_rows`` is provided
    it is used directly (already filtered to SD tcodes); otherwise the rows
    are fetched via ``fetch_jobmon_runtime``.
    """
    if runtime_rows is None:
        sd_runtime_rows = fetch_jobmon_runtime(
            cursor, list(_SD_TCODE_TO_METRIC.keys()), month=month
        )
    else:
        sd_runtime_rows = runtime_rows
    logging.info("Fetched %d SD job runtime rows", len(sd_runtime_rows))

    sd_order_rows = fetch_sd_invoiced_order_count_per_country(cursor, month=month)
    logging.info("Fetched %d SD invoiced order count rows", len(sd_order_rows))

    sd_order_count_by_country = {}
    for order_row in sd_order_rows:
        country = order_row[0] or "UNKNOWN"
        order_count = order_row[1] or 0
        sd_order_count_by_country[country] = int(order_count)
        logging.debug("SD invoiced order_count=%s for country=%s", order_count, country)

    for runtime_row in sd_runtime_rows:
        country = runtime_row[0] or "UNKNOWN"
        tcode = runtime_row[1] or "UNKNOWN"
        runtime_seconds = runtime_row[2]

        metric_name = _SD_TCODE_TO_METRIC.get(tcode)
        if not metric_name:
            logging.warning(
                "Unsupported SD TCODE %s for country=%s, skipping",
                tcode,
                country,
            )
            continue

        gauge = gauges.get(metric_name)
        if not gauge:
            logging.error(
                "Gauge %s not registered for country=%s, tcode=%s",
                metric_name,
                country,
                tcode,
            )
            continue

        if runtime_seconds is None or runtime_seconds <= 0:
            logging.warning(
                "Invalid SD runtime for country=%s, tcode=%s: %s",
                country,
                tcode,
                runtime_seconds,
            )
            continue

        order_count = sd_order_count_by_country.get(country, 0)

        if order_count <= 0:
            logging.warning(
                "No SD invoiced order count found for country=%s, skipping avg time calculation for tcode=%s",
                country,
                tcode,
            )
            continue

        avg_time = runtime_seconds / order_count
        attrs = {"country": country, "sid": sid, "flow": "sd"}

        if isinstance(gauge, _DryRunGauge):
            print(
                f"[DRY-RUN] SD inputs country={country} sid={sid} tcode={tcode} "
                f"runtime_seconds={runtime_seconds} order_count={order_count}"
            )

        try:
            gauge.set(float(avg_time), attributes=attrs)
            logging.info(
                "Set metric %s=%.4f for country=%s, sid=%s (tcode=%s, runtime=%s, order_count=%s)",
                metric_name,
                avg_time,
                country,
                sid,
                tcode,
                runtime_seconds,
                order_count,
            )
        except Exception:
            logging.exception(
                "Failed to set gauge %s for country=%s, tcode=%s",
                metric_name,
                country,
                tcode,
            )


def collect_and_set_metrics(cursor, gauges, sid, only="all", month=None):
    """Fetch metrics and push values into gauges.

    ``only`` selects which section(s) to run: ``"all"`` (default) or ``"sd"``
    (just the SD invoicing block). ``month`` (YYYYMM) overrides the
    previous-month window for the SD queries.
    """
    if not cursor:
        logging.error("No database cursor available. Skipping metric collection.")
        return

    if only == "sd":
        logging.info("Collection scoped to SD invoicing only (month=%s).", month or "prev")
        _collect_sd_invoicing(cursor, gauges, sid, month=month)
        return

    # Fetch XI performance metrics
    rows = fetch_xi_performance_metrics(cursor)
    logging.info("Fetched %d rows from database", len(rows))
    
    # Aggregate message counts by country
    message_count_by_country = {}
    
    for row in rows:
        ob_system = row[0] or "UNKNOWN"
        message_count = row[1]
        avg_time = row[2]
        median_time = row[3]

        # Derive country code from OB_SYSTEM name following naming convention
        country = derive_country_from_ob_system(ob_system)
        attrs = {"country": country, "sid": sid}
        logging.debug(
            "Processing metrics for ob_system=%s, mapped_country=%s, sid=%s",
            ob_system,
            country,
            sid,
        )

        # Set XI metrics per country (via mapping)
        gauge = gauges.get("s4h.o2c.xi.message_processing_count")
        if gauge and message_count is not None:
            try:
                gauge.set(float(message_count), attributes=attrs)
                logging.info(
                    "Set metric s4h.o2c.xi.message_processing_count=%s for country=%s, sid=%s (ob_system=%s)",
                    message_count,
                    country,
                    sid,
                    ob_system,
                )
            except Exception:
                logging.exception(
                    "Failed to set gauge s4h.o2c.xi.message_processing_count for country=%s (ob_system=%s)",
                    country,
                    ob_system,
                )

        gauge = gauges.get("s4h.o2c.xi.message_processing_time.avg")
        if gauge and avg_time is not None:
            try:
                gauge.set(float(avg_time), attributes=attrs)
                logging.info(
                    "Set metric s4h.o2c.xi.message_processing_time.avg=%s for country=%s, sid=%s (ob_system=%s)",
                    avg_time,
                    country,
                    sid,
                    ob_system,
                )
            except Exception:
                logging.exception(
                    "Failed to set gauge s4h.o2c.xi.message_processing_time.avg for country=%s (ob_system=%s)",
                    country,
                    ob_system,
                )

        gauge = gauges.get("s4h.o2c.xi.message_processing_time.median")
        if gauge and median_time is not None:
            try:
                gauge.set(float(median_time), attributes=attrs)
                logging.info(
                    "Set metric s4h.o2c.xi.message_processing_time.median=%s for country=%s, sid=%s (ob_system=%s)",
                    median_time,
                    country,
                    sid,
                    ob_system,
                )
            except Exception:
                logging.exception(
                    "Failed to set gauge s4h.o2c.xi.message_processing_time.median for country=%s (ob_system=%s)",
                    country,
                    ob_system,
                )

        # Aggregate message counts by country for BRIM calculation
        if country != "UNKNOWN" and message_count is not None:
            message_count_by_country[country] = message_count_by_country.get(country, 0) + int(message_count)
            logging.debug("Aggregated message_count=%s for country=%s (from ob_system=%s)", 
                         message_count, country, ob_system)

    # Fetch BRIM rating jobs runtime per country
    brim_runtime_rows = fetch_brim_rating_jobs_runtime(cursor)
    logging.info("Fetched %d BRIM rating job runtime rows", len(brim_runtime_rows))
    
    # Calculate and push avg rating time per message per country
    gauge = gauges.get("s4h.o2c.brim.avg_rating_time_per_message")
    if gauge:
        for runtime_row in brim_runtime_rows:
            country = runtime_row[0] or "UNKNOWN"
            runtime_seconds = runtime_row[1]
            
            if runtime_seconds is None or runtime_seconds <= 0:
                logging.warning("Invalid BRIM runtime for country=%s: %s", country, runtime_seconds)
                continue
                
            message_count = message_count_by_country.get(country, 0)
            
            if message_count <= 0:
                logging.warning(
                    "No message count found for country=%s, skipping avg rating time calculation",
                    country
                )
                continue
            
            avg_rating_time = runtime_seconds / message_count
            attrs = {"country": country, "sid": sid}
            
            try:
                gauge.set(float(avg_rating_time), attributes=attrs)
                logging.info(
                    "Set metric s4h.o2c.brim.avg_rating_time_per_message=%.4f for country=%s, sid=%s "
                    "(runtime=%s, message_count=%s)",
                    avg_rating_time,
                    country,
                    sid,
                    runtime_seconds,
                    message_count,
                )
            except Exception:
                logging.exception(
                    "Failed to set gauge s4h.o2c.brim.avg_rating_time_per_message for country=%s",
                    country,
                )

    # Both the job runtime (from zbc_jobmon) and the billed item counts (from the
    # month-specific /1FE/0GC004IT<N> and /1FE/0RB004IT<N> tables) refer to the
    # same previous month (or ``month`` override), so dividing runtime by order
    # count gives a meaningful avg-time-per-order for that period.
    # Fetch BRIM+SD jobmon runtime in a single query (FPY1 is shared).
    all_tcodes = sorted(
        set(_BRIM_INVOICING_TCODE_TO_METRIC) | set(_SD_TCODE_TO_METRIC)
    )
    jobmon_rows = fetch_jobmon_runtime(cursor, all_tcodes, month=month)
    logging.info("Fetched %d jobmon runtime rows for tcodes=%s", len(jobmon_rows), all_tcodes)

    brim_invoicing_runtime_rows = [
        r for r in jobmon_rows if r[1] in _BRIM_INVOICING_TCODE_TO_METRIC
    ]
    sd_runtime_rows = [r for r in jobmon_rows if r[1] in _SD_TCODE_TO_METRIC]

    invoiced_order_rows = fetch_invoiced_order_count_per_country(cursor)
    logging.info("Fetched %d invoiced order count rows", len(invoiced_order_rows))

    # Build a dictionary of invoiced order counts by country
    invoiced_order_count_by_country = {}
    for order_row in invoiced_order_rows:
        country = order_row[0] or "UNKNOWN"
        order_count = order_row[1] or 0
        invoiced_order_count_by_country[country] = int(order_count)
        logging.debug("Invoiced order_count=%s for country=%s", order_count, country)

    tcode_to_metric = _BRIM_INVOICING_TCODE_TO_METRIC
    logging.info("BRIM TCODE to metric mapping: %s", tcode_to_metric)

    for runtime_row in brim_invoicing_runtime_rows:
        country = runtime_row[0] or "UNKNOWN"
        tcode = runtime_row[1] or "UNKNOWN"
        runtime_seconds = runtime_row[2]

        if runtime_seconds is None or runtime_seconds <= 0:
            logging.warning(
                "Invalid BRIM runtime for country=%s, tcode=%s: %s",
                country,
                tcode,
                runtime_seconds,
            )
            continue

        order_count = invoiced_order_count_by_country.get(country, 0)

        if order_count <= 0:
            logging.warning(
                "No invoiced order count found for country=%s, skipping avg time calculation for tcode=%s",
                country,
                tcode,
            )
            continue

        metric_name = tcode_to_metric.get(tcode)
        if not metric_name:
            logging.warning(
                "Unsupported TCODE %s for country=%s, skipping metric calculation",
                tcode,
                country,
            )
            continue

        gauge = gauges.get(metric_name)
        if not gauge:
            logging.error(
                "Gauge %s not found for country=%s, tcode=%s",
                metric_name,
                country,
                tcode,
            )
            continue

        avg_time = runtime_seconds / order_count
        attrs = {"country": country, "sid": sid, "flow": "brim"}

        try:
            gauge.set(float(avg_time), attributes=attrs)
            logging.info(
                "Set metric %s=%.4f for country=%s, sid=%s (tcode=%s, runtime=%s, order_count=%s)",
                metric_name,
                avg_time,
                country,
                sid,
                tcode,
                runtime_seconds,
                order_count,
            )
        except Exception:
            logging.exception(
                "Failed to set gauge %s for country=%s, tcode=%s",
                metric_name,
                country,
                tcode,
            )

    _collect_sd_invoicing(cursor, gauges, sid, month=month, runtime_rows=sd_runtime_rows)

    logging.info(
        "Metric collection complete. Processed %d ob_systems, up to 3 metrics per system, "
        "avg rating time per message for %d countries, avg BRIM invoicing time per order for %d countries.",
        len(rows),
        len(brim_runtime_rows),
        len(brim_invoicing_runtime_rows),
    )


def main(config, dry_run=False, only="all", month=None):
    """Run once: fetch metrics, push to OTLP (or print in dry-run), exit."""
    provider, gauges = setup_otel(config, dry_run=dry_run)
    sid = config["HANA_DB_cred"]["SID"]

    logging.info(
        "S4HANA OTEL one-shot job started (dry_run=%s, only=%s, month=%s).",
        dry_run,
        only,
        month or "prev",
    )

    conn, cursor = connect_db(config)
    if not conn or not cursor:
        raise RuntimeError("Failed to establish HANA DB connection")

    try:
        collect_and_set_metrics(cursor, gauges, sid, only=only, month=month)

        # Ensure metrics are exported before exiting (cron job).
        logging.info("Flushing OpenTelemetry metrics...")
        provider.force_flush(timeout_millis=20000)
        logging.info("Flush complete.")
    finally:
        try:
            conn.close()
        except Exception:
            logging.exception("Failed to close HANA DB connection cleanly.")

    return provider


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="O2C end-to-end performance OTel monitor."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print collected metrics to the console instead of pushing to OTLP.",
    )
    parser.add_argument(
        "--only",
        choices=["all", "sd"],
        default="all",
        help="Limit metric collection to a specific section ('sd' = SD invoicing only).",
    )
    parser.add_argument(
        "--month",
        default=None,
        help="Override target month (YYYYMM) for SD queries. Defaults to previous month.",
    )
    args = parser.parse_args()
    if args.month and not (len(args.month) == 6 and args.month.isdigit()):
        parser.error("--month must be a 6-digit YYYYMM string (e.g. 202602)")

    provider = None
    try:
        config = load_config()
        setup_logging(
            config["LogFile"]["path"]
            + f"/o2c_e2e_{config['SAP_app']['SID']}.log"
        )

        provider = main(config, dry_run=args.dry_run, only=args.only, month=args.month)
    except Exception:
        logging.exception("Failed to start the S4/HANA monitor.")
    finally:
        if provider:
            logging.info("Shutting down OpenTelemetry MeterProvider...")
            provider.shutdown()