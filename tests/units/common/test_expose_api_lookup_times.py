"""``execute_keyword`` reports the seconds each locate strategy spent looking."""
import asyncio
from types import SimpleNamespace

import pytest

from optics_framework.common import expose_api, keyword_outcome
from optics_framework.common.logging_config import internal_logger


class TextElementStrategy:
    """Named like the real strategy so keyword_outcome labels it ``Text``."""


class _Engine:
    def __init__(self, _session_manager):
        pass

    async def execute(self, params):
        if params.keyword == "press_element":
            await asyncio.to_thread(keyword_outcome.timed, TextElementStrategy(), 0.4123)
        if params.keyword == "get_text":
            internal_logger.error("logged, not raised")
            keyword_outcome.acted(TextElementStrategy())
        return "ok"


@pytest.fixture
def serve(monkeypatch):
    session = SimpleNamespace(
        elements=None, event_queue=asyncio.Queue(), request_template_overrides={}, devices={}, request_lock=asyncio.Lock(),
    )
    keywords = SimpleNamespace(
        keyword_map={"press_element": lambda element: None, "get_text": lambda: None},
        action_keyword=SimpleNamespace(_start_popup_run=lambda: None),
    )
    monkeypatch.setattr(expose_api, "_caller_session", lambda sid: session)
    monkeypatch.setattr(expose_api, "build_keywords", lambda _session: keywords)
    monkeypatch.setattr(expose_api, "ExecutionEngine", _Engine)

    def run(keyword, params):
        request = expose_api.ExecuteRequest(mode=expose_api.MODE_KEYWORD, keyword=keyword, params=params)
        return asyncio.run(expose_api.execute_keyword("s1", request))
    return run


def test_the_response_lists_the_seconds_each_strategy_looked(serve):
    response = serve("press_element", ["btn"])
    assert response.lookup_s == {"Text": 0.412}
    assert response.model_dump()["data"] == {"result": "ok"}


def test_the_response_has_no_lookup_when_the_keyword_looked_for_nothing(serve):
    assert serve("get_text", []).lookup_s is None


def test_a_caller_capture_still_sees_the_error_and_strategy_of_the_keyword(serve):
    with keyword_outcome.capture() as outcome:
        serve("get_text", [])
    assert (outcome.silent, outcome.strategy) == ("logged, not raised", "Text")
