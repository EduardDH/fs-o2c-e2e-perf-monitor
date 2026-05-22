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
