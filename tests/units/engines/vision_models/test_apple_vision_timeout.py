"""Bound native Vision reads using a gated SDK boundary on every CI platform."""
import importlib.util
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from optics_framework.common.error import Code, OpticsError


@pytest.fixture
def vision(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    workers, pool_threads, sdk_threads = [], [], []
    state = SimpleNamespace(block=False, failure=None, calls=0)

    @contextmanager
    def pool():
        pool_threads.append(threading.get_ident())
        yield

    candidate = SimpleNamespace(string=lambda: "Continue", confidence=lambda: 0.9)
    observation = SimpleNamespace(boundingBox=lambda: ((0.1, 0.2), (0.5, 0.3)), topCandidates_=lambda n: [candidate])

    def request():
        sdk_threads.append(threading.get_ident())
        return SimpleNamespace(setRecognitionLevel_=Mock(), setRecognitionLanguages_=Mock(),
                               setUsesLanguageCorrection_=Mock(), results=lambda: [observation])

    def perform(requests, error):
        state.calls += 1
        workers.append(threading.current_thread())
        sdk_threads.append(threading.get_ident())
        entered.set()
        if state.block:
            release.wait()
        if state.failure:
            raise state.failure
        return True, None

    modules = {
        "objc": SimpleNamespace(autorelease_pool=pool),
        "Foundation": SimpleNamespace(NSData=SimpleNamespace(dataWithBytes_length_=lambda data, size: data)),
        "Vision": SimpleNamespace(VNRequestTextRecognitionLevelAccurate=1, VNRequestTextRecognitionLevelFast=0,
                                  VNRecognizeTextRequest=SimpleNamespace(alloc=lambda: SimpleNamespace(init=request)),
                                  VNImageRequestHandler=SimpleNamespace(alloc=lambda: SimpleNamespace(
                                      initWithData_options_=lambda data, options: SimpleNamespace(performRequests_error_=perform)))),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).resolve().parents[4] / "optics_framework/engines/vision_models/ocr_models/apple_vision.py"
    spec = importlib.util.spec_from_file_location("_apple_vision_timeout_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    state.engine = lambda **caps: module.AppleVisionHelper({"capabilities": caps})
    state.entered, state.release = entered, release
    state.workers, state.pool_threads, state.sdk_threads = workers, pool_threads, sdk_threads
    yield state
    release.set()
    for worker in workers:
        if worker is not threading.current_thread():
            worker.join(2)


FRAME = np.zeros((100, 200, 3), dtype=np.uint8)


def blocked_lookup(vision, timeout_s=0.05):
    vision.block = True
    engine = vision.engine(timeout_s=timeout_s)
    done, outcome = threading.Event(), []

    def call():
        try:
            outcome.append(engine.detect_text(FRAME))
        except Exception as error:
            outcome.append(error)
        finally:
            done.set()

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    assert vision.entered.wait(2), "native Vision was not called"
    return engine, done, outcome, caller


def test_apple_vision_times_out_a_blocked_native_read(vision):
    started = time.monotonic()
    _, done, outcome, caller = blocked_lookup(vision)
    try:
        assert done.wait(1), "a blocked native call hung the OCR caller"
        assert isinstance(outcome[0], OpticsError)
        assert outcome[0].code == Code.E0401
        assert "apple_vision" in str(outcome[0])
        assert "0.05" in str(outcome[0])
        assert time.monotonic() - started < 1.5
        assert vision.workers[0].daemon
    finally:
        vision.release.set()
        caller.join(2)


def test_apple_vision_refuses_another_read_while_native_is_stuck(vision):
    engine, done, _, caller = blocked_lookup(vision)
    try:
        assert done.wait(1), "the first OCR caller did not time out"
        next_frame = FRAME + 1
        with pytest.raises(OpticsError, match="still running") as busy:
            engine.detect_text(next_frame)
        assert busy.value.code == Code.E0401
        assert vision.calls == 1
    finally:
        vision.release.set()
        caller.join(2)
        for worker in vision.workers:
            worker.join(2)
    vision.block = False
    assert engine.detect_text(FRAME + 2)[0] == "Continue"
    assert vision.calls == 2


def test_apple_vision_rejects_overlapping_read_before_first_times_out(vision):
    engine, done, outcome, caller = blocked_lookup(vision, timeout_s=5.0)
    next_frame = FRAME + 1
    try:
        started = time.monotonic()
        with pytest.raises(OpticsError, match="still running") as busy:
            engine.detect_text(next_frame)
        assert busy.value.code == Code.E0401
        assert time.monotonic() - started < 1.0
        assert not done.is_set()
        assert vision.calls == 1
    finally:
        vision.release.set()
        caller.join(2)
        for worker in vision.workers:
            worker.join(2)
    assert outcome
    assert outcome[0][0] == "Continue"
    # Cached hit for FRAME still returns without invoking Vision again.
    assert engine.detect_text(FRAME)[0] == "Continue"
    assert vision.calls == 1


@pytest.mark.parametrize("timeout", [0, -1, True, None, "soon", "0.1", float("nan"), float("inf"), 1e100, 10**500])
def test_apple_vision_rejects_invalid_timeout(vision, timeout):
    with pytest.raises(OpticsError, match="timeout_s") as invalid:
        vision.engine(timeout_s=timeout)
    assert invalid.value.code == Code.E0501


def test_apple_vision_happy_path_keeps_native_objects_on_the_worker(vision):
    assert vision.engine().detect_text(FRAME) == (
        "Continue", [([(20, 50), (120, 50), (120, 80), (20, 80)], "Continue", 0.9)],
    )
    assert vision.pool_threads == vision.sdk_threads[:1]
    assert set(vision.sdk_threads) == set(vision.pool_threads)
    assert vision.pool_threads[0] != threading.get_ident()


def test_apple_vision_propagates_native_errors_and_can_retry(vision):
    engine = vision.engine()
    vision.failure = ValueError("native failure")
    with pytest.raises(ValueError, match="native failure"):
        engine.detect_text(FRAME)
    vision.failure = None
    assert engine.detect_text(FRAME)[0] == "Continue"
