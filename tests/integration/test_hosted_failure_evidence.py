"""Retrieve a real Chrome keyword failure after stopping a REST session."""

import json

import httpx
import pytest

from optics_framework.common import expose_api
from tests.integration.test_locator_checks import chrome, site  # noqa: F401 - shared fixtures
from tests.integration.test_workspace_stream import serving

pytestmark = pytest.mark.black_box
OWNER = {"Authorization": "Bearer synthetic-owner"}
OTHER = {"Authorization": "Bearer synthetic-other"}


@pytest.mark.parametrize(("keyword", "params", "code"), [
    ("Assert Presence", ["css=#synthetic-missing", "1"], "E0201"),
    ("Launch App", ["http://127.0.0.1:1/synthetic-navigation"], "E0102"),
])
def test_owner_can_retrieve_chrome_keyword_sequence_after_stop(chrome, site, monkeypatch, keyword, params, code):  # noqa: F811 - shared pytest fixtures
    monkeypatch.setenv("OPTICS_FAILURE_EVIDENCE", "1")
    monkeypatch.setenv("OPTICS_API_TOKENS", "owner:synthetic-owner,other:synthetic-other")

    with serving(expose_api.app) as base, httpx.Client(base_url=base, headers=OWNER) as client:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"capabilities": {"headless": True, "channel": "chrome"}}}],
            "elements_sources": ["playwright_find_element", "playwright_page_source"],
            "failure_evidence": True,
        })
        started.raise_for_status()
        data = started.json()
        session, ref = data["session_id"], data["failure_evidence_ref"]
        endpoint = f"/v1/failure-evidence/{ref}"
        try:
            assert client.get(endpoint).status_code == 404
            ready = client.post(f"/v1/sessions/{session}/action", json={
                "mode": "keyword", "keyword": "Launch App", "params": [f"{site}/state.html?synthetic-url"],
            })
            ready.raise_for_status()
            failed = client.post(f"/v1/sessions/{session}/action", json={"mode": "keyword", "keyword": keyword, "params": params})
            assert failed.json()["detail"]["code"] == code
        finally:
            client.delete(f"/v1/sessions/{session}/stop").raise_for_status()
        reply = client.get(endpoint)
        reply.raise_for_status()
        assert reply.headers["Cache-Control"] == "no-store"
        steps = reply.json()["steps"]
        assert [(step["keyword"], step["status"], step["error_code"]) for step in steps] == [
            ("launch_app", "success", None), ("_".join(keyword.lower().split()), "failed", code),
        ]
        assert "synthetic" not in json.dumps(steps)
        denied = client.get(endpoint, headers=OTHER)
        unknown = client.get("/v1/failure-evidence/" + "0" * 32, headers=OTHER)
        assert (denied.status_code, denied.content) == (404, unknown.content)
