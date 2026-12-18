import importlib.util
import os
import pathlib
import re

import pytest
from appium import webdriver as appium_webdriver
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard, server_metrics
from tests.units.fake_appium import AppiumServer

# the 501 test runs either way; the rest need the metrics extra
needs_extra = pytest.mark.skipif(importlib.util.find_spec("prometheus_client") is None,
                                 reason="needs the metrics extra")
PAGE = '<hierarchy><android.widget.TextView text="Welcome" bounds="[0,0][200,50]"/></hierarchy>'


def _sample(text: str, name: str, **labels: str) -> float:
    """The value of one sample in the exposition text, 0 when it is absent."""
    wanted = ",".join(f'{key}="{value}"' for key, value in sorted(labels.items()))
    for line in text.splitlines():
        match = re.fullmatch(rf"{name}(?:{{(.*)}})? (\S+)", line)
        if match and ",".join(sorted((match[1] or "").split(","))) == wanted:
            return float(match[2])
    return 0.0


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer({"current_package": "com.example.app"},
                                                                 page=PAGE).remote)
    # one portal for every request, so a session's event queue stays on the loop it was made on
    with TestClient(expose_api.app) as test_client:
        yield test_client


def _start(client) -> str:
    appium = {"url": "http://appium.test:4723", "capabilities": {"platformName": "Android"}}
    resp = client.post("/v1/sessions/start", json={"driver_sources": [{"appium": appium}],
                                                   "elements_sources": ["appium_find_element"]})
    assert resp.status_code == 200, resp.text
    return resp.json()["session_id"]


def _run(client, session_id: str, keyword: str, *params: str) -> int:
    resp = client.post(f"/v1/sessions/{session_id}/action", json={"mode": "keyword", "keyword": keyword,
                                                                   "params": list(params)})
    return resp.status_code


def test_first_choice_success_omits_fallback(client):
    session_id = _start(client)
    response = client.post(f"/v1/sessions/{session_id}/action", json={
        "mode": "keyword", "keyword": "Get Text", "params": [["//*[@text='Welcome']", "//*[@text='Missing']"]],
    })
    client.delete(f"/v1/sessions/{session_id}/stop")
    assert response.status_code == 200, response.text
    assert "fallback" not in response.json()


@needs_extra
def test_metrics_show_sessions_keywords_and_how_elements_were_found(client):
    before = client.get("/metrics").text
    session_id = _start(client)

    response = client.post(f"/v1/sessions/{session_id}/action", json={
        "mode": "keyword", "keyword": "Get Text", "params": [["//*[@text='Missing']", "//*[@text='Welcome']"]],
    })
    assert response.status_code == 200, response.text
    row, = response.json()["fallback"]
    assert (row["locator"], row["missed"][0]["locator"]) == ("//*[@text='Welcome']", "//*[@text='Missing']")
    assert _run(client, session_id, "Evaluate", "total", "1 +") >= 400
    assert _run(client, session_id, "No Such Keyword") >= 400
    during = client.get("/metrics")
    client.delete(f"/v1/sessions/{session_id}/stop")
    after = client.get("/metrics").text

    assert during.headers["content-type"].startswith("text/plain")
    text = during.text

    def grew(name: str, **labels: str) -> float:
        return _sample(text, name, **labels) - _sample(before, name, **labels)

    assert _sample(text, "optics_sessions_open") - _sample(after, "optics_sessions_open") == 1
    assert grew("optics_keyword_duration_seconds_count", keyword="get_text", result="pass") == 1
    assert grew("optics_keyword_duration_seconds_count", keyword="evaluate", result="fail") == 1
    assert grew("optics_keyword_located_total", keyword="get_text", strategy="XPath") == 1
    assert grew("optics_keyword_fallback_total", keyword="get_text") == 1
    assert grew("optics_locator_misses_total", keyword="get_text") == 1
    assert "Missing" not in text
    assert "no_such_keyword" not in text
    assert grew("optics_http_request_duration_seconds_count", route="/v1/sessions/{session_id}/action",
                method="POST", status="200") == 1
    assert session_id not in text
    assert _sample(text, "optics_build_info", version=expose_api.VERSION) == 1


@needs_extra
def test_a_keyword_that_logs_an_error_without_raising_counts_as_failed(client):
    session_id = _start(client)
    before = client.get("/metrics").text
    try:
        # Validate Screen with a non-integer timeout logs an error and returns False without raising.
        assert _run(client, session_id, "Validate Screen", "Welcome", "not-a-number") == 200
        after = client.get("/metrics").text
    finally:
        client.delete(f"/v1/sessions/{session_id}/stop")

    for result, grew in (("fail", 1), ("pass", 0)):
        labels = {"keyword": "validate_screen", "result": result}
        assert (_sample(after, "optics_keyword_duration_seconds_count", **labels)
                - _sample(before, "optics_keyword_duration_seconds_count", **labels)) == grew


@needs_extra
def test_metrics_need_the_api_token_like_every_other_route(monkeypatch, client):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret")

    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer s3cret"}).status_code == 200


@needs_extra
def test_any_http_verb_a_client_sends_lands_in_one_bounded_method_label(client):
    for verb in ("PROBE1", "PROBE2", "GET"):
        client.request(verb, "/")

    text = client.get("/metrics").text

    assert _sample(text, "optics_http_request_duration_seconds_count", route="/", method="other",
                   status="405") >= 2
    assert "PROBE" not in text


def test_metrics_without_the_extra_name_the_install_command(monkeypatch, client):
    monkeypatch.setattr(server_metrics, "_instruments", None)

    resp = client.get("/metrics")

    assert (resp.status_code, resp.text) == (501, server_metrics.INSTALL_HINT)


@needs_extra
def test_workers_share_a_new_folder_inside_the_one_set_which_goes_when_they_end(monkeypatch, tmp_path):
    monkeypatch.setenv(server_metrics.ENV_MULTIPROC_DIR, str(tmp_path))
    (tmp_path / "counter_1.db").write_bytes(b"")  # left by an earlier run, whose counts must not add to these

    with server_metrics.shared_by_workers() as folder:
        shared = pathlib.Path(os.environ[server_metrics.ENV_MULTIPROC_DIR])
        assert (shared, shared.parent, list(shared.iterdir())) == (pathlib.Path(folder), tmp_path, [])

    assert os.environ[server_metrics.ENV_MULTIPROC_DIR] == str(tmp_path)
    assert not shared.exists()
