from __future__ import annotations

from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import Config, load_project_yaml, resolve_config_file
from optics_framework.helper.initialize import create_project


def _args(name, **kw):
    """A minimal args namespace matching the create_project attribute contract."""
    return SimpleNamespace(
        name=name,
        path=kw.get("path"),
        force=kw.get("force", False),
        template=kw.get("template"),
        git_init=kw.get("git_init", False),
    )


class TestCreateProject:
    @pytest.mark.parametrize("template", [None, "android", "mobile_web"])
    def test_config_keeps_the_project_name_after_the_folder_is_renamed(self, tmp_path, monkeypatch, template):
        monkeypatch.delenv("UNSET", raising=False)
        create_project(_args("checkout$UNSET", path=str(tmp_path), template=template))
        moved = (tmp_path / "checkout$UNSET").rename(tmp_path / "test-script")

        config = Config(**resolve_config_file(load_project_yaml(str(moved / "config.yaml")), str(moved)))
        assert config.name == "checkout$UNSET"
        assert config.driver_sources
