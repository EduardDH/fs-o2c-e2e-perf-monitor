"""Unit tests for the standalone O2C monitor script.

Loads the script via importlib so the tests do not depend on the module name.
"""
import importlib.util
import pathlib
import sys
from datetime import date

import pytest

_SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "o2c_e2e_perf_monitor.py"
_spec = importlib.util.spec_from_file_location("o2c_monitor", _SCRIPT_PATH)
o2c = importlib.util.module_from_spec(_spec)
sys.modules["o2c_monitor"] = o2c
_spec.loader.exec_module(o2c)


def test_loads():
    """Smoke test: importing the script does not raise."""
    assert hasattr(o2c, "derive_countries_from_ob_system")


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


def test_aggregate_xi_per_country_weighted_average():
    rows = [
        ("XX_SO_AR_PROD", 100, 2.0, 1.5),
        ("YY_SO_AR_TEST", 50,  4.0, 3.0),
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
        ("XX_SO_AR_PROD", 0,    2.0, 1.5),
        ("YY_SO_AR_TEST", None, 4.0, 3.0),
        ("ZZ_SO_AR_REAL", 10,   1.0, 0.5),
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
        ("XX_SO_AR_A", 10, None, 1.0),
        ("YY_SO_AR_B", 10, 2.0,  None),
    ]
    agg = o2c.aggregate_xi_per_country(rows)
    # avg uses only the row that had a non-null avg; weighted by its own count
    assert agg["AR"]["xi_avg_seconds"] == pytest.approx((10*2.0) / 10)
    assert agg["AR"]["xi_median_seconds"] == pytest.approx((10*1.0) / 10)


def test_derive_countries_single_country():
    assert o2c.derive_countries_from_ob_system("BE_SO_AR_PRD") == ["AR"]
    assert o2c.derive_countries_from_ob_system("GLOVO_ES_ORDERS_PRD") == ["ES"]


def test_derive_countries_unknown():
    assert o2c.derive_countries_from_ob_system("") == ["UNKNOWN"]
    assert o2c.derive_countries_from_ob_system("WEIRD_NAME") == ["UNKNOWN"]


def test_derive_countries_latam_fans_out():
    countries = o2c.derive_countries_from_ob_system("PEYA_SO_LATAM_PRD")
    assert "AR" in countries
    assert "VZ" in countries
    assert len(countries) == 15


def test_derive_countries_clm_fans_out():
    assert set(o2c.derive_countries_from_ob_system("BE_SO_CLM_PRD")) == {"KH", "MM", "LA"}


def test_derive_countries_trnc_renames_to_ct():
    assert o2c.derive_countries_from_ob_system("BE_SO_TRNC_PRD") == ["CT"]


def test_aggregate_xi_per_country_fans_out_latam():
    """A single LATAM ob_system should populate xi metrics for each member."""
    rows = [("PEYA_SO_LATAM_PRD", 1000, 1.5, 1.2)]
    agg = o2c.aggregate_xi_per_country(rows)
    # Each LATAM country gets the same xi_avg/xi_median and the full count.
    for code in ["AR", "CL", "PE", "UY"]:
        assert agg[code]["xi_avg_seconds"] == pytest.approx(1.5)
        assert agg[code]["xi_median_seconds"] == pytest.approx(1.2)
        assert agg[code]["message_count"] == 1000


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
            # Make a copy of rows list to preserve it for inspection after flush() clears self._rows
            self.calls.append((table_id, list(rows)))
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


class _FailingCursor:
    """Cursor whose every statement fails like a HANA privilege error (258)."""

    def execute(self, *a, **kw):
        raise o2c.ProgrammingError("insufficient privilege")

    def fetchall(self):
        return []

    def fetchone(self):
        return None


class _ScriptedCursor:
    """Returns the T001 list, then fails on every per-country SD count."""

    def __init__(self):
        self._last = None

    def execute(self, sql, *a, **kw):
        self._last = sql
        if "VBRK" in sql:
            raise o2c.ProgrammingError("insufficient privilege")

    def fetchall(self):
        return [("6001", "AR"), ("6002", "BR")]

    def fetchone(self):
        return (1,)


@pytest.mark.parametrize("fn,args", [
    (o2c.fetch_xi_performance_metrics, (date(2026, 11, 1),)),
    (o2c.fetch_brim_rating_jobs_runtime, (date(2026, 11, 1),)),
    (o2c.fetch_jobmon_runtime, (["FPY1"], date(2026, 11, 1))),
    (o2c.fetch_sd_invoiced_order_count_per_country, (date(2026, 11, 1),)),
    (o2c.fetch_invoiced_order_count_per_country, (date(2026, 11, 1),)),
])
def test_fetchers_raise_on_hana_error(fn, args):
    with pytest.raises(o2c.HanaQueryError):
        fn(_FailingCursor(), *args)


def test_sd_count_reports_all_failed_countries():
    with pytest.raises(o2c.HanaQueryError, match="2 country"):
        o2c.fetch_sd_invoiced_order_count_per_country(
            _ScriptedCursor(), date(2026, 11, 1)
        )


def test_collect_rows_raises_without_cursor():
    with pytest.raises(o2c.HanaQueryError):
        o2c.collect_rows(None, o2c._DryRunWriter(), "DP1", date(2026, 11, 1), "x")


def test_collect_rows_failure_does_not_flush():
    class Writer(o2c._DryRunWriter):
        flushed = False

        def flush(self):
            Writer.flushed = True

    with pytest.raises(o2c.HanaQueryError):
        o2c.collect_rows(_FailingCursor(), Writer(), "DP1", date(2026, 11, 1), "x")
    assert not Writer.flushed


def test_aggregate_xi_sums_per_country_sums_and_fans_out_region():
    rows = [
        ("BE_SO_PH_PRD", 100, 50.0),
        ("BE_SO_PH_PRD", 50, 25.0),
        ("BE_SO_CLM_PRD", 10, 5.0),
        ("BE_SO_AT_PRD", 0, 1.0),
        ("BE_SO_SG_PRD", 5, None),
    ]
    agg = o2c.aggregate_xi_sums_per_country(rows)
    assert agg["PH"] == {"message_count": 150, "total_seconds": 75.0}
    for c in o2c._REGION_FAN_OUT["CLM"]:
        assert agg[c] == {"message_count": 10, "total_seconds": 5.0}
    assert "AT" not in agg and "SG" not in agg


def test_resolve_sample_day():
    assert o2c.resolve_sample_day("20261209") == date(2026, 12, 9)
    with pytest.raises(ValueError):
        o2c.resolve_sample_day("2026-12-09")


class _FakeCursor:
    def __init__(self, xi_rows, rating_rows):
        self._xi, self._rating, self._last = xi_rows, rating_rows, None
        self.sql = []

    def execute(self, sql):
        self.sql.append(sql)
        self._last = self._xi if "SXMSPMAST" in sql else self._rating

    def fetchall(self):
        return self._last


class _ListWriter:
    def __init__(self):
        self.rows = []

    def add_sample(self, **kw):
        self.rows.append(kw)


def test_collect_window_samples_writes_both_windows():
    cur = _FakeCursor([("BE_SO_PH_PRD", 10, 20.0)], [("PH", 300.0), ("PH", None)])
    w = _ListWriter()
    o2c.collect_window_samples(cur, w, "DP1", date(2026, 12, 9), "lid")
    assert {r["sample_window"] for r in w.rows} == {"00-02", "10-12"}
    xi = [r for r in w.rows if r["flow"] == "xi"]
    rating = [r for r in w.rows if r["flow"] == "brim"]
    assert len(xi) == 2 and len(rating) == 2
    assert rating[0]["message_count"] == 10 and rating[0]["runtime_seconds"] == 300.0
    assert any("'20261209000000'" in q for q in cur.sql)
    assert any("'20261209120000'" in q for q in cur.sql)


def test_aggregate_window_samples_sums_over_windows():
    rows = [
        {"country": "PH", "flow": "xi", "runtime_seconds": 60.0, "message_count": 20},
        {"country": "PH", "flow": "xi", "runtime_seconds": 20.0, "message_count": 20},
        {"country": "PH", "flow": "brim", "runtime_seconds": 100.0, "message_count": 20},
        {"country": "PH", "flow": "brim", "runtime_seconds": 50.0, "message_count": None},
        {"country": "TR", "flow": "xi", "runtime_seconds": 5.0, "message_count": 0},
    ]
    xi, rating = o2c.aggregate_window_samples(rows)
    assert xi["PH"]["message_count"] == 40 and xi["PH"]["xi_avg_seconds"] == 2.0
    assert rating == {"PH": (100.0, 20)}
    assert "TR" not in xi


def test_collect_rows_uses_samples_for_xi_and_rating(monkeypatch):
    monkeypatch.setattr(o2c, "fetch_xi_performance_metrics",
                        lambda *a, **k: pytest.fail("legacy XI path used"))
    monkeypatch.setattr(o2c, "fetch_jobmon_runtime", lambda *a, **k: [])
    monkeypatch.setattr(o2c, "fetch_invoiced_order_count_per_country", lambda *a, **k: [])
    monkeypatch.setattr(o2c, "fetch_sd_invoiced_order_count_per_country", lambda *a, **k: [])
    monkeypatch.setattr(o2c, "fetch_jobmon_coverage", lambda *a, **k: [("PH", 90.0, 10.0)])

    class W:
        rows = []
        def add_row(self, **kw): self.rows.append(kw)

    w = W()
    samples = [
        {"country": "PH", "flow": "xi", "runtime_seconds": 80.0, "message_count": 40},
        {"country": "PH", "flow": "brim", "runtime_seconds": 20.0, "message_count": 40},
    ]
    o2c.collect_rows(object(), w, "DP1", date(2026, 12, 1), "lid", samples=samples)
    by_stage = {r["stage_code"]: r for r in w.rows if r["country"] == "PH"}
    assert by_stage["xi_avg"]["avg_seconds"] == 2.0
    assert by_stage["rating"]["avg_seconds"] == 0.5
    assert by_stage["jobmon_coverage"]["avg_seconds"] == pytest.approx(0.9)

def test_normalize_jobmon_countries_maps_ve_to_vz_and_merges():
    rows = [("VE", "FPY1", 10.0), ("VZ", "FPY1", 5.0), ("VZ", "ZSD_VF06", 3.0), ("PH", "FPY1", 7.0)]
    out = dict(((c, t), r) for c, t, r in o2c.normalize_jobmon_countries(rows))
    assert out == {("VZ", "FPY1"): 15.0, ("VZ", "ZSD_VF06"): 3.0, ("PH", "FPY1"): 7.0}


class _SdCursor:
    """T001 with two AR company codes and one BR; records SD count SQL."""

    def __init__(self):
        self.sql = []
        self._rows = None

    def execute(self, sql, *a, **kw):
        self.sql.append(sql)
        if "FROM T001" in sql:
            self._rows = [("6001", "AR"), ("6002", "AR"), ("7001", "BR")]
        else:
            self._rows = [(10,) if "'6001'" in sql else (0,)]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0]


def test_sd_count_one_distinct_query_per_country():
    cur = _SdCursor()
    result = o2c.fetch_sd_invoiced_order_count_per_country(cur, date(2026, 11, 1))
    assert result == [("AR", 10)]
    count_sql = [q for q in cur.sql if "COUNT(DISTINCT a.BSTNK)" in q]
    assert len(count_sql) == 2
    assert "IN ('6001', '6002')" in count_sql[0]


class _BrimCursor:
    """Both formula tables (GC suffix 13, RB suffix 45) cover Nov 2026."""

    def __init__(self, ranges):
        self.ranges = ranges
        self.sql = []
        self._row = None

    def execute(self, sql, *a, **kw):
        self.sql.append(sql)
        if "MIN(BILLCRDATE)" in sql:
            for table, rng in self.ranges.items():
                if f'"{table}"' in sql:
                    self._row = rng
                    return
            raise o2c.ProgrammingError("invalid table name")
        self._row = None

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [("TR", 22)]


_NOV = {
    "/1FE/0GC004IT13": ("20261102", "20261126"),
    "/1FE/0GC004IT14": ("20261201", "20261214"),
    "/1FE/0RB004IT45": ("20261101", "20261130"),
    "/1FE/0RB004IT44": ("20261001", "20261031"),
}


def test_brim_count_distinct_po_over_overlapping_tables_only():
    cur = _BrimCursor(_NOV)
    assert o2c.fetch_invoiced_order_count_per_country(cur, date(2026, 11, 1)) == [("TR", 22)]
    final = cur.sql[-1]
    assert "COUNT(DISTINCT u.ZZ_PO_NUMBER)" in final
    assert "BILLCRDATE >= '20261101' AND BILLCRDATE < '20261201'" in final
    assert "0GC004IT13" in final and "0RB004IT45" in final
    assert "0GC004IT14" not in final and "0RB004IT44" not in final


def test_brim_count_fails_when_formula_table_misses_month():
    shifted = dict(_NOV)
    shifted["/1FE/0RB004IT45"] = ("20261201", "20261214")
    with pytest.raises(o2c.HanaQueryError, match="does not cover"):
        o2c.fetch_invoiced_order_count_per_country(_BrimCursor(shifted), date(2026, 11, 1))


class _RecordingWriter:
    def __init__(self):
        self.rows = []

    def add_row(self, **kw):
        self.rows.append(kw)


class _CoverageCursor:
    def execute(self, sql, *a, **kw):
        self.sql = sql

    def fetchall(self):
        # (country, variant, mapped, unmapped): VE is the jobmon alias of VZ,
        # '' has no country; VPTR00 is the variant of TR, ZZZ is not mapped
        return [("PL", "", 90, 10), ("VE", "", 50, 0), ("VZ", "", 50, 50),
                ("", "ZZZ", 30, 0), ("", "VPTR00", 40, 0), ("TR", "", 5, 5)]


def test_jobmon_coverage_merges_aliases_and_keeps_unattributed():
    rows = o2c.fetch_jobmon_coverage(_CoverageCursor(), ["FPY1"], date(2026, 11, 1))
    assert rows == [("", 30.0, 0.0), ("PL", 90.0, 10.0), ("TR", 45.0, 5.0), ("VZ", 100.0, 50.0)]


def test_write_coverage_rows_ratio_and_unattributed():
    w = _RecordingWriter()
    o2c.write_coverage_rows(
        w, "DP1", date(2026, 11, 1), "lid",
        [("", 30.0, 0.0), ("PL", 90.0, 10.0), ("XX", 0.0, 0.0)],
    )
    by_country = {r["country"]: r for r in w.rows}
    assert set(by_country) == {"UNATTRIBUTED", "PL"}
    assert by_country["PL"]["avg_seconds"] == pytest.approx(0.9)
    assert by_country["PL"]["runtime_seconds"] == 10.0
    assert by_country["PL"]["flow"] == "coverage"
    assert by_country["UNATTRIBUTED"]["stage_code"] == "jobmon_unattributed"
    assert by_country["UNATTRIBUTED"]["runtime_seconds"] == 30.0


class _GrantCursor:
    """Table named in ``errors`` fails with the given HANA error code."""

    def __init__(self, errors):
        self.errors = errors

    def execute(self, sql, *a, **kw):
        for table, code in self.errors.items():
            if f'"{table}"' in sql:
                raise o2c.ProgrammingError(code, "error")

    def fetchall(self):
        return []


def test_check_grants_flags_missing_privilege_not_missing_table():
    cur = _GrantCursor({"/1FE/0GC004IT14": 258, "/1FE/0RB004IT46": 259})
    problems = o2c.check_grants(cur, date(2026, 12, 1))
    assert problems == ["no SELECT privilege on /1FE/0GC004IT14"]
    assert o2c.check_grants(_GrantCursor({}), date(2026, 12, 1)) == []


def test_collect_rows_only_jobs_skips_xi_and_rating(monkeypatch):
    monkeypatch.setattr(o2c, "fetch_xi_performance_metrics",
                        lambda *a, **k: pytest.fail("XI fetched in jobs mode"))
    monkeypatch.setattr(o2c, "fetch_brim_rating_jobs_runtime",
                        lambda *a, **k: pytest.fail("rating fetched in jobs mode"))
    monkeypatch.setattr(o2c, "fetch_jobmon_runtime", lambda *a, **k: [])
    monkeypatch.setattr(o2c, "fetch_invoiced_order_count_per_country", lambda *a, **k: [])
    monkeypatch.setattr(o2c, "fetch_sd_invoiced_order_count_per_country", lambda *a, **k: [])
    monkeypatch.setattr(o2c, "fetch_jobmon_coverage", lambda *a, **k: [("PH", 90.0, 10.0)])
    w = _RecordingWriter()
    o2c.collect_rows(object(), w, "DP1", date(2026, 11, 1), "lid", only="jobs", samples=[])
    assert [r["stage_code"] for r in w.rows] == ["jobmon_coverage"]


def test_country_for_variant_exact_prefix_and_unknown():
    assert o2c.country_for_variant("VPTR00") == "TR"
    assert o2c.country_for_variant("PGOW04") == "PH"
    assert o2c.country_for_variant("PGOW1") == "PH"
    assert o2c.country_for_variant("ACH01") == ""
    assert o2c.country_for_variant(None) == ""


def test_attribute_empty_countries_only_fills_empty_country():
    rows = [
        ("", "FPCOPARA", "VPTR00", 100.0),   # empty country, mapped variant -> TR
        ("", "FPCOPARA", "ACH01", 7.0),      # empty country, unmapped variant stays empty
        ("GR", "FPCOPARA", "VPTR00", 5.0),   # country present, variant ignored
    ]
    assert o2c.attribute_empty_countries(rows) == [
        ("TR", "FPCOPARA", 100.0), ("", "FPCOPARA", 7.0), ("GR", "FPCOPARA", 5.0),
    ]


class _JobmonCursor:
    def execute(self, sql, *a, **kw):
        self.sql = sql

    def fetchall(self):
        return [("TR", "FPCOPARA", "", 10.0), ("", "FPCOPARA", "VPTR00", 90.0)]


def test_fetch_jobmon_runtime_adds_attributed_seconds_to_country():
    rows = o2c.fetch_jobmon_runtime(_JobmonCursor(), ["FPCOPARA"], date(2026, 11, 1))
    assert rows == [("TR", "FPCOPARA", 100.0)]
