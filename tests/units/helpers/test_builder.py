"""Tests for Visual Builder CSV/YAML suite round-trip sync and CLI registration."""
from __future__ import annotations

import subprocess
import sys

import pytest

from optics_framework.helper.builder import (
    BuilderStep,
    BuilderSuite,
    load_suite_from_project,
    save_suite_to_project,
    sync_status,
)


@pytest.mark.parametrize("fmt", ["yaml", "csv"])
def test_builder_suite_round_trips_yaml_and_csv_through_project_readers(tmp_path, fmt):
    suite = BuilderSuite(
        format=fmt,
        test_cases={"Checkout": ["Open Store", "Sign In"]},
        modules={
            "Open Store": [BuilderStep(keyword="Launch App", params=["https://shop.example"])],
            "Sign In": [
                BuilderStep(keyword="Enter Text", params=["${email_field}", "ava@example.com"]),
                BuilderStep(keyword="Press Element", params=["${sign_in_btn}"]),
                BuilderStep(keyword="Assert Text", params=["#welcome", "Welcome back"]),
            ],
        },
        elements={
            "email_field": ["css=#email", "Email"],
            "sign_in_btn": ['css=[data-testid="submit"]', "Sign in"],
        },
    )

    saved = save_suite_to_project(suite, str(tmp_path))
    assert len(saved["saved_files"]) == 3
    assert sync_status(suite)["status"] == "in_sync"

    reloaded = load_suite_from_project(str(tmp_path))
    assert reloaded.format == fmt
    assert reloaded.test_cases == {"Checkout": ["Open Store", "Sign In"]}
    assert reloaded.elements == suite.elements
    assert [(s.keyword, s.params) for s in reloaded.modules["Sign In"]] == [
        ("Enter Text", ["${email_field}", "ava@example.com"]),
        ("Press Element", ["${sign_in_btn}"]),
        ("Assert Text", ["#welcome", "Welcome back"]),
    ]


def test_switching_format_and_saving_replaces_previous_format_files(tmp_path):
    suite = BuilderSuite(
        format="yaml",
        test_cases={"Flow": ["Step One"]},
        modules={"Step One": [BuilderStep(keyword="Launch App", params=["https://example.com"])]},
        elements={"btn": ["css=#go"]},
    )
    save_suite_to_project(suite, str(tmp_path))
    assert (tmp_path / "modules" / "modules.yaml").is_file()

    suite.format = "csv"
    save_suite_to_project(suite, str(tmp_path), force=True)
    assert not (tmp_path / "modules" / "modules.yaml").exists()
    assert (tmp_path / "modules" / "modules.csv").is_file()
    assert load_suite_from_project(str(tmp_path)).format == "csv"


def test_put_suite_allows_clearing_modules_and_test_cases():
    from fastapi.testclient import TestClient

    from optics_framework.common import expose_api
    from optics_framework.common.config_handler import Config

    sid = expose_api.session_manager.create_session(Config(), None, None, None, None)
    try:
        with TestClient(expose_api.app) as client:
            resp = client.put(
                f"/v1/builder/sessions/{sid}/suite",
                json={"format": "yaml", "test_cases": {}, "modules": {}, "elements": {}},
            )
            assert resp.status_code == 200
            body = resp.json()["suite"]
            assert body["test_cases"] == {}
            assert body["modules"] == {}
    finally:
        expose_api.session_manager.terminate_session(sid)


def test_optics_builder_cli_help_lists_options():
    proc = subprocess.run(
        [sys.executable, "-m", "optics_framework.helper.cli", "builder", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--no-browser" in proc.stdout
    assert "--port" in proc.stdout
