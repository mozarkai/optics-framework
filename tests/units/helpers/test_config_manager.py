from __future__ import annotations

import asyncio

import pytest
import yaml

from optics_framework.common.config_handler import ProjectYamlError, config_from, load_project_yaml
from optics_framework.common.error import Code
from optics_framework.helper import config_manager

BROWSER = {"playwright": {"enabled": True, "capabilities": {}}}
FINDER = {"playwright_find_element": {"enabled": True, "capabilities": {}}}


class TestEditorSetsAnUnsetField:
    @pytest.mark.parametrize("field, written, entered, reason", [
        ("permissions", {"permissions": {"camera": "allow"}}, "{camera: maybe}", "Input should be 'allow' or 'deny'"),
        ("driver_sources", {"devices": {"PH1": {"driver_sources": [BROWSER]}}}, "['playwright']",
         "playwright is enabled beside a devices block"),
    ], ids=["field type", "a driver beside a devices block"])
    async def test_editor_shows_why_it_refuses_a_value_and_keeps_the_old_one(self, tmp_path, field, written, entered, reason):
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(written), encoding="utf-8")
        app = config_manager.ProjectConfigTUI(str(tmp_path))
        async with app.run_test() as pilot:
            app.query_one("#config-list").index = app.options.index(field)
            await pilot.press("space")
            app.query_one("#edit-input").value = entered
            await pilot.press("enter")
            assert reason in str(app.screen.query_one(".error-message").render())
            await pilot.click("#ok")
            await pilot.press("s")

        saved = config_from(load_project_yaml(str(tmp_path / "config.yaml")))
        assert getattr(saved, field) == getattr(config_from(written), field)

    @pytest.mark.parametrize("written, saved_devices", [
        ({}, None),
        ({"devices": {"PH1": {"driver_sources": [BROWSER], "element_sources": [FINDER], "values": {"username": "$RIDER"}}}},
         {"PH1": {"driver_sources": [BROWSER], "elements_sources": [FINDER], "values": {"username": "$RIDER"}}}),
        ({"driver_sources": [BROWSER], "devices": {"PH1": {"driver_sources": [BROWSER]}}}, {"PH1": {"driver_sources": [BROWSER]}}),
    ], ids=["a config without devices", "a devices block", "a devices block that the config refuses"])
    async def test_a_save_keeps_the_devices_block_and_adds_none(self, tmp_path, written, saved_devices):
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"log_level": "INFO"} | written), encoding="utf-8")
        app = config_manager.ProjectConfigTUI(str(tmp_path))
        async with app.run_test() as pilot:
            app.query_one("#config-list").index = app.options.index("name")
            await pilot.press("space", *"ride_suite", "enter", "s")

        assert load_project_yaml(str(tmp_path / "config.yaml")).get("devices") == saved_devices


def _editor_setting(field, value):
    async def drive(app):
        async with app.run_test() as pilot:
            app.query_one("#config-list").index = app.options.index(field)
            await pilot.press("space")
            app.query_one("#edit-input").value = value
            await pilot.press("enter", "s")
    return lambda app: asyncio.run(drive(app))


class TestConfigureOpensAConfigWithABadValue:
    def test_edit_warns_then_saves_the_bad_value_as_written(self, tmp_path, monkeypatch, capsys):
        permissions = {"camera": "[/]"}
        shown = "permissions.camera: Input should be 'allow' or 'deny' (got '[/]')"
        path = tmp_path / "config.yaml"
        path.write_text(f"log_level: INFO\npermissions: {permissions}\n", encoding="utf-8")
        monkeypatch.setattr(config_manager.ProjectConfigTUI, "run", _editor_setting("name", "checkout_suite"))
        config_manager.configure(str(tmp_path), edit=True)
        warning = capsys.readouterr().err
        assert "E0501" in warning
        assert shown in " ".join(warning.split())
        saved = load_project_yaml(str(path))
        assert (saved["name"], saved["permissions"]) == ("checkout_suite", permissions)

    def test_edit_repairs_the_bad_value(self, tmp_path, monkeypatch):
        path = tmp_path / "config.yaml"
        path.write_text("permissions: {'camera': '[/]'}\n", encoding="utf-8")
        monkeypatch.setattr(config_manager.ProjectConfigTUI, "run", _editor_setting("permissions", "{camera: allow}"))
        config_manager.configure(str(tmp_path), edit=True)
        assert load_project_yaml(str(path))["permissions"] == {"camera": "allow"}


@pytest.mark.parametrize("levels", [1000, 5000])
def test_a_project_yaml_that_nests_too_deep_is_refused_not_skipped(tmp_path, levels):
    path = tmp_path / "api.yaml"
    path.write_text("x: " + "[" * levels + "]" * levels + "\n", encoding="utf-8")
    name = str(path)

    with pytest.raises(ProjectYamlError, match="nests too deep") as refused:
        load_project_yaml(name)
    assert refused.value.code == Code.E0501
    assert isinstance(refused.value, yaml.YAMLError)


def test_the_editor_refuses_a_config_that_nests_too_deep_instead_of_opening_defaults(tmp_path):
    (tmp_path / "config.yaml").write_text("x: " + "[" * 1000 + "]" * 1000 + "\n", encoding="utf-8")
    folder = str(tmp_path)

    with pytest.raises(ProjectYamlError, match="nests too deep"):
        config_manager._load_project_config(folder)


@pytest.mark.parametrize("text", ["project_name: [unclosed\n", "- just\n- a list\n"])
def test_the_editor_warns_about_a_config_it_cannot_read_and_will_not_save_over_it(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    loaded = config_manager._load_project_config(str(tmp_path))
    assert loaded.unreadable
    assert "could not be read" in loaded.warning

    editor = config_manager.ProjectConfigTUI(str(tmp_path))
    with pytest.raises(OSError, match="left unchanged"):
        editor._save_to_disk()
    assert path.read_text(encoding="utf-8") == text


def test_a_readable_config_is_not_flagged_unreadable(tmp_path):
    (tmp_path / "config.yaml").write_text("project_name: demo\n", encoding="utf-8")
    assert not config_manager._load_project_config(str(tmp_path)).unreadable
