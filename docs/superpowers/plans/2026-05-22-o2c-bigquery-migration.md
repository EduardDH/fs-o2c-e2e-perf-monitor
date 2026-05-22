# O2C E2E Perf Monitor — BigQuery Migration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the OTel exporter in `o2с_e2e_perf_monitor.py` with a BigQuery loader that writes per-stage O2C performance metrics into `dh-fs-sap-development-8865.o2c_e2e_perf` and creates the dataset/tables/views that feed two Looker views (monthly table, historical chart).

**Architecture:** Single standalone Python script. New thin BigQuery layer (`BQWriter`, `_DryRunWriter`, `setup_bigquery`, `ensure_schema`) replaces all `opentelemetry.*` code. HANA query functions become month-parameterized. `collect_and_set_metrics` becomes `collect_rows` and appends to a writer instead of calling `gauge.set`. Append-only inserts; views dedupe by `MAX(load_ts)`.

**Tech Stack:** Python 3, `hdbcli` (HANA), `google-cloud-bigquery`, `pytest` (new dev dep). Spec: [docs/superpowers/specs/2026-05-22-o2c-bigquery-migration-design.md](../specs/2026-05-22-o2c-bigquery-migration-design.md).

---

## File structure

| File | Action | Responsibility |
|---|---|---|
| `o2с_e2e_perf_monitor.py` | Modify | All code stays single-file per existing constraint. Sections: config/logging (unchanged), HANA fetchers (date params), BQ DDL constants + `ensure_schema`, `BQWriter`/`_DryRunWriter`, `setup_bigquery`, `resolve_month`, `aggregate_xi_per_country`, `collect_rows` + helpers, `main` + argparse. |
| `config.json` | Modify | Replace `otel_exporter` and `DH_tags` with a `bigquery` block. Not in repo (.gitignore = `*.json`); operator updates locally. |
| `requirements.txt` | Create | Pin runtime deps. |
| `requirements-dev.txt` | Create | `pytest` only. |
| `tests/__init__.py` | Create | Empty. |
| `tests/test_o2c_e2e_perf_monitor.py` | Create | Unit tests for the pure helpers (`resolve_month`, `aggregate_xi_per_country`, `_DryRunWriter`, `BQWriter` row formatting). |

`.gitignore` already excludes `*.json`, so neither `config.json` nor the service account JSON gets committed. Plan never asks to add them.

---

## Task 1: Test infrastructure

**Files:**
- Create: `requirements.txt`
- Create: `requirements-dev.txt`
- Create: `tests/__init__.py`
- Create: `tests/test_o2c_e2e_perf_monitor.py`

- [ ] **Step 1: Create `requirements.txt`**

```
hdbcli
google-cloud-bigquery
```

- [ ] **Step 2: Create `requirements-dev.txt`**

```
-r requirements.txt
pytest
```

- [ ] **Step 3: Create empty `tests/__init__.py`**

Write an empty file (so pytest treats `tests/` as a package and we can import the script with a sys.path tweak).

- [ ] **Step 4: Create `tests/test_o2c_e2e_perf_monitor.py` with import shim**

```python
"""Unit tests for the standalone O2C monitor script.

The script file name contains a Cyrillic letter, so we load it via importlib
rather than a regular import statement.
"""
import importlib.util
import pathlib
import sys

_SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "o2с_e2e_perf_monitor.py"
_spec = importlib.util.spec_from_file_location("o2c_monitor", _SCRIPT_PATH)
o2c = importlib.util.module_from_spec(_spec)
sys.modules["o2c_monitor"] = o2c
_spec.loader.exec_module(o2c)


def test_loads():
    """Smoke test: importing the script does not raise."""
    assert hasattr(o2c, "derive_country_from_ob_system")
```

- [ ] **Step 5: Install dev deps and run the smoke test**

Run:
```bash
pip install -r requirements-dev.txt
pytest tests/ -v
```

Expected: 1 test passes (`test_loads`).

If the `pip install` step fails because of `hdbcli` (SAP-only wheel availability), you can comment out `hdbcli` from `requirements.txt` for local testing — the script itself doesn't need to be loaded in CI just to run unit tests. (`hdbcli` is only imported at module top, so the smoke test will fail without it. If install is impossible, mark `hdbcli` install as a precondition and run tests in an environment that has it.)

- [ ] **Step 6: Commit**

```bash
git add requirements.txt requirements-dev.txt tests/__init__.py tests/test_o2c_e2e_perf_monitor.py
git commit -m "Add pytest test infrastructure"
```

---

## Task 2: TDD — `resolve_month` helper

Pure function: turns the `--month YYYYMM` arg (or `None`) into a `date` representing the first day of the target month.

**Files:**
- Modify: `o2с_e2e_perf_monitor.py` (add function, add `from datetime import date, timedelta` import)
- Modify: `tests/test_o2c_e2e_perf_monitor.py`

- [ ] **Step 1: Add failing tests**

Append to `tests/test_o2c_e2e_perf_monitor.py`:

```python
from datetime import date
import pytest


def test_resolve_month_explicit():
    assert o2c.resolve_month("202604") == date(2026, 4, 1)


def test_resolve_month_january():
    assert o2c.resolve_month("202601") == date(2026, 1, 1)


def test_resolve_month_default_is_previous_month(monkeypatch):
    class _FakeDate(date):
        @classmethod
        def today(cls):
            return date(2026, 5, 22)
    monkeypatch.setattr(o2c, "date", _FakeDate)
    assert o2c.resolve_month(None) == date(2026, 4, 1)


def test_resolve_month_default_january_rolls_back_year(monkeypatch):
    class _FakeDate(date):
        @classmethod
        def today(cls):
            return date(2026, 1, 15)
    monkeypatch.setattr(o2c, "date", _FakeDate)
    assert o2c.resolve_month(None) == date(2025, 12, 1)


def test_resolve_month_invalid_format():
    with pytest.raises(ValueError):
        o2c.resolve_month("2026-04")


def test_resolve_month_invalid_month_value():
    with pytest.raises(ValueError):
        o2c.resolve_month("202613")
```

- [ ] **Step 2: Run tests, verify they fail**

Run: `pytest tests/test_o2c_e2e_perf_monitor.py -v -k resolve_month`
Expected: 6 failures with `AttributeError: module ... has no attribute 'resolve_month'`.

- [ ] **Step 3: Add the `date`/`timedelta` import to the script**

Locate the existing import block at the top of `o2с_e2e_perf_monitor.py` (around lines 5-17) and add:

```python
from datetime import date, timedelta
```

(Place it after the `import time` line. Remove the existing `import datetime` line inside `fetch_invoiced_order_count_per_country` later in Task 5.)

- [ ] **Step 4: Add `resolve_month` after `setup_logging`**

Insert this function after the `setup_logging` block (around line 40, before the `# --- Database Query Functions ---` divider):

```python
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
```

- [ ] **Step 5: Run tests, verify they pass**

Run: `pytest tests/test_o2c_e2e_perf_monitor.py -v -k resolve_month`
Expected: 6 passes.

- [ ] **Step 6: Commit**

```bash
git add o2с_e2e_perf_monitor.py tests/test_o2c_e2e_perf_monitor.py
git commit -m "Add resolve_month helper"
```

---

## Task 3: TDD — `aggregate_xi_per_country` helper

Pure function: collapses per-`ob_system` XI rows from HANA into per-country weighted averages (the OTel script's last-write-wins behaviour replaced with a proper aggregate).

**Files:**
- Modify: `o2с_e2e_perf_monitor.py`
- Modify: `tests/test_o2c_e2e_perf_monitor.py`

- [ ] **Step 1: Add failing tests**

Append:

```python
def test_aggregate_xi_per_country_weighted_average():
    rows = [
        ("SO_AR_PROD", 100, 2.0, 1.5),
        ("SO_AR_TEST", 50,  4.0, 3.0),
        ("GLOVO_DE_X", 200, 1.0, 0.5),
    ]
    agg = o2c.aggregate_xi_per_country(rows)
    # AR: (100*2 + 50*4) / 150 = 400/150
    assert agg["AR"]["xi_avg_seconds"] == pytest.approx(400 / 150)
    assert agg["AR"]["xi_median_seconds"] == pytest.approx((100*1.5 + 50*3.0) / 150)
    assert agg["AR"]["message_count"] == 150
    assert agg["DE"]["xi_avg_seconds"] == pytest.approx(1.0)
    assert agg["DE"]["message_count"] == 200


def test_aggregate_xi_per_country_skips_zero_and_none_counts():
    rows = [
        ("SO_AR_PROD", 0,    2.0, 1.5),
        ("SO_AR_TEST", None, 4.0, 3.0),
        ("SO_AR_REAL", 10,   1.0, 0.5),
    ]
    agg = o2c.aggregate_xi_per_country(rows)
    assert agg["AR"]["message_count"] == 10
    assert agg["AR"]["xi_avg_seconds"] == pytest.approx(1.0)


def test_aggregate_xi_per_country_unknown_country_bucket():
    rows = [("WEIRD_NAME", 10, 2.0, 1.0)]
    agg = o2c.aggregate_xi_per_country(rows)
    assert agg["UNKNOWN"]["message_count"] == 10


def test_aggregate_xi_per_country_handles_null_times():
    rows = [
        ("SO_AR_A", 10, None, 1.0),
        ("SO_AR_B", 10, 2.0,  None),
    ]
    agg = o2c.aggregate_xi_per_country(rows)
    # avg uses only the row that had a non-null avg; weighted by its own count
    assert agg["AR"]["xi_avg_seconds"] == pytest.approx((10*2.0) / 20)
    assert agg["AR"]["xi_median_seconds"] == pytest.approx((10*1.0) / 20)
```

- [ ] **Step 2: Run tests, verify they fail**

Run: `pytest tests/test_o2c_e2e_perf_monitor.py -v -k aggregate_xi`
Expected: 4 failures with `AttributeError`.

- [ ] **Step 3: Implement**

Insert this function after `derive_country_from_ob_system` (around line 66):

```python
def aggregate_xi_per_country(rows):
    """Aggregate per-ob_system XI rows into per-country weighted metrics.

    rows: iterable of (ob_system, message_count, avg_time, median_time).
    Returns dict: country -> {'message_count', 'xi_avg_seconds', 'xi_median_seconds'}.
    Rows with message_count None or <=0 are skipped entirely.
    None values in avg_time/median_time are skipped from that metric's numerator.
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
```

- [ ] **Step 4: Run tests, verify they pass**

Run: `pytest tests/test_o2c_e2e_perf_monitor.py -v -k aggregate_xi`
Expected: 4 passes.

- [ ] **Step 5: Commit**

```bash
git add o2с_e2e_perf_monitor.py tests/test_o2c_e2e_perf_monitor.py
git commit -m "Add aggregate_xi_per_country with weighted averages"
```

---

## Task 4: TDD — `_DryRunWriter` and `BQWriter`

Both writers expose the same interface: `add_row(...)` and `flush()`. `_DryRunWriter` prints. `BQWriter` formats rows for `insert_rows_json`. We can test `BQWriter` formatting in isolation by injecting a fake client.

**Files:**
- Modify: `o2с_e2e_perf_monitor.py`
- Modify: `tests/test_o2c_e2e_perf_monitor.py`

- [ ] **Step 1: Add failing tests**

Append:

```python
def test_dry_run_writer_add_row_and_flush(capsys):
    w = o2c._DryRunWriter()
    w.add_row(
        month=date(2026, 4, 1), country="AR", sid="DP1", flow="brim",
        stage_code="rating", avg_seconds=1.25, order_count=100,
        runtime_seconds=125.0, load_id="abc",
    )
    w.flush()
    captured = capsys.readouterr().out
    assert "AR" in captured and "rating" in captured
    assert "1 rows" in captured


def test_bq_writer_row_format_and_flush():
    class FakeClient:
        def __init__(self):
            self.calls = []
        def insert_rows_json(self, table_id, rows):
            self.calls.append((table_id, rows))
            return []  # no errors

    fake = FakeClient()
    w = o2c.BQWriter(fake, project_id="P", dataset_id="D")
    w.add_row(
        month=date(2026, 4, 1), country="AR", sid="DP1", flow="brim",
        stage_code="rating", avg_seconds=1.25, order_count=100,
        runtime_seconds=125.0, load_id="abc",
    )
    w.add_row(
        month=date(2026, 4, 1), country="DE", sid="DP1", flow="xi",
        stage_code="xi_avg", avg_seconds=2.5, order_count=200,
        runtime_seconds=None, load_id="abc",
    )
    w.flush()

    assert len(fake.calls) == 1
    table_id, rows = fake.calls[0]
    assert table_id == "P.D.o2c_metric_snapshots"
    assert rows[0] == {
        "month": "2026-04-01",
        "country": "AR", "sid": "DP1", "flow": "brim",
        "stage_code": "rating", "avg_seconds": 1.25,
        "order_count": 100, "runtime_seconds": 125.0,
        "load_id": "abc",
    }
    assert rows[1]["runtime_seconds"] is None
    assert rows[1]["stage_code"] == "xi_avg"


def test_bq_writer_raises_on_insert_errors():
    class FakeClient:
        def insert_rows_json(self, table_id, rows):
            return [{"index": 0, "errors": [{"message": "bad row"}]}]
    w = o2c.BQWriter(FakeClient(), project_id="P", dataset_id="D")
    w.add_row(
        month=date(2026, 4, 1), country="AR", sid="DP1", flow="brim",
        stage_code="rating", avg_seconds=1.0, order_count=10,
        runtime_seconds=10.0, load_id="x",
    )
    with pytest.raises(RuntimeError, match="bad row"):
        w.flush()


def test_bq_writer_flush_no_rows_does_not_call_client():
    class FakeClient:
        def insert_rows_json(self, *a, **kw):
            raise AssertionError("should not be called")
    w = o2c.BQWriter(FakeClient(), project_id="P", dataset_id="D")
    w.flush()  # no exception
```

- [ ] **Step 2: Run tests, verify they fail**

Run: `pytest tests/test_o2c_e2e_perf_monitor.py -v -k writer`
Expected: 4 failures with `AttributeError`.

- [ ] **Step 3: Implement both writer classes**

Insert these two classes just after `aggregate_xi_per_country` (still in the helpers area, before the database query functions):

```python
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
```

- [ ] **Step 4: Run tests, verify they pass**

Run: `pytest tests/test_o2c_e2e_perf_monitor.py -v -k writer`
Expected: 4 passes.

- [ ] **Step 5: Commit**

```bash
git add o2с_e2e_perf_monitor.py tests/test_o2c_e2e_perf_monitor.py
git commit -m "Add BQWriter and _DryRunWriter"
```

---

## Task 5: Generalize HANA query functions to take `month_date`

Standardize every fetcher to accept `month_date: date` (first day of target month) and compute date strings from it. This removes the hardcoded "yesterday" / "previous month from today" logic and the `import datetime` inside `fetch_invoiced_order_count_per_country`.

**Files:**
- Modify: `o2с_e2e_perf_monitor.py`

- [ ] **Step 1: Replace `fetch_xi_performance_metrics`**

Replace the existing function (lines ~69-109) with:

```python
def fetch_xi_performance_metrics(cursor, month_date):
    """
    Avg and Median processing time (in seconds) for OB_SYSTEMs matching
    '*_ORDERS_*' or '*_SO_*', over messages with EXETIMEST in the target month.
    """
    next_month = (month_date.replace(day=28) + timedelta(days=4)).replace(day=1)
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
```

- [ ] **Step 2: Replace `fetch_brim_rating_jobs_runtime`**

Replace the existing function (lines ~112-135):

```python
def fetch_brim_rating_jobs_runtime(cursor, month_date):
    """BRIM Rating jobs runtime per country across the target month."""
    next_month = (month_date.replace(day=28) + timedelta(days=4)).replace(day=1)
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
```

- [ ] **Step 3: Replace `fetch_jobmon_runtime`**

Replace (lines ~138-168):

```python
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
```

- [ ] **Step 4: Replace `fetch_sd_invoiced_order_count_per_country`**

Replace (lines ~171-202):

```python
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
```

- [ ] **Step 5: Replace `fetch_invoiced_order_count_per_country`**

Replace (lines ~205-250):

```python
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
```

- [ ] **Step 6: Run existing tests to confirm nothing broke**

Run: `pytest tests/ -v`
Expected: all tests from Tasks 1-4 still pass.

- [ ] **Step 7: Commit**

```bash
git add o2с_e2e_perf_monitor.py
git commit -m "Parameterize HANA fetchers on month_date"
```

---

## Task 6: BigQuery DDL constants + `ensure_schema`

Module-level DDL strings and a function that creates dataset/tables/views idempotently. No unit tests — just visual review and the smoke test in Task 9.

**Files:**
- Modify: `o2с_e2e_perf_monitor.py`

- [ ] **Step 1: Add the new imports**

At the top of the file, alongside the existing imports, add:

```python
import uuid
from google.cloud import bigquery
from google.oauth2 import service_account
```

Remove these OTel imports (they go away in Task 7 anyway, but you can leave them for now to avoid breaking the module load mid-task — just don't add them back):

```python
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import set_meter_provider, get_meter
```

Leave them in place for this task; we remove them in Task 7 once everything else is wired up.

- [ ] **Step 2: Add DDL constants**

Insert after the `_DryRunWriter` class definition (before the `connect_db` function):

```python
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
```

- [ ] **Step 3: Re-run tests to confirm module still loads**

Run: `pytest tests/ -v`
Expected: all previous tests pass.

- [ ] **Step 4: Commit**

```bash
git add o2с_e2e_perf_monitor.py
git commit -m "Add BigQuery DDL constants and ensure_schema"
```

---

## Task 7: Add `setup_bigquery`, remove `setup_otel`, update `config.json`

**Files:**
- Modify: `o2с_e2e_perf_monitor.py`
- Modify: `config.json` (operator's local file; not in git — see note below)

- [ ] **Step 1: Update `config.json` locally**

The file is gitignored. Edit your local copy: remove the `otel_exporter` and `DH_tags` blocks; add:

```json
"bigquery": {
  "project_id": "dh-fs-sap-development-8865",
  "dataset_id": "o2c_e2e_perf",
  "credentials_file": "dh-fs-sap-development-8865-f67dab5c69c4.json"
}
```

(`credentials_file` is resolved relative to the script's directory, same as the script already resolves `config.json`.)

- [ ] **Step 2: Replace `setup_otel` with `setup_bigquery`**

Delete the entire `setup_otel` function (currently lines ~275-353) and replace with:

```python
def setup_bigquery(config, dry_run=False):
    """Create a writer (real or dry-run) and ensure BQ schema exists.

    In dry-run, no GCP credentials are read and no GCP calls are made.
    """
    if dry_run:
        logging.info("Dry-run mode: BigQuery writer is a stdout printer.")
        print("[DRY-RUN] BigQuery client NOT initialized. ensure_schema skipped.")
        return _DryRunWriter()

    bq_cfg = config["bigquery"]
    cred_path = pathlib.Path(__file__).parent.resolve() / bq_cfg["credentials_file"]
    creds = service_account.Credentials.from_service_account_file(str(cred_path))
    client = bigquery.Client(project=bq_cfg["project_id"], credentials=creds)
    ensure_schema(client, bq_cfg["project_id"], bq_cfg["dataset_id"])
    return BQWriter(client, bq_cfg["project_id"], bq_cfg["dataset_id"])
```

- [ ] **Step 3: Remove the old OTel stand-in classes**

Delete the `_DryRunGauge` and `_DryRunProvider` classes (currently around lines 254-272). These were OTel-specific and have no replacement.

- [ ] **Step 4: Remove the OTel imports**

Delete these lines from the top of the file:

```python
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import set_meter_provider, get_meter
```

- [ ] **Step 5: Re-run tests**

Run: `pytest tests/ -v`
Expected: all tests still pass (no test currently calls `setup_bigquery` or the deleted OTel classes).

- [ ] **Step 6: Commit**

```bash
git add o2с_e2e_perf_monitor.py
git commit -m "Replace setup_otel with setup_bigquery; remove OTel imports"
```

---

## Task 8: Rewrite `collect_and_set_metrics` → `collect_rows`, plus helpers

Replaces the gauge-driven pipeline with one that pushes rows into the writer. Reuses the helpers we already TDD'd (`aggregate_xi_per_country`).

**Files:**
- Modify: `o2с_e2e_perf_monitor.py`

- [ ] **Step 1: Replace the TCODE→metric-name maps with TCODE→stage maps**

Delete the existing `_BRIM_INVOICING_TCODE_TO_METRIC` and `_SD_TCODE_TO_METRIC` constants (around lines 375-386) and replace with:

```python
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
```

- [ ] **Step 2: Delete the old `_collect_sd_invoicing` function**

Delete the entire `_collect_sd_invoicing` function (around lines 389-485). It will be replaced by `_collect_sd` and `_write_flow_rows` below.

- [ ] **Step 3: Delete the old `collect_and_set_metrics`**

Delete the entire `collect_and_set_metrics` function (around lines 488-736).

- [ ] **Step 4: Add new helpers and `collect_rows`**

In the same location, insert:

```python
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


def collect_rows(cursor, writer, sid, month_date, load_id, only="all"):
    """Fetch metrics from HANA and append rows to the writer."""
    if not cursor:
        logging.error("No database cursor available. Skipping collection.")
        return

    if only == "sd":
        logging.info("Collection scoped to SD invoicing only (month=%s).", month_date.isoformat())
        _collect_sd(cursor, writer, sid, month_date, load_id)
        return

    # XI block: per-ob_system rows -> per-country weighted aggregates.
    xi_raw = fetch_xi_performance_metrics(cursor, month_date)
    logging.info("Fetched %d XI rows", len(xi_raw))
    xi_per_country = aggregate_xi_per_country(xi_raw)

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

    # BRIM rating: per-country runtime / per-country XI message count.
    rating_rows = fetch_brim_rating_jobs_runtime(cursor, month_date)
    logging.info("Fetched %d BRIM rating runtime rows", len(rating_rows))
    for country, runtime in rating_rows:
        country = country or "UNKNOWN"
        if runtime is None or runtime <= 0:
            logging.warning("Invalid rating runtime country=%s: %s", country, runtime)
            continue
        msg_count = xi_per_country.get(country, {}).get("message_count", 0)
        if msg_count <= 0:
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

    logging.info("collect_rows complete.")
```

- [ ] **Step 5: Run tests**

Run: `pytest tests/ -v`
Expected: existing tests pass (none of them depend on the removed/added control-flow code).

- [ ] **Step 6: Commit**

```bash
git add o2с_e2e_perf_monitor.py
git commit -m "Rewrite collect_and_set_metrics as collect_rows for BigQuery"
```

---

## Task 9: Update `main()` and argparse; validate the script loads end-to-end

**Files:**
- Modify: `o2с_e2e_perf_monitor.py`

- [ ] **Step 1: Replace `main` and the `__main__` block**

Replace the existing `main` function and `if __name__ == "__main__":` block (currently lines ~739-end) with:

```python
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
        collect_rows(cursor, writer, sid, month_date, load_id, only=only)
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
        choices=["all", "sd"],
        default="all",
        help="Limit collection to a specific section ('sd' = SD invoicing only).",
    )
    parser.add_argument(
        "--month",
        default=None,
        help="Override target month (YYYYMM). Defaults to previous calendar month.",
    )
    args = parser.parse_args()
    if args.month and not (len(args.month) == 6 and args.month.isdigit()):
        parser.error("--month must be a 6-digit YYYYMM string (e.g. 202602)")

    try:
        config = load_config()
        setup_logging(
            config["LogFile"]["path"]
            + f"/o2c_e2e_{config['SAP_app']['SID']}.log"
        )
        main(config, dry_run=args.dry_run, only=args.only, month_arg=args.month)
    except Exception:
        logging.exception("Failed to run the O2C BigQuery loader.")
        raise
```

Notes on the diff:
- The old `provider` return value and `provider.shutdown()` block are gone.
- Errors now `raise` after logging so cron picks up the non-zero exit.
- `month_arg` is the raw string from argparse; `resolve_month` does the parsing.

- [ ] **Step 2: Run the full test suite**

Run: `pytest tests/ -v`
Expected: all tests pass.

- [ ] **Step 3: Verify the script's `--help` still works**

Run: `python o2с_e2e_perf_monitor.py --help`
Expected: argparse prints help with `--dry-run`, `--only`, `--month`. No imports fail.

- [ ] **Step 4: Commit**

```bash
git add o2с_e2e_perf_monitor.py
git commit -m "Rewrite main() and argparse for BigQuery loader"
```

---

## Task 10: Manual smoke test — `--dry-run`

No code changes. Verify the rewritten pipeline produces sensible rows without touching GCP. Requires a working HANA connection in `config.json`.

- [ ] **Step 1: Run dry-run for previous month**

Run:
```bash
python o2с_e2e_perf_monitor.py --dry-run
```

Expected stdout: `[DRY-RUN] BigQuery client NOT initialized. ensure_schema skipped.` followed by `[DRY-RUN] INSERT o2c_metric_snapshots VALUES(...)` lines, then `[DRY-RUN] flush() called: N rows would be inserted`.

Look for:
- At least one `flow=xi` row per active country.
- At least one `flow=brim` row per BRIM country (stage in {rating, billing, invoicing, printing, payment}).
- At least one `flow=sd` row per SD country (stage in {invoicing, printing, payment}).
- `country` values are sane ISO-2 codes, not `UNKNOWN` for known countries.

- [ ] **Step 2: Run dry-run scoped to SD for a backfill month**

Run:
```bash
python o2с_e2e_perf_monitor.py --dry-run --only sd --month 202604
```

Expected: only `flow=sd` rows, all with `month=2026-04-01`.

- [ ] **Step 3: Spot-check a known country's numbers against a recent OTel run**

For one country (e.g. AR), verify the order-of-magnitude of `avg_seconds` per stage matches what OTel was reporting for the same period. A 10× discrepancy is a red flag (likely a unit error or denominator mistake).

If anything looks off, stop and investigate before Task 11.

- [ ] **Step 4: No commit needed (verification only)**

---

## Task 11: Manual production verification — real BigQuery load

- [ ] **Step 1: Ensure config.json has the `bigquery` block and the service-account JSON file is present**

`bigquery.credentials_file` should point at the file in the script directory (e.g. `dh-fs-sap-development-8865-f67dab5c69c4.json`).

- [ ] **Step 2: Run a real load for the previous month**

Run:
```bash
python o2с_e2e_perf_monitor.py
```

Expected log output:
- `Ensured dataset dh-fs-sap-development-8865.o2c_e2e_perf exists in EU.`
- `Applied DDL: fact table` / `dim table` / `dim seed` / `view monthly` / `view history`
- `Inserted N rows into dh-fs-sap-development-8865.o2c_e2e_perf.o2c_metric_snapshots`

- [ ] **Step 3: Query views in BigQuery console**

In the GCP console, run:
```sql
SELECT * FROM `dh-fs-sap-development-8865.o2c_e2e_perf.v_o2c_monthly_table`
ORDER BY country, flow;
```
Expected: rows for the previous month with `total_seconds` populated.

```sql
SELECT * FROM `dh-fs-sap-development-8865.o2c_e2e_perf.v_o2c_historical`
ORDER BY month DESC, country, sort_order
LIMIT 50;
```
Expected: long-format rows with `stage` display names (`"XI (avg)"`, `"Rating"`, …) and `sort_order` populated.

- [ ] **Step 4: Re-run the loader to confirm append-only + dedupe behaviour**

Run the same command again. Expected:
- A new batch of rows is inserted (visible via `SELECT COUNT(*), MAX(load_ts) FROM o2c_metric_snapshots`).
- The views still show the same values (because they pick `MAX(load_ts)`), with the newer `load_ts`.

If both views return what you expect, the migration is done.

- [ ] **Step 5: No commit needed (verification only)**

---

## Self-review notes (for the plan author)

- **Spec coverage:** every section of the spec is addressed — architecture stripping OTel (Task 7), schema (Task 6 DDL), views (Task 6 DDL), run-time flow (Tasks 8-9), HANA month-window queries (Task 5), XI weighted aggregation (Task 3), edge-case handling (Task 8 helpers), dependencies (Task 1 + Task 6 import edits), dry-run preserves no-GCP guarantee (Task 7 + Task 10).
- **Placeholder scan:** all code blocks contain real code; no `TODO`/`TBD`.
- **Type consistency:** writer methods use `add_row(...)` and `flush()` everywhere; TCODE-to-stage maps are named `_*_TCODE_TO_STAGE` consistently across Tasks 8 and the spec.
- **Idempotency / append-only:** verified by re-run step in Task 11.

