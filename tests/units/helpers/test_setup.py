from __future__ import annotations

from pathlib import Path

import pytest
import tomllib

from optics_framework.helper.setup import SetupError, resolve_engines


class TestResolveEngines:

    def test_conflicting_versions_raise(self):
        with pytest.raises(SetupError, match="conflicting versions"):
            resolve_engines(["appium==4.2.0", "appium==5.0.0"])


def _pyproject_extras() -> dict:
    root = Path(__file__).resolve().parents[3]
    with open(root / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)["tool"]["poetry"]["extras"]


class TestPyprojectParity:
    def test_every_pyproject_extra_installs_through_optics_setup(self):
        _, invalid = resolve_engines(list(_pyproject_extras()))
        assert invalid == []
