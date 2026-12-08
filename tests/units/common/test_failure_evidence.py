import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from optics_framework.common import failure_evidence as evidence, keyword_outcome
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

OWNER = ("rest", "alice")
OTHER = ("rest", "bob")


@pytest.fixture
def store(monkeypatch):
    # A test clock avoids sleeping and permits exact expiry assertions.
    now = [0.0]
    store = evidence.Store(limit=2, ttl=5, clock=lambda: now[0])
    monkeypatch.setattr(evidence, "store", store)
    return store, now


def _failure(capture, code=Code.E0201):
    error = OpticsError(code, "synthetic-exception")
    with pytest.raises(OpticsError, match=code.value):  # NOSONAR exercise both capture contexts
        with capture.keyword("press_element"), evidence.attempt():
            raise error


def test_artifact_is_bounded_and_only_serializes_completed_outcomes(store):
    retained, _ = store
    capture = evidence.Capture(OWNER)
    for _ in range(evidence.HISTORY):
        with capture.keyword("launch_app"), evidence.attempt():
            pass
    with capture.keyword("press_element"):
        with pytest.raises(OpticsError, match="synthetic-locator"):  # NOSONAR exercise the fallback attempt context
            with evidence.attempt():
                raise OpticsError(Code.E0201, "synthetic-locator")
        with evidence.attempt():
            outcome = keyword_outcome.current()
            outcome.lookup_s.update({"Text": 0.024, "synthetic-label": 3, "OCR": float("inf")})
            outcome.strategy = "Text"
            internal_logger.error("synthetic-log")
    _failure(capture, Code.E0102)
    _failure(capture, Code.E0201)
    capture.close()

    artifact = retained.get(capture.ref, OWNER)
    assert artifact["version"] == 1
    assert artifact["omitted_steps"] == 2
    assert len(artifact["steps"]) == evidence.HISTORY
    assert artifact["steps"][-2:] == [
        {"keyword": "press_element", "status": "success", "error_code": None, "strategy": "Text",
         "lookup_ms": {"Text": 24}, "attempts": [
             {"status": "failed", "error_code": "E0201"}, {"status": "success", "error_code": None},
         ]},
        {"keyword": "press_element", "status": "failed", "error_code": "E0102", "strategy": None,
         "lookup_ms": {}, "attempts": [{"status": "failed", "error_code": "E0102"}]},
    ]


def test_capacity_expiry_restart_and_owner_are_independent_of_live_session(store):
    retained, now = store
    captures = [evidence.Capture(OWNER) for _ in range(3)]
    for capture in captures:
        _failure(capture)
        capture.close()
    ref = captures[-1].ref
    assert retained.get(captures[0].ref, OWNER) is None
    assert retained.get(ref, OTHER) is None
    assert retained.get(ref, ("mcp", "alice")) is None
    assert evidence.Store().get(ref, OWNER) is None

    with ThreadPoolExecutor(max_workers=4) as pool:
        copies = list(pool.map(lambda _: retained.get(ref, OWNER), range(32)))
    assert copies[0] is not None
    assert all(record == copies[0] for record in copies)
    copies[0]["steps"].clear()
    assert retained.get(ref, OWNER)["steps"]
    now[0] = 5.0
    assert retained.get(ref, OWNER) is None


@pytest.mark.asyncio
async def test_cancelled_attempt_and_ended_capture_cannot_publish(store):
    retained, _ = store
    capture = evidence.Capture(OWNER)
    entered = asyncio.Event()

    async def keyword():
        with capture.keyword("launch_app"), evidence.attempt():
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(keyword())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _failure(capture)
    assert [step["keyword"] for step in retained.get(capture.ref, OWNER)["steps"]] == ["press_element"]

    ended = evidence.Capture(OWNER)
    with pytest.raises(OpticsError, match="E0201"):  # NOSONAR close the capture while its keyword runs
        with ended.keyword("press_element"), evidence.attempt():
            ended.close()
            raise OpticsError(Code.E0201)
    assert retained.get(ended.ref, OWNER) is None


def test_diagnostic_storage_failure_keeps_original_keyword_error(store, monkeypatch):
    retained, _ = store

    def unavailable(*_args):
        raise RuntimeError("synthetic-store-failure")

    monkeypatch.setattr(retained, "put", unavailable)
    capture = evidence.Capture(OWNER)
    _failure(capture)
    assert retained.get(capture.ref, OWNER) is None


def test_only_strict_consumer_treats_silent_error_as_terminal(store):
    retained, _ = store
    regular, strict = evidence.Capture(OWNER), evidence.Capture(OWNER)
    with regular.keyword("get_text"):
        internal_logger.error("synthetic-log")
    assert retained.get(regular.ref, OWNER) is None
    with keyword_outcome.capture(silent_fails=True) as outcome, strict.keyword("get_text"):
        internal_logger.error("synthetic-log")
    assert outcome.silent == "synthetic-log"
    assert retained.get(strict.ref, OWNER)["steps"][-1]["error_code"] == "E0401"
