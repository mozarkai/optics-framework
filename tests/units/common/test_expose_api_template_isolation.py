import asyncio
import pathlib
import types

import pytest

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.expose_api import ExecuteRequest

session_manager = expose_api.session_manager


@pytest.mark.asyncio
async def test_concurrent_requests_keep_their_own_template_overrides(monkeypatch):
    session_id = session_manager.create_session(Config(), None, None, None, None)
    session = session_manager.get_session(session_id)
    request_a_ready = asyncio.Event()
    request_b_done = asyncio.Event()
    path_a = []
    bytes_a = []

    class Keywords:
        action_keyword = types.SimpleNamespace(_start_popup_run=lambda: None)
        keyword_map = {"press_element": lambda: None}

    monkeypatch.setattr(expose_api, "build_keywords", lambda _session: Keywords())
    monkeypatch.setattr(expose_api, "_decode_template_base64", lambda value: value.encode())

    async def fake_execute(engine, sid, keyword, params, method):
        if params == ["A"]:
            path = session._template_resolver.get_template_path("tpl")
            path_a.append(path)
            bytes_a.append(pathlib.Path(path).read_bytes())
            request_a_ready.set()
            await request_b_done.wait()
            return session._template_resolver.get_template_path("tpl")
        return "B"

    monkeypatch.setattr(expose_api, "_execute_keyword_with_fallback", fake_execute)

    try:
        request_a = ExecuteRequest(
            mode="keyword", keyword="Press Element", params=["A"], template_images={"tpl": "A"}
        )
        request_b = ExecuteRequest(
            mode="keyword", keyword="Press Element", params=["B"], template_images={"tpl": "B"}
        )

        task_a = asyncio.create_task(expose_api.execute_keyword(session_id, request_a))
        await request_a_ready.wait()
        assert path_a[0] is not None

        response_b = await expose_api.execute_keyword(session_id, request_b)
        assert response_b.data["result"] == "B"
        request_b_done.set()

        response_a = await task_a
        assert response_a.data["result"] == path_a[0]
        assert bytes_a[0] == b"A"
    finally:
        session_manager.terminate_session(session_id)
