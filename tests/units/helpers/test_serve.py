import os

import pytest

from optics_framework.common.session_store import STORE_ENV
from optics_framework.helper import serve


@pytest.fixture
def started(monkeypatch, tmp_path):
    """Start the server without binding a port; returns what uvicorn was asked to run."""
    asked = {}
    monkeypatch.setenv("OPTICS_HOME", str(tmp_path))
    monkeypatch.setenv(STORE_ENV, "")  # set, so that what the server writes is undone after the test
    monkeypatch.setattr(serve.uvicorn, "run", lambda app, **options: asked.update(options, app=app))
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *args, **kwargs: None)
    return asked


def test_several_workers_are_given_one_session_store(started, tmp_path):
    serve.run_uvicorn_server(workers=3)

    assert started["workers"] == 3
    assert os.environ[STORE_ENV] == str(tmp_path / "sessions")


def test_one_worker_keeps_its_sessions_in_memory(started):
    serve.run_uvicorn_server(workers=1)

    assert os.environ[STORE_ENV] == ""


def test_a_store_the_caller_named_is_kept(started, monkeypatch, tmp_path):
    monkeypatch.setenv(STORE_ENV, str(tmp_path / "mine"))

    serve.run_uvicorn_server(workers=3)

    assert os.environ[STORE_ENV] == str(tmp_path / "mine")


def test_a_blank_store_name_is_no_store_so_several_workers_still_share_one(started, monkeypatch, tmp_path):
    monkeypatch.setenv(STORE_ENV, "   ")

    serve.run_uvicorn_server(workers=2)

    assert os.environ[STORE_ENV] == str(tmp_path / "sessions")
