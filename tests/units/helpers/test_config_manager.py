from __future__ import annotations

import asyncio

import pytest
import yaml

from optics_framework.common.config_handler import config_from, load_project_yaml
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


def _raise_eof(*args, **kwargs):
    raise EOFError


def _mock_prompt_eof(monkeypatch, confirm=None):
    monkeypatch.setattr(config_manager.Confirm, "ask", confirm if confirm is not None else _raise_eof)
    monkeypatch.setattr("optics_framework.helper.project_config.prompt_project_config", _raise_eof)


def test_configure_at_eof_aborts_without_writing_when_no_config_exists(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "project"
    folder.mkdir()
    _mock_prompt_eof(monkeypatch)

    config_manager.configure(str(folder))

    out = capsys.readouterr().out
    assert "Aborted; no config written." in out
    assert "Unexpected error" not in out
    assert not (folder / "config.yaml").exists()


def test_configure_at_eof_at_the_confirm_leaves_an_existing_config_unchanged(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "project"
    folder.mkdir()
    config_path = folder / "config.yaml"
    config_path.write_text("name: keep\n", encoding="utf-8")
    _mock_prompt_eof(monkeypatch)

    config_manager.configure(str(folder))

    out = capsys.readouterr().out
    assert "Aborted; existing config left unchanged." in out
    assert config_path.read_text(encoding="utf-8") == "name: keep\n"


def test_configure_at_eof_after_agreeing_to_overwrite_leaves_an_existing_config_unchanged(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "project"
    folder.mkdir()
    config_path = folder / "config.yaml"
    config_path.write_text("name: keep\n", encoding="utf-8")
    _mock_prompt_eof(monkeypatch, confirm=lambda *args, **kwargs: True)

    config_manager.configure(str(folder))

    out = capsys.readouterr().out
    assert "Aborted; existing config left unchanged." in out
    assert config_path.read_text(encoding="utf-8") == "name: keep\n"
