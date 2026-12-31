"""Whether the pytest runner passes --no-cov follows whether pytest will load pytest-cov."""
import importlib.util

import pytest

from optics_framework.common.runner import test_runnner


@pytest.fixture
def installed(monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *rest: object() if name == "pytest_cov" else real(name, *rest))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)


@pytest.mark.parametrize(("addopts", "autoload_off", "expected"), [
    (None, False, True),                                  # installed and loaded by default
    (None, True, False),                                  # autoload off, nothing asks for it
    ("-p pytest_cov", True, True),                        # asked for by name, so loaded despite autoload off
    ("-p no:cov", False, False),                          # disabled by name
    ("-pno:cov", False, False),                           # compact form
    ("-p no:pytest_cov", False, False),
    ("-p pytest_cov -p no:cov", False, False),            # a disable beats a load
    ("--deselect=no:cov --cov=sample", False, True),      # an option value is not a plugin switch
    ('--cov-report="-p no:cov"', False, True),            # quoted text is not a plugin switch
    ("-p no:cov -p pytest_cov", False, True),             # the last -p entry decides, as pytest applies them in order
    ("-p ' no:cov '", False, False),                      # pytest strips each operand
    ("--disable-plugin-autoload", False, False),          # the command-line form of autoload off
    ("--disable-plugin-autoload -p pytest_cov", False, True),
])
def test_pytest_cov_runs_when_pytest_will_load_it(installed, monkeypatch, addopts, autoload_off, expected):
    if addopts is not None:
        monkeypatch.setenv("PYTEST_ADDOPTS", addopts)
    if autoload_off:
        monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")

    assert test_runnner._pytest_cov_runs() is expected


def test_pytest_cov_not_installed_never_runs(monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *rest: None if name == "pytest_cov" else real(name, *rest))
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p pytest_cov")

    assert test_runnner._pytest_cov_runs() is False
