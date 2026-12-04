import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import SessionState, SessionStatus
from optics_framework.common.session_manager import InMemorySessionStore, SessionManager
from tests.integration.desktop.support import driver_config, eventually, runs

pytestmark = pytest.mark.black_box


def test_live_appium_migrate_and_strict_reattach(host, desktop, tmp_path, monkeypatch):
    cfg = Config(
        **driver_config(host, desktop.editor),
        execution_output_path=str(Path(tmp_path) / "out"),
    )
    store = InMemorySessionStore()
    manager_a = SessionManager(store=store, instance_id="desktop-inst-a")
    manager_b = SessionManager(store=store, instance_id="desktop-inst-b")

    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setattr(expose_api, "session_manager", manager_a)
    monkeypatch.setattr(expose_api, "_session_owners", {})
    monkeypatch.setattr(expose_api, "_starting", {})

    session_id = None
    detached_snapshot = None
    try:
        with TestClient(expose_api.app) as client_a:
            start_resp = client_a.post(
                "/v1/sessions/start",
                json={
                    "driver_sources": [
                        {
                            "appium": {
                                "enabled": True,
                                "url": host,
                                "capabilities": cfg.driver_sources[0]["appium"].capabilities,
                            }
                        }
                    ],
                    "elements_sources": [
                        {"appium_find_element": {"enabled": True}},
                        {"appium_page_source": {"enabled": True}},
                        {"appium_screenshot": {"enabled": True}},
                    ],
                },
            )
            assert start_resp.status_code == 200, start_resp.text
            started = start_resp.json()
            session_id = started["session_id"]
            original_driver_id = started["driver_id"]
            assert original_driver_id

            enter_resp = client_a.post(
                f"/v1/sessions/{session_id}/action",
                json={
                    "mode": "keyword",
                    "keyword": "enter_text",
                    "params": [desktop.field, "live reattach check"],
                },
            )
            assert enter_resp.status_code == 200, enter_resp.text

            mig_resp = client_a.post(f"/v1/sessions/{session_id}/migrate")
            assert mig_resp.status_code == 200, mig_resp.text
            detached_payload = mig_resp.json()
            detached_snapshot = SessionState(**detached_payload)
            assert detached_snapshot.status == SessionStatus.DETACHED
            assert detached_snapshot.driver_binding.migratable is True
            assert detached_snapshot.driver_binding.reattach_params.get("reattach_handle") == original_driver_id
            assert session_id not in manager_a.sessions

        monkeypatch.setattr(expose_api, "session_manager", manager_b)
        with TestClient(expose_api.app) as client_b:
            imp_resp = client_b.post("/v1/sessions/import", json=detached_payload)
            assert imp_resp.status_code == 200, imp_resp.text
            imported = imp_resp.json()
            assert imported["session_id"] == session_id
            assert imported["driver_id"] == original_driver_id

            get_text_resp = client_b.post(
                f"/v1/sessions/{session_id}/action",
                json={"mode": "keyword", "keyword": "get_text", "params": [desktop.field]},
            )
            assert get_text_resp.status_code == 200, get_text_resp.text
            assert get_text_resp.json()["data"]["result"] == "live reattach check"

            src_resp = client_b.get(f"/v1/sessions/{session_id}/source")
            assert src_resp.status_code == 200, src_resp.text
            assert "live reattach check" in src_resp.json()["data"]["page_source"]

            shot_resp = client_b.get(f"/v1/sessions/{session_id}/screenshot")
            assert shot_resp.status_code == 200, shot_resp.text
            assert base64.b64decode(shot_resp.json()["data"]["result"]).startswith(b"\x89PNG")

            stop_resp = client_b.delete(f"/v1/sessions/{session_id}/stop")
            assert stop_resp.status_code == 200, stop_resp.text
            eventually(lambda: not runs(host, desktop.editor_name))

        with pytest.raises(OpticsError) as dead_err:
            manager_b.create_session_from_state(detached_snapshot)
        assert dead_err.value.code == Code.E0105
    finally:
        for mgr in (manager_a, manager_b):
            if session_id and session_id in mgr.sessions:
                try:
                    mgr.terminate_session(session_id)
                except Exception:
                    pass
