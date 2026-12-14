#!/usr/bin/python

# It is a a single standalone monitor, please keep it a pure‑function + small main() style

import argparse
import logging
from logging.handlers import TimedRotatingFileHandler
import time
from datetime import date, datetime, timedelta, timezone
from hdbcli import dbapi
from hdbcli.dbapi import Error, ProgrammingError
import json
import pathlib
import uuid
from google.cloud import bigquery
from google.oauth2 import service_account

class HanaQueryError(RuntimeError):
    """A HANA query failed; the run must not load partial data."""


# --- Config and Logging ---

def load_config():
    path = pathlib.Path(__file__).parent.resolve()
    with open(str(path) + '/config.json', 'r') as f:
        return json.load(f)

def setup_logging(path_log):
    """Sets up rotating file logging."""
    logger = logging.getLogger()
    # Use INFO for production as DEBUG can be very noisy.
    logger.setLevel(logging.INFO)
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

# Maps ob_system tokens that are not a single ISO-2 country to the country
# codes they represent. Used both for regional fan-out (LATAM, CLM map to many)
# and 1:1 renames where SAP uses a different code than the XI ob_system
# (TRNC -> CT for Turkish-Republic-of-Northern-Cyprus, which BRIM job names
# extract as 'CT' from substring(jobname,13,2)).
_REGION_FAN_OUT = {
    "LATAM": ["AR", "BO", "CL", "CR", "DO", "EC", "GT", "HN", "NI",
              "PA", "PE", "PY", "SV", "UY", "VZ"],
    "CLM":   ["KH", "MM", "LA"],
    "TRNC":  ["CT"],
}


def derive_countries_from_ob_system(ob_system: str) -> list:
    """
    Derive a list of country codes from an OB_SYSTEM name.

    Most ob_systems map to a single country via the naming convention:
    - '*_SO_<COUNTRY>_*'      -> [<COUNTRY>]
    - 'GLOVO_<COUNTRY>_*'     -> [<COUNTRY>]
    - anything else           -> ['UNKNOWN']

    Regional integrations (PEYA_SO_LATAM_PRD, BE_SO_CLM_PRD, ...) parse to
    a region token that fans out to every member country via _REGION_FAN_OUT;
    the same XI metrics get attributed to each member.
    """
    if not ob_system:
        return ["UNKNOWN"]

    token = "UNKNOWN"
    if "_SO_" in ob_system:
        after = ob_system.split("_SO_", 1)[1]
        token = after.split("_", 1)[0] or "UNKNOWN"
    elif ob_system.startswith("GLOVO_"):
        after = ob_system.split("GLOVO_", 1)[1]
        token = after.split("_", 1)[0] or "UNKNOWN"

    return _REGION_FAN_OUT.get(token, [token])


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
        n = int(message_count)
        for country in derive_countries_from_ob_system(ob_system):
            bucket = accum.setdefault(country, {
                "message_count": 0,
                "_avg_num": 0.0,
                "_avg_den": 0,
                "_median_num": 0.0,
                "_median_den": 0,
            })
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


def fetch_xi_performance_metrics(cursor, day_date):
    """
    Avg and Median processing time (in seconds) for OB_SYSTEMs matching
    '*_ORDERS_*' or '*_SO_*', over messages with EXETIMEST on ``day_date``.

    XI message tables (SXMSPMAST / SXMSPEMAS) have a short retention window in
    SAP (typically days, not weeks). Querying a full month returns empty for
    most periods, so we sample a single day's traffic and treat it as the
    representative figure for the reporting month.
    """
    next_day = day_date + timedelta(days=1)
    start_str = day_date.strftime('%Y%m%d') + '000000'
    end_str = next_day.strftime('%Y%m%d') + '000000'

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
        raise HanaQueryError('Error fetching XI performance metrics') from e


def fetch_brim_rating_jobs_runtime(cursor, day_date):
    """BRIM Rating jobs runtime per country for jobs that started on ``day_date``.

    The '8105%' rating jobs are pruned from tbtco quickly (only the current
    month's worth of rows exists), so a full-month query returns empty for
    any prior month. We sample a single day instead and pair it with that
    same day's XI message count as the per-message denominator.
    """
    next_day = day_date + timedelta(days=1)
    start_str = day_date.strftime('%Y%m%d')
    end_str = next_day.strftime('%Y%m%d')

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
        raise HanaQueryError('Error fetching BRIM rating jobs runtime') from e


# zbc_jobmon uses the ISO code VE for Venezuela payment jobs, while the SD and
# XI side use VZ. Map to the canonical code before joining with order counts.
_JOBMON_COUNTRY_ALIASES = {"VE": "VZ"}


# Jobs in zbc_jobmon without a country (about 10% of the job-seconds, Nov 2026) carry
# the selection variant as the third word of EXTRUNID ('COPR 20261104 VPTR00').
# Confirmed by the user on 2026-12-14 (OPEN_ITEMS #8); other variants stay unattributed.
_VARIANT_COUNTRY = {
    "VPTR00": "TR", "YTW002": "TW", "VPGR0": "GR", "YHK002": "HK",
    "VPES": "ES", "VP_PT": "PT", "I_ICCY": "CY", "PSP_CZ": "CZ",
}
_VARIANT_COUNTRY_PREFIXES = (("PGOW", "PH"),)


def country_for_variant(variant):
    """Country of a selection variant, or '' when the variant is not mapped."""
    variant = (variant or "").strip()
    if variant in _VARIANT_COUNTRY:
        return _VARIANT_COUNTRY[variant]
    for prefix, country in _VARIANT_COUNTRY_PREFIXES:
        if variant.startswith(prefix):
            return country
    return ""


def attribute_empty_countries(rows):
    """(country, tcode, variant, value) rows -> (country, tcode, value) rows.

    Rows with an empty country get the country of their variant when it is mapped.
    """
    out = []
    for country, tcode, variant, value in rows:
        if not country:
            country = country_for_variant(variant)
        out.append((country, tcode, value))
    return out


def normalize_jobmon_countries(rows):
    """Apply _JOBMON_COUNTRY_ALIASES to (country, tcode, runtime) rows and merge duplicates."""
    merged = {}
    for country, tcode, runtime in rows:
        country = _JOBMON_COUNTRY_ALIASES.get(country, country)
        if runtime is None:
            merged.setdefault((country, tcode), None)
            continue
        merged[(country, tcode)] = (merged.get((country, tcode)) or 0) + runtime
    return [(c, t, r) for (c, t), r in merged.items()]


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
            SUBSTR_AFTER(SUBSTR_AFTER(EXTRUNID, ' '), ' ') AS variant,
            SUM(avgdur * jobcount) AS runtime
        FROM zbc_jobmon
        WHERE
          LEFT(startts, 6) = '{month_str}'
          AND TCODE IN ({tcode_list})
        GROUP BY country, TCODE, SUBSTR_AFTER(SUBSTR_AFTER(EXTRUNID, ' '), ' ')
    """
    try:
        cursor.execute(sql)
        return normalize_jobmon_countries(attribute_empty_countries(cursor.fetchall()))
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching jobmon runtime: %s', e)
        raise HanaQueryError('Error fetching jobmon runtime') from e


def fetch_jobmon_coverage(cursor, mapped_tcodes, month_date):
    """Job-seconds in zbc_jobmon per country, split into mapped and unmapped tcodes.

    Returns [(country, mapped_seconds, unmapped_seconds)]. An empty country is
    returned as '' (jobs that cannot be attributed to a market).
    """
    month_str = month_date.strftime('%Y%m')
    tcode_list = ",".join(f"'{t}'" for t in sorted(mapped_tcodes))
    sql = f"""
        SELECT
            country,
            SUBSTR_AFTER(SUBSTR_AFTER(EXTRUNID, ' '), ' ') AS variant,
            SUM(CASE WHEN TCODE IN ({tcode_list}) THEN avgdur * jobcount ELSE 0 END),
            SUM(CASE WHEN TCODE IN ({tcode_list}) THEN 0 ELSE avgdur * jobcount END)
        FROM zbc_jobmon
        WHERE LEFT(startts, 6) = '{month_str}'
        GROUP BY country, SUBSTR_AFTER(SUBSTR_AFTER(EXTRUNID, ' '), ' ')
    """
    try:
        cursor.execute(sql)
        rows = cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching jobmon coverage: %s', e)
        raise HanaQueryError('Error fetching jobmon coverage') from e
    merged = {}
    for country, variant, mapped, unmapped in rows:
        country = country or country_for_variant(variant)
        country = _JOBMON_COUNTRY_ALIASES.get(country or "", country or "")
        m, u = merged.get(country, (0.0, 0.0))
        merged[country] = (m + float(mapped or 0), u + float(unmapped or 0))
    return [(c, m, u) for c, (m, u) in sorted(merged.items())]


def write_coverage_rows(writer, sid, month_date, load_id, coverage_rows):
    """Coverage KPI rows (flow 'coverage'), see OPEN_ITEMS #8.

    Per country: stage 'jobmon_coverage' with avg_seconds = mapped / (mapped +
    unmapped) job-seconds (0..1) and runtime_seconds = unmapped seconds.
    Jobs without country: stage 'jobmon_unattributed' with their job-seconds.
    """
    for country, mapped, unmapped in coverage_rows:
        total = mapped + unmapped
        if total <= 0:
            continue
        if not country:
            writer.add_row(
                month=month_date, country="UNATTRIBUTED", sid=sid, flow="coverage",
                stage_code="jobmon_unattributed", avg_seconds=None,
                order_count=None, runtime_seconds=total, load_id=load_id,
            )
            continue
        writer.add_row(
            month=month_date, country=country, sid=sid, flow="coverage",
            stage_code="jobmon_coverage", avg_seconds=mapped / total,
            order_count=None, runtime_seconds=unmapped, load_id=load_id,
        )


def fetch_sd_invoiced_order_count_per_country(cursor, month_date):
    """
    Count of unique customer purchase orders (VBAK.BSTNK) invoiced in the
    target month, per country (T001-LAND1). A PO number used in several
    company codes of one country is counted once, the same order definition
    as the BRIM flow.

    Runs one query per country (all company codes of the country in one
    IN list). The single all-country query (4-way join with COUNT DISTINCT
    BSTNK over a whole month of VBRP) overflows the HANA statement memory
    limit on busy months; per-country queries keep the footprint bounded
    (checked on DP1, Nov 2026, AR).
    """
    next_month = _first_of_next_month(month_date)
    start_str = month_date.strftime('%Y%m%d')
    end_str = next_month.strftime('%Y%m%d')

    try:
        cursor.execute(
            "SELECT BUKRS, LAND1 FROM T001 WHERE LAND1 IS NOT NULL AND LAND1 <> ''"
        )
        bukrs_rows = cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching T001 BUKRS list: %s', e)
        raise HanaQueryError('Error fetching T001 BUKRS list') from e

    bukrs_by_country = {}
    for bukrs, land1 in bukrs_rows:
        bukrs_by_country.setdefault(land1, []).append(bukrs)

    per_country = {}
    failed_countries = []
    for land1, bukrs_list in sorted(bukrs_by_country.items()):
        in_list = ", ".join(f"'{b}'" for b in sorted(bukrs_list))
        sql = f"""
            SELECT COUNT(DISTINCT a.BSTNK)
            FROM VBRK k
            JOIN VBRP v ON k.VBELN = v.VBELN
            JOIN VBAK a ON v.AUBEL = a.VBELN
            WHERE k.BUKRS IN ({in_list})
              AND v.ERDAT >= '{start_str}'
              AND v.ERDAT < '{end_str}'
              AND v.AUBEL <> ''
              AND a.BSTNK <> ''
        """
        try:
            cursor.execute(sql)
            row = cursor.fetchone()
        except (Error, ProgrammingError):
            logging.exception('Error fetching SD count for LAND1=%s', land1)
            failed_countries.append(land1)
            continue
        count = int(row[0]) if row and row[0] else 0
        if count > 0:
            per_country[land1] = count
            logging.debug("SD count LAND1=%s count=%d", land1, count)

    if failed_countries:
        raise HanaQueryError(
            f"SD count failed for {len(failed_countries)} country(ies): {failed_countries}"
        )
    return sorted(per_country.items())


def _brim_table_month_range(cursor, table):
    """Return (min, max) BILLCRDATE of a BRIM billing table, or None if the
    table does not exist or is empty."""
    try:
        cursor.execute(
            f'SELECT MIN(BILLCRDATE), MAX(BILLCRDATE) FROM "{table}" '
            "WHERE BILLCRDATE <> '' AND BILLCRDATE <> '00000000'"
        )
        row = cursor.fetchone()
    except (Error, ProgrammingError):
        logging.info("BRIM table %s not readable, skipping", table)
        return None
    if not row or not row[0]:
        return None
    return row[0], row[1]


def fetch_invoiced_order_count_per_country(cursor, month_date):
    """
    Unique customer orders invoiced in the target month per country (BRIM):
    COUNT(DISTINCT ZZ_PO_NUMBER) per T001-LAND1 over the union of the
    /1FE/0GC004IT<NN> and /1FE/0RB004IT<NN> tables, filtered on the billing
    creation date BILLCRDATE. Same order definition as the SD flow.

    Table suffix (monthly tables):
      GC: November 2025 = 01  =>  suffix = (year - 2025) * 12 + month - 10
      RB: March 2023    = 01  =>  suffix = (year - 2023) * 12 + month - 2
    The table of the formula suffix and both neighbours are inspected; only
    tables whose BILLCRDATE range overlaps the month are read. If the formula
    table of GC or RB does not cover the month, the formula is out of sync
    with the data and the run fails instead of loading another month.
    """
    year, month = month_date.year, month_date.month
    start_str = month_date.strftime('%Y%m%d')
    end_str = _first_of_next_month(month_date).strftime('%Y%m%d')

    formulas = {
        'GC': (year - 2025) * 12 + month - 10,
        'RB': (year - 2023) * 12 + month - 2,
    }
    tables = []
    for kind, suffix in formulas.items():
        covered = False
        for candidate in (suffix - 1, suffix, suffix + 1):
            if candidate < 1:
                continue
            table = f'/1FE/0{kind}004IT{candidate:02d}'
            rng = _brim_table_month_range(cursor, table)
            if rng is None:
                continue
            lo, hi = rng
            if lo < end_str and hi >= start_str:
                tables.append(table)
                covered = covered or candidate == suffix
        if not covered:
            raise HanaQueryError(
                f"BRIM {kind} table /1FE/0{kind}004IT{suffix:02d} does not "
                f"cover {start_str[:6]}: check the suffix formula"
            )

    union = "\n            UNION ALL\n            ".join(
        f"SELECT BUKRS, ZZ_PO_NUMBER FROM \"{t}\" "
        f"WHERE BILLCRDATE >= '{start_str}' AND BILLCRDATE < '{end_str}'"
        for t in tables
    )
    sql = f"""
        SELECT t.LAND1, COUNT(DISTINCT u.ZZ_PO_NUMBER) AS total_orders
        FROM (
            {union}
        ) u
        JOIN T001 t ON u.BUKRS = t.BUKRS
        WHERE t.LAND1 IS NOT NULL AND t.LAND1 <> ''
          AND u.ZZ_PO_NUMBER <> ''
        GROUP BY t.LAND1
    """

    try:
        logging.info("Fetching invoiced order counts from tables: %s", tables)
        cursor.execute(sql)
        return cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching invoiced order count per country: %s', e)
        raise HanaQueryError('Error fetching invoiced order count per country') from e

# --- Core Monitoring Logic (functional style) ---

def setup_bigquery(config, dry_run=False):
    """Create a writer (real or dry-run).

    Schema (dataset, tables, views) is managed outside this script. In dry-run
    mode no GCP credentials are read and no GCP calls are made.
    """
    if dry_run:
        logging.info("Dry-run mode: BigQuery writer is a stdout printer.")
        print("[DRY-RUN] BigQuery client NOT initialized.")
        return _DryRunWriter()

    bq_cfg = config["bigquery"]
    cred_path = pathlib.Path(__file__).parent.resolve() / bq_cfg["credentials_file"]
    creds = service_account.Credentials.from_service_account_file(str(cred_path))
    client = bigquery.Client(project=bq_cfg["project_id"], credentials=creds)
    return BQWriter(client, bq_cfg["project_id"], bq_cfg["dataset_id"])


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


_BRIM_INVOICING_TCODE_TO_STAGE = {
    "FKKINV_MA": "invoicing",
    "FKKBIX_MA": "billing",
    "FPCOPARA":  "printing",
    "FPY1":      "payment",
}

_SD_TCODE_TO_STAGE = {
    "ZSD_VF06":  "invoicing",
    "ZSD_VF31F": "printing",
    "FPY1":      "payment",
}


def _index_by_country(rows):
    """Convert [(country, count), ...] -> {country: int_count}."""
    return {(r[0] or "UNKNOWN"): int(r[1] or 0) for r in rows}


def _write_flow_rows(writer, sid, month_date, load_id,
                      runtime_rows, order_count_by_country,
                      tcode_to_stage, flow):
    """For each (country, tcode, runtime) row, write one BQ row per known stage."""
    for country, tcode, runtime in runtime_rows:
        country = country or "UNKNOWN"
        if runtime is None or runtime <= 0:
            logging.warning(
                "Invalid %s runtime country=%s tcode=%s: %s",
                flow, country, tcode, runtime,
            )
            continue
        stage = tcode_to_stage.get(tcode)
        if not stage:
            logging.warning(
                "Unsupported %s TCODE %s for country=%s; skip",
                flow, tcode, country,
            )
            continue
        order_count = order_count_by_country.get(country, 0)
        if order_count <= 0:
            logging.warning(
                "No %s order count for country=%s; skip tcode=%s",
                flow, country, tcode,
            )
            continue
        avg = runtime / order_count
        writer.add_row(
            month=month_date, country=country, sid=sid, flow=flow,
            stage_code=stage, avg_seconds=avg,
            order_count=order_count, runtime_seconds=runtime,
            load_id=load_id,
        )
        logging.info(
            "Wrote %s row country=%s stage=%s avg=%.4f (runtime=%s, orders=%s)",
            flow, country, stage, avg, runtime, order_count,
        )


def _collect_sd(cursor, writer, sid, month_date, load_id, runtime_rows=None):
    """SD-only collection: invoicing, printing, payment."""
    if runtime_rows is None:
        runtime_rows = fetch_jobmon_runtime(
            cursor, list(_SD_TCODE_TO_STAGE.keys()), month_date,
        )
    logging.info("Fetched %d SD job runtime rows", len(runtime_rows))
    sd_orders = _index_by_country(
        fetch_sd_invoiced_order_count_per_country(cursor, month_date)
    )
    logging.info("Fetched %d SD invoiced-order country rows", len(sd_orders))
    _write_flow_rows(
        writer, sid, month_date, load_id,
        runtime_rows, sd_orders, _SD_TCODE_TO_STAGE, flow="sd",
    )


def aggregate_window_samples(sample_rows):
    """Combine window samples of one month into XI and rating figures per country.

    sample_rows: dicts with country, flow, runtime_seconds, message_count.
    Returns (xi, rating):
      xi:     country -> {'message_count', 'xi_avg_seconds', 'xi_median_seconds'}
              with xi_avg_seconds = sum(seconds) / sum(messages) over all samples.
      rating: country -> (runtime_seconds, message_count), summed over the
              samples that have a positive XI message count.
    """
    xi_acc, rating_acc = {}, {}
    for r in sample_rows:
        n = r.get("message_count")
        sec = r.get("runtime_seconds")
        if not n or n <= 0 or sec is None:
            continue
        target = xi_acc if r["flow"] == "xi" else rating_acc if r["flow"] == "brim" else None
        if target is None:
            continue
        b = target.setdefault(r["country"], [0.0, 0])
        b[0] += float(sec)
        b[1] += int(n)
    xi = {
        c: {"message_count": n, "xi_avg_seconds": sec / n, "xi_median_seconds": None}
        for c, (sec, n) in xi_acc.items()
    }
    rating = {c: (sec, n) for c, (sec, n) in rating_acc.items()}
    return xi, rating


def fetch_month_samples(config, month_date, sid):
    """Read the window samples of ``month_date`` from BigQuery (list of dicts)."""
    bq_cfg = config["bigquery"]
    cred_path = pathlib.Path(__file__).parent.resolve() / bq_cfg["credentials_file"]
    creds = service_account.Credentials.from_service_account_file(str(cred_path))
    client = bigquery.Client(project=bq_cfg["project_id"], credentials=creds)
    table = f"{bq_cfg['project_id']}.{bq_cfg['dataset_id']}.o2c_window_samples"
    job = client.query(
        f"""
        SELECT country, flow, stage_code, runtime_seconds, message_count, sample_date, sample_window
        FROM `{table}`
        WHERE sid = @sid AND sample_date >= @start AND sample_date < @end
          AND load_id IN (
            SELECT ARRAY_AGG(load_id ORDER BY load_ts DESC LIMIT 1)[OFFSET(0)]
            FROM `{table}`
            WHERE sid = @sid AND sample_date >= @start AND sample_date < @end
            GROUP BY sample_date, sample_window)
        """,
        job_config=bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("sid", "STRING", sid),
            bigquery.ScalarQueryParameter("start", "DATE", month_date),
            bigquery.ScalarQueryParameter("end", "DATE", _first_of_next_month(month_date)),
        ]),
    )
    return [dict(r) for r in job.result()]


def collect_rows(cursor, writer, sid, month_date, load_id, only="all", samples=None):
    """Fetch metrics from HANA and append rows to the writer."""
    if not cursor:
        raise HanaQueryError("No database cursor available.")

    if only == "sd":
        logging.info("Collection scoped to SD invoicing only (month=%s).", month_date.isoformat())
        _collect_sd(cursor, writer, sid, month_date, load_id)
        return

    if only != "jobs":
        # XI and BRIM rating. Preferred source: the window samples of the month
        # (o2c_window_samples). Without samples (months before the sampler existed,
        # dry-run) fall back to yesterday's full-day sample, as before.
        if samples:
            xi_per_country, rating_by_country = aggregate_window_samples(samples)
            logging.info("XI/rating from %d window sample rows (%d XI countries, %d rating countries)",
                         len(samples), len(xi_per_country), len(rating_by_country))
            rating_items = [(c, rt, n) for c, (rt, n) in rating_by_country.items()]
        else:
            logging.warning("No window samples for %s; using single-day XI/rating sample.",
                            month_date.isoformat())
            xi_day = date.today() - timedelta(days=1)
            xi_raw = fetch_xi_performance_metrics(cursor, xi_day)
            logging.info("Fetched %d XI rows for day=%s", len(xi_raw), xi_day.isoformat())
            xi_per_country = aggregate_xi_per_country(xi_raw)
            rating_rows = fetch_brim_rating_jobs_runtime(cursor, xi_day)
            logging.info("Fetched %d BRIM rating runtime rows for day=%s",
                         len(rating_rows), xi_day.isoformat())
            rating_items = []
            for country, runtime in rating_rows:
                country = country or "UNKNOWN"
                if runtime is None or runtime <= 0:
                    logging.warning("Invalid rating runtime country=%s: %s", country, runtime)
                    continue
                rating_items.append((country, runtime,
                                     xi_per_country.get(country, {}).get("message_count", 0)))

        for country, agg in xi_per_country.items():
            if agg["xi_avg_seconds"] is not None:
                writer.add_row(
                    month=month_date, country=country, sid=sid, flow="xi",
                    stage_code="xi_avg", avg_seconds=agg["xi_avg_seconds"],
                    order_count=agg["message_count"], runtime_seconds=None,
                    load_id=load_id,
                )
            if agg["xi_median_seconds"] is not None:
                writer.add_row(
                    month=month_date, country=country, sid=sid, flow="xi",
                    stage_code="xi_median", avg_seconds=agg["xi_median_seconds"],
                    order_count=agg["message_count"], runtime_seconds=None,
                    load_id=load_id,
                )

        # BRIM rating: country runtime / country XI message count.
        for country, runtime, msg_count in rating_items:
            if not msg_count or msg_count <= 0:
                logging.warning("No XI msg count for country=%s; skip rating", country)
                continue
            writer.add_row(
                month=month_date, country=country, sid=sid, flow="brim",
                stage_code="rating", avg_seconds=runtime / msg_count,
                order_count=msg_count, runtime_seconds=runtime,
                load_id=load_id,
            )

    # BRIM invoicing + SD: single jobmon query, split by tcode.
    all_tcodes = sorted(
        set(_BRIM_INVOICING_TCODE_TO_STAGE) | set(_SD_TCODE_TO_STAGE)
    )
    jobmon_rows = fetch_jobmon_runtime(cursor, all_tcodes, month_date)
    logging.info("Fetched %d jobmon rows for tcodes=%s", len(jobmon_rows), all_tcodes)

    brim_inv_rows = [r for r in jobmon_rows if r[1] in _BRIM_INVOICING_TCODE_TO_STAGE]
    sd_rows       = [r for r in jobmon_rows if r[1] in _SD_TCODE_TO_STAGE]

    brim_orders = _index_by_country(
        fetch_invoiced_order_count_per_country(cursor, month_date)
    )
    logging.info("Fetched %d BRIM invoiced-order country rows", len(brim_orders))
    _write_flow_rows(
        writer, sid, month_date, load_id,
        brim_inv_rows, brim_orders, _BRIM_INVOICING_TCODE_TO_STAGE, flow="brim",
    )

    _collect_sd(cursor, writer, sid, month_date, load_id, runtime_rows=sd_rows)

    coverage_rows = fetch_jobmon_coverage(cursor, all_tcodes, month_date)
    write_coverage_rows(writer, sid, month_date, load_id, coverage_rows)
    logging.info("Wrote jobmon coverage for %d countries", len(coverage_rows))

    logging.info("collect_rows complete.")


# --- Window sampling (XI + BRIM rating) ---
# SXMSPMAST keeps only ~4 days and the 8105* jobs in TBTCO ~2 weeks, so XI and
# rating cannot be queried for a full month afterwards. Instead two fixed
# 2-hour windows (peak hours for LATAM and APAC, agreed 2026-12-14) are loaded
# on two days a week and stored as raw sums in o2c_window_samples.
SAMPLE_WINDOWS = (
    ("00-02", "000000", "020000"),
    ("10-12", "100000", "120000"),
)


def fetch_xi_window_sums(cursor, day_date, start_hms, end_hms):
    """XI message count and total processing seconds per ob_system in one window.

    Only SUM and COUNT are used (no MEDIAN) to keep the load on HANA low.
    """
    day = day_date.strftime('%Y%m%d')
    sql = f"""
        SELECT
            i.ob_system,
            COUNT(*) AS message_count,
            SUM(
                nano100_BETWEEN(
                    TO_TIMESTAMP(TO_NVARCHAR(h.INITTIMEST, '00000000000000.0000000'), 'YYYYMMDDHH24MISS.FF7'),
                    TO_TIMESTAMP(TO_NVARCHAR(h.EXETIMEST, '00000000000000.0000000'), 'YYYYMMDDHH24MISS.FF7')
                ) / 10000000.0
            ) AS total_seconds
        FROM SXMSPMAST h
        LEFT JOIN SXMSPEMAS i ON h.MSGGUID = i.MSGGUID
        WHERE
            h.EXETIMEST >= '{day}{start_hms}'
            AND h.EXETIMEST < '{day}{end_hms}'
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
        logging.exception('Error fetching XI window sums: %s', e)
        raise HanaQueryError('Error fetching XI window sums') from e


def aggregate_xi_sums_per_country(rows):
    """rows: (ob_system, message_count, total_seconds) -> {country: {'message_count', 'total_seconds'}}.

    Regional ob_systems are copied to every member country (decision 2026-12-14,
    OPEN_ITEMS #3 option c). Rows with no count or no seconds are skipped.
    """
    out = {}
    for ob_system, message_count, total_seconds in rows:
        if not message_count or message_count <= 0 or total_seconds is None:
            continue
        for country in derive_countries_from_ob_system(ob_system):
            bucket = out.setdefault(country, {"message_count": 0, "total_seconds": 0.0})
            bucket["message_count"] += int(message_count)
            bucket["total_seconds"] += float(total_seconds)
    return out


def fetch_rating_window_runtime(cursor, day_date, start_hms, end_hms):
    """Total runtime (s) of 8105* rating jobs per country that started in the window."""
    day = day_date.strftime('%Y%m%d')
    sql = f"""
        SELECT
            substring(t.jobname, 13, 2) AS country,
            SUM(seconds_between(
                to_timestamp(CONCAT(t.strtdate, t.strttime), 'YYYYMMDDHH24MISS'),
                to_timestamp(CONCAT(t.enddate, t.endtime), 'YYYYMMDDHH24MISS')
            )) AS runtime
        FROM tbtco t
        WHERE t.jobname LIKE '8105%'
          AND t.strtdate = '{day}'
          AND t.strttime >= '{start_hms}'
          AND t.strttime < '{end_hms}'
        GROUP BY substring(t.jobname, 13, 2)
    """
    try:
        cursor.execute(sql)
        return cursor.fetchall()
    except (Error, ProgrammingError) as e:
        logging.exception('Error fetching rating window runtime: %s', e)
        raise HanaQueryError('Error fetching rating window runtime') from e


def collect_window_samples(cursor, writer, sid, day_date, load_id):
    """Fetch XI and rating sums for every sample window and add them to the writer."""
    if not cursor:
        raise HanaQueryError("No database cursor available.")
    for window, start_hms, end_hms in SAMPLE_WINDOWS:
        xi_raw = fetch_xi_window_sums(cursor, day_date, start_hms, end_hms)
        xi = aggregate_xi_sums_per_country(xi_raw)
        logging.info("Window %s %s: %d XI ob_system rows, %d countries",
                     day_date.isoformat(), window, len(xi_raw), len(xi))
        for country, agg in xi.items():
            writer.add_sample(
                sample_date=day_date, sample_window=window, country=country, sid=sid,
                flow="xi", stage_code="xi_avg",
                runtime_seconds=agg["total_seconds"],
                message_count=agg["message_count"], load_id=load_id,
            )
        rating_rows = fetch_rating_window_runtime(cursor, day_date, start_hms, end_hms)
        logging.info("Window %s %s: %d rating rows", day_date.isoformat(), window, len(rating_rows))
        for country, runtime in rating_rows:
            if runtime is None or runtime <= 0:
                logging.warning("Invalid rating runtime country=%s: %s", country, runtime)
                continue
            writer.add_sample(
                sample_date=day_date, sample_window=window, country=country or "UNKNOWN",
                sid=sid, flow="brim", stage_code="rating",
                runtime_seconds=runtime,
                message_count=xi.get(country, {}).get("message_count"),
                load_id=load_id,
            )


class SampleWriter:
    """Buffers rows for a streaming insert into o2c_window_samples."""

    def __init__(self, client, project_id, dataset_id):
        self._client = client
        self._table_id = f"{project_id}.{dataset_id}.o2c_window_samples"
        self._rows = []

    def add_sample(self, *, sample_date, sample_window, country, sid, flow, stage_code,
                   runtime_seconds, message_count, load_id):
        self._rows.append({
            "sample_date": sample_date.isoformat(),
            "sample_window": sample_window,
            "country": country,
            "sid": sid,
            "flow": flow,
            "stage_code": stage_code,
            "runtime_seconds": float(runtime_seconds),
            "message_count": int(message_count) if message_count is not None else None,
            "load_id": load_id,
            "load_ts": datetime.now(timezone.utc).isoformat(),
        })

    def flush(self):
        if not self._rows:
            raise RuntimeError("No window samples collected; nothing to insert.")
        errors = self._client.insert_rows_json(self._table_id, self._rows)
        if errors:
            logging.error("BigQuery insert errors: %s", errors)
            raise RuntimeError(f"BigQuery insert failed: {errors}")
        logging.info("Inserted %d rows into %s", len(self._rows), self._table_id)
        self._rows.clear()


class _DryRunSampleWriter:
    def __init__(self):
        self._count = 0

    def add_sample(self, **kw):
        self._count += 1
        print("[DRY-RUN] INSERT o2c_window_samples VALUES(" +
              ", ".join(f"{k}={v}" for k, v in kw.items()) + ")")

    def flush(self):
        print(f"[DRY-RUN] flush() called: {self._count} sample rows would be inserted")
        if self._count == 0:
            raise RuntimeError("No window samples collected; nothing to insert.")


def resolve_sample_day(arg):
    """YYYYMMDD string -> date; None -> yesterday."""
    if arg is None:
        return date.today() - timedelta(days=1)
    if len(arg) != 8 or not arg.isdigit():
        raise ValueError(f"day must be a YYYYMMDD string, got: {arg!r}")
    return date(int(arg[:4]), int(arg[4:6]), int(arg[6:]))


def main_samples(config, dry_run=False, day_arg=None):
    """Load the XI/rating window samples of one day."""
    sid = config["HANA_DB_cred"]["SID"]
    day_date = resolve_sample_day(day_arg)
    load_id = uuid.uuid4().hex
    if dry_run:
        print("[DRY-RUN] BigQuery client NOT initialized.")
        writer = _DryRunSampleWriter()
    else:
        bq_cfg = config["bigquery"]
        cred_path = pathlib.Path(__file__).parent.resolve() / bq_cfg["credentials_file"]
        creds = service_account.Credentials.from_service_account_file(str(cred_path))
        client = bigquery.Client(project=bq_cfg["project_id"], credentials=creds)
        writer = SampleWriter(client, bq_cfg["project_id"], bq_cfg["dataset_id"])

    logging.info("Window sampling started (dry_run=%s, day=%s, load_id=%s).",
                 dry_run, day_date.isoformat(), load_id)
    conn, cursor = connect_db(config)
    if not conn or not cursor:
        raise RuntimeError("Failed to establish HANA DB connection")
    try:
        collect_window_samples(cursor, writer, sid, day_date, load_id)
        writer.flush()
        logging.info("Done. load_id=%s", load_id)
    finally:
        try:
            conn.close()
        except Exception:
            logging.exception("Failed to close HANA DB connection cleanly.")


# --- Run check (OPEN_ITEMS #16, #17) ---

def _brim_table_names(month_date):
    year, month = month_date.year, month_date.month
    gc = (year - 2025) * 12 + month - 10
    rb = (year - 2023) * 12 + month - 2
    return [f'/1FE/0GC004IT{gc:02d}', f'/1FE/0RB004IT{rb:02d}']


def check_grants(cursor, month_date):
    """Return a list of problems with the BRIM monthly tables of ``month_date``.

    A table that does not exist yet is fine (not created before month end);
    an existing table without SELECT privilege (HANA error 258) is a problem.
    """
    problems = []
    for table in _brim_table_names(month_date):
        try:
            cursor.execute(f'SELECT 1 FROM "{table}" LIMIT 1')
            cursor.fetchall()
        except (Error, ProgrammingError) as e:
            code = e.args[0] if e.args else None
            if code == 258:
                problems.append(f"no SELECT privilege on {table}")
            elif code == 259:
                logging.info("Check: %s does not exist yet", table)
            else:
                problems.append(f"cannot read {table}: {e}")
    return problems


def check_monthly_load(config, month_date, sid):
    """Return problems with the BigQuery load of ``month_date`` (empty list = ok).

    Expects rows of the flows brim, sd and xi in the latest snapshot per stage.
    """
    bq_cfg = config["bigquery"]
    cred_path = pathlib.Path(__file__).parent.resolve() / bq_cfg["credentials_file"]
    creds = service_account.Credentials.from_service_account_file(str(cred_path))
    client = bigquery.Client(project=bq_cfg["project_id"], credentials=creds)
    table = f"{bq_cfg['project_id']}.{bq_cfg['dataset_id']}.o2c_metric_snapshots"
    job = client.query(
        f"SELECT flow, COUNT(*) AS n FROM `{table}` "
        "WHERE month = @m AND sid = @sid GROUP BY flow",
        job_config=bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("m", "DATE", month_date),
            bigquery.ScalarQueryParameter("sid", "STRING", sid),
        ]),
    )
    counts = {r["flow"]: r["n"] for r in job.result()}
    return [
        f"no {flow} rows in BigQuery for {month_date.strftime('%Y%m')}"
        for flow in ("brim", "sd", "xi") if not counts.get(flow)
    ]


def main_check(config, month_arg=None):
    """Check the monthly load and the grants; raise (non-zero exit) on any problem."""
    sid = config["HANA_DB_cred"]["SID"]
    month_date = resolve_month(month_arg)
    problems = check_monthly_load(config, month_date, sid)
    conn, cursor = connect_db(config)
    if not conn or not cursor:
        problems.append("cannot connect to HANA for the grant check")
    else:
        try:
            for m in (month_date, _first_of_next_month(month_date),
                      _first_of_next_month(_first_of_next_month(month_date))):
                problems.extend(check_grants(cursor, m))
        finally:
            try:
                conn.close()
            except Exception:
                logging.exception("Failed to close HANA DB connection cleanly.")
    if problems:
        for p in problems:
            logging.error("CHECK FAILED: %s", p)
        raise RuntimeError("O2C check failed: " + "; ".join(problems))
    logging.info("Check ok for %s", month_date.strftime('%Y%m'))
    print(f"OK {month_date.strftime('%Y%m')}")


def main(config, dry_run=False, only="all", month_arg=None):
    """Run once: fetch from HANA, write to BigQuery (or stdout in dry-run)."""
    writer = setup_bigquery(config, dry_run=dry_run)
    sid = config["HANA_DB_cred"]["SID"]
    month_date = resolve_month(month_arg)
    load_id = uuid.uuid4().hex

    logging.info(
        "O2C BigQuery loader started (dry_run=%s, only=%s, month=%s, load_id=%s).",
        dry_run, only, month_date.isoformat(), load_id,
    )

    conn, cursor = connect_db(config)
    if not conn or not cursor:
        raise RuntimeError("Failed to establish HANA DB connection")

    try:
        samples = None if dry_run else fetch_month_samples(config, month_date, sid)
        collect_rows(cursor, writer, sid, month_date, load_id, only=only, samples=samples)
        writer.flush()
        logging.info("Done. load_id=%s", load_id)
    finally:
        try:
            conn.close()
        except Exception:
            logging.exception("Failed to close HANA DB connection cleanly.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="O2C end-to-end performance BigQuery monitor."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print collected rows instead of inserting into BigQuery (no GCP calls).",
    )
    parser.add_argument(
        "--only",
        choices=["all", "sd", "jobs"],
        default="all",
        help="Limit collection to a specific section ('sd' = SD invoicing only, "
             "'jobs' = job-based stages and coverage without XI and rating).",
    )
    parser.add_argument(
        "--month",
        default=None,
        help="Override target month (YYYYMM). Defaults to previous calendar month.",
    )
    parser.add_argument(
        "--samples",
        action="store_true",
        help="Load the XI/rating window samples of one day (see SAMPLE_WINDOWS) instead of the monthly run.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check that the previous month is loaded in BigQuery and that the monthly "
             "/1FE/ tables are readable; exit non-zero on any problem (for cron alerts).",
    )
    parser.add_argument(
        "--day",
        default=None,
        help="Day for --samples (YYYYMMDD). Defaults to yesterday.",
    )
    args = parser.parse_args()
    if args.day and not (len(args.day) == 8 and args.day.isdigit()):
        parser.error("--day must be an 8-digit YYYYMMDD string (e.g. 20261209)")
    if args.month and not (len(args.month) == 6 and args.month.isdigit()):
        parser.error("--month must be a 6-digit YYYYMM string (e.g. 202602)")

    try:
        config = load_config()
        setup_logging(
            config["LogFile"]["path"]
            + f"/o2c_e2e_{config['HANA_DB_cred']['SID']}.log"
        )
        if args.check:
            main_check(config, month_arg=args.month)
        elif args.samples:
            main_samples(config, dry_run=args.dry_run, day_arg=args.day)
        else:
            main(config, dry_run=args.dry_run, only=args.only, month_arg=args.month)
    except Exception:
        logging.exception("Failed to run the O2C BigQuery loader.")
        raise