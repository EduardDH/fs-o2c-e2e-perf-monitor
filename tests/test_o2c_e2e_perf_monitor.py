"""Unit tests for the standalone O2C monitor script.

The script file name contains a Cyrillic letter, so we load it via importlib
rather than a regular import statement.
"""
import importlib.util
import pathlib
import sys
from datetime import date

import pytest

_SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "o2с_e2e_perf_monitor.py"
_spec = importlib.util.spec_from_file_location("o2c_monitor", _SCRIPT_PATH)
o2c = importlib.util.module_from_spec(_spec)
sys.modules["o2c_monitor"] = o2c
_spec.loader.exec_module(o2c)


def test_loads():
    """Smoke test: importing the script does not raise."""
    assert hasattr(o2c, "derive_country_from_ob_system")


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
