"""Root test configuration shared across the whole suite."""
from __future__ import annotations

import os
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from optics_framework.common import logging_config
from optics_framework.common.config_handler import Config
from optics_framework.common.models import ElementData
from optics_framework.common.session_manager import SessionManager
from optics_framework.helper.cli import main
from tests.mock_servers.single_server import start_server

_BOX_MARKERS = {"white_box", "black_box", "hybrid"}


def pytest_collection_modifyitems(config, items):
    """Tag unmarked unit tests ``white_box`` based on their location."""
    for item in items:
        path = str(item.fspath).replace("\\", "/")
        if "/tests/units/" not in path:
            continue
        if not any(m.name in _BOX_MARKERS for m in item.iter_markers()):
            item.add_marker(pytest.mark.white_box)


@pytest.fixture(scope="session")
def chromium():
    """Skip a test that drives a browser when Playwright has no Chromium; in CI a missing browser is an error."""
    playwright_api = pytest.importorskip("playwright.sync_api")
    try:
        with playwright_api.sync_playwright() as playwright:
            playwright.chromium.launch(headless=True).close()
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


@pytest.fixture
def cli(monkeypatch, capfd):
    """Run the optics CLI in this process, as a shell would: arguments in, exit code and output back."""
    monkeypatch.setenv("COLUMNS", "300")

    def run(*args: str) -> subprocess.CompletedProcess:
        monkeypatch.setattr(sys, "argv", ["optics", *args])
        monkeypatch.setenv("OPTICS_NO_UPDATE_CHECK", "1")
        capfd.readouterr()
        try:
            main()
            code = 0
        except SystemExit as stop:
            code = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
            if isinstance(stop.code, str):
                print(stop.code, file=sys.stderr)
        out = capfd.readouterr()
        return subprocess.CompletedProcess(["optics", *args], code, out.out, out.err)

    return run


@pytest.fixture(autouse=True)
def _optics_home(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("OPTICS_HOME", str(tmp_path_factory.mktemp("optics_home")))
    monkeypatch.setenv("OPTICS_NO_UPDATE_CHECK", "1")


@pytest.fixture(autouse=True)
def _no_secrets_from_other_tests(monkeypatch):
    for name in ("_config_secrets", "_unscoped_secrets", "_process_order"):
        monkeypatch.setattr(logging_config, name, getattr(logging_config, name))
    logging_config._active_secrets.set(None)


@pytest.fixture(autouse=True)
def _reset_sse_shutdown_flag():
    # sse-starlette 3.4.11 sets AppStatus.should_exit process-wide when any uvicorn.Server exits,
    # cancelling later SSE streams in the same xdist worker.
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    yield
    AppStatus.should_exit = False


def set_home(monkeypatch, path) -> None:
    """Point the user's home directory at ``path`` on every platform.

    ``os.path.expanduser`` ignores HOME on Windows — it reads USERPROFILE, then
    HOMEDRIVE/HOMEPATH — so patching HOME alone leaves the runner's real home in
    play and tests silently assert against it."""
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))


def wait_until(check: Callable[[], Any], *, timeout: float = 5.0, what: str = "condition") -> Any:
    """Poll ``check`` until it returns a truthy value; fail with ``what`` after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= deadline:
            pytest.fail(f"timed out after {timeout:g}s waiting for {what}")
        time.sleep(0.05)


@pytest.fixture
def pt_app_session():
    with create_pipe_input() as pipe_input:
        with create_app_session(input=pipe_input, output=DummyOutput()):
            yield


@pytest.fixture
def driverless_session():
    """Makes real sessions that drive nothing, each with the elements given; they end with the test."""
    manager = SessionManager()

    def make(elements=None):
        return manager.get_session(manager.create_session(Config(), None, None, elements or ElementData(), None))

    yield make
    manager.terminate_all()


@pytest.fixture(scope="session")
def mock_api_server():
    server = start_server()
    try:
        yield server.base_url
    finally:
        server.stop()
