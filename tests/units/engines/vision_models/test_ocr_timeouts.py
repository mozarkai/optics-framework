"""Shared timeout bounds across all OCR engines using gated SDK/network boundaries."""
from __future__ import annotations

import importlib.util
import logging
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import requests

from optics_framework.common import ocr_probe as ocr_probe_mod
from optics_framework.common import text_interface as text_interface_mod
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import (
    LogCaptureBuffer,
    internal_logger,
    register_marked_secret,
    use_secrets,
)
from optics_framework.common.ocr_probe import OcrProbe
from optics_framework.common.strategies import ImageDetectionStrategy, StrategyManager, TextDetectionStrategy
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneImages, PhoneOCR, PhoneSource

REPO_ROOT = Path(__file__).resolve().parents[4]
FRAME = np.zeros((100, 200, 3), dtype=np.uint8)
ALL_ENGINES = ("easyocr", "rapidocr", "pytesseract", "windows_ocr", "googlevision", "remote_ocr")
LOCAL_NP_ENGINES = ("easyocr", "rapidocr", "pytesseract")
STILL_RUNNING_TEXT = "still running"
BAD_TIMEOUT_VALUES = [
    True,
    False,
    float("nan"),
    float("inf"),
    float("-inf"),
    0,
    -1,
    threading.TIMEOUT_MAX + 1,
    "abc",
    "",
    None,
]


def _load_module(monkeypatch, rel_path: str, tag: str, modules: dict[str, object] | None = None):
    for mod_name, mod in (modules or {}).items():
        monkeypatch.setitem(sys.modules, mod_name, mod)
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(f"_ocr_timeout_{tag}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _call_in_thread(engine, frame):
    done, outcome = threading.Event(), []

    def call():
        try:
            outcome.append(engine.detect_text(frame))
        except Exception as error:
            outcome.append(error)
        finally:
            done.set()

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    return done, outcome, caller


def _waiting_for_slot(engine, frame):
    reached = threading.Event()
    budget = engine._read_wait_s
    engine._read_wait_s = lambda: (reached.set(), budget())[1]
    started = _call_in_thread(engine, frame)
    assert reached.wait(2), "second read never reached engine read slot"
    return started


def _make_gate():
    entered, release = threading.Event(), threading.Event()
    state = SimpleNamespace(
        block=False,
        delay_s=0.0,
        failure=None,
        detected_text="Continue",
        calls=0,
        sequence=[],
        workers=[],
        sdk_threads=[],
        seen_frames=[],
        after_release_frames=[],
        recorded_timeouts=[],
        entered=entered,
        release=release,
    )

    def gate(frame=None, *, timeout=None):
        state.calls += 1
        state.sequence.append("start")
        state.workers.append(threading.current_thread())
        state.sdk_threads.append(threading.get_ident())
        state.seen_frames.append(frame.copy() if isinstance(frame, np.ndarray) else frame)
        state.recorded_timeouts.append(timeout)
        entered.set()
        if state.block:
            release.wait()
        elif state.delay_s:
            threading.Event().wait(state.delay_s)
        state.after_release_frames.append(frame.copy() if isinstance(frame, np.ndarray) else frame)
        if state.failure is not None:
            raise state.failure
        state.sequence.append("end")

    return state, gate


def _stub_easyocr(monkeypatch, state, gate, tag):
    fake = SimpleNamespace(
        Reader=lambda _langs: SimpleNamespace(
            readtext=lambda img: (gate(img), [([[20, 20], [120, 20], [120, 60], [20, 60]], state.detected_text, 0.9)])[1]
        )
    )
    mod = _load_module(monkeypatch, "optics_framework/engines/vision_models/ocr_models/easyocr.py", f"easyocr_{tag}", {"easyocr": fake})
    return SimpleNamespace(
        name="easyocr",
        default_timeout_s=10.0,
        state=state,
        build=lambda caps=None: mod.EasyOCRHelper({"capabilities": caps} if caps is not None else None),
    )


def _stub_rapidocr(monkeypatch, state, gate, tag):
    fake_output = SimpleNamespace(boxes=[[[20, 20], [120, 20], [120, 60], [20, 60]]], txts=["Continue"], scores=[0.9])
    fake = SimpleNamespace(RapidOCR=lambda params=None: (lambda frame: (gate(frame), fake_output)[1]))
    mod = _load_module(monkeypatch, "optics_framework/engines/vision_models/ocr_models/rapidocr.py", f"rapidocr_{tag}", {"rapidocr": fake})
    return SimpleNamespace(
        name="rapidocr",
        default_timeout_s=10.0,
        state=state,
        build=lambda caps=None: mod.RapidOCRHelper({"capabilities": caps} if caps is not None else None),
    )


def _stub_pytesseract(monkeypatch, state, gate, tag):
    def image_to_data(img, config="", output_type=None, timeout=0):
        gate(img, timeout=timeout)
        return {"text": [state.detected_text], "left": [20], "top": [20], "width": [100], "height": [40], "conf": ["90"]}

    fake = SimpleNamespace(Output=SimpleNamespace(DICT="dict"), image_to_data=image_to_data)
    mod = _load_module(
        monkeypatch, "optics_framework/engines/vision_models/ocr_models/pytesseract.py", f"pytesseract_{tag}", {"pytesseract": fake}
    )
    return SimpleNamespace(
        name="pytesseract",
        default_timeout_s=10.0,
        state=state,
        module=mod,
        build=lambda caps=None: mod.PytesseractHelper({"capabilities": caps} if caps is not None else None),
    )


def _stub_windows_ocr(monkeypatch, state, gate, tag):
    win_result = SimpleNamespace(
        text_angle=0,
        lines=[SimpleNamespace(words=[SimpleNamespace(bounding_rect=SimpleNamespace(x=20, y=20, width=100, height=40), text="Continue")])],
    )

    @contextmanager
    def _create_bitmap(*_args):
        yield SimpleNamespace()

    def _recognize(_bitmap):
        return SimpleNamespace(get=lambda: (gate(), win_result)[1])

    fake_engine = lambda: SimpleNamespace(recognize_async=_recognize)  # noqa: E731
    modules = {
        "winrt": SimpleNamespace(),
        "winrt.windows": SimpleNamespace(),
        "winrt.windows.globalization": SimpleNamespace(Language=SimpleNamespace(is_well_formed=lambda _tag: True)),
        "winrt.windows.graphics": SimpleNamespace(),
        "winrt.windows.graphics.imaging": SimpleNamespace(
            BitmapPixelFormat=SimpleNamespace(BGRA8=0),
            SoftwareBitmap=SimpleNamespace(create_copy_from_buffer=_create_bitmap),
        ),
        "winrt.windows.media": SimpleNamespace(),
        "winrt.windows.media.ocr": SimpleNamespace(
            OcrEngine=SimpleNamespace(
                max_image_dimension=4096,
                try_create_from_user_profile_languages=fake_engine,
                is_language_supported=lambda _lang: True,
                try_create_from_language=lambda _lang: fake_engine(),
            )
        ),
    }
    mod = _load_module(
        monkeypatch, "optics_framework/engines/vision_models/ocr_models/windows_ocr.py", f"windows_ocr_{tag}", modules
    )
    return SimpleNamespace(
        name="windows_ocr",
        default_timeout_s=10.0,
        state=state,
        build=lambda caps=None: mod.WindowsOCRHelper({"capabilities": caps} if caps is not None else None),
    )


def _stub_googlevision(monkeypatch, state, gate, tag):
    box = SimpleNamespace(
        vertices=[SimpleNamespace(x=20, y=20), SimpleNamespace(x=120, y=20), SimpleNamespace(x=120, y=60), SimpleNamespace(x=20, y=60)]
    )
    entry = SimpleNamespace(description="Continue", bounding_poly=box)
    gv_response = SimpleNamespace(error=None, text_annotations=[entry, entry])

    def text_detection(image=None, timeout=None):
        gate(image, timeout=timeout)
        return gv_response

    client_options_mod = SimpleNamespace(ClientOptions=lambda api_key=None: SimpleNamespace(api_key=api_key))
    vision_mod = SimpleNamespace(Image=lambda content=b"": SimpleNamespace(content=content))
    vision_v1_mod = SimpleNamespace(ImageAnnotatorClient=lambda **_kw: SimpleNamespace(text_detection=text_detection))
    api_core_mod = SimpleNamespace(client_options=client_options_mod, __path__=[])
    cloud_mod = SimpleNamespace(vision=vision_mod, vision_v1=vision_v1_mod, __path__=[])
    modules = {
        "google": SimpleNamespace(api_core=api_core_mod, cloud=cloud_mod, __path__=[]),
        "google.api_core": api_core_mod,
        "google.api_core.client_options": client_options_mod,
        "google.cloud": cloud_mod,
        "google.cloud.vision": vision_mod,
        "google.cloud.vision_v1": vision_v1_mod,
    }
    mod = _load_module(
        monkeypatch, "optics_framework/engines/vision_models/ocr_models/googlevision.py", f"googlevision_{tag}", modules
    )
    return SimpleNamespace(
        name="googlevision",
        default_timeout_s=30.0,
        state=state,
        module=mod,
        build=lambda caps=None: mod.GoogleVisionHelper({"capabilities": caps} if caps is not None else None),
    )


def _stub_remote_ocr(monkeypatch, state, gate, tag):
    mod = _load_module(monkeypatch, "optics_framework/engines/vision_models/ocr_models/remote_ocr.py", f"remote_ocr_{tag}")
    payload_response = {
        "results": [{"text": "Continue", "bbox": [[20, 20], [120, 20], [120, 60], [20, 60]], "confidence": 0.9}]
    }

    def fake_post(remote_caller, name, url, *, payload, timeout):
        gate(payload, timeout=timeout)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload_response)

    monkeypatch.setattr(mod, "post_remote_endpoint", fake_post)
    return SimpleNamespace(
        name="remote_ocr",
        default_timeout_s=30.0,
        state=state,
        module=mod,
        build=lambda caps=None: mod.RemoteOCR({"url": "http://ocr.test", **({"capabilities": caps} if caps is not None else {})}),
    )


_BUILDERS = {
    "easyocr": _stub_easyocr,
    "rapidocr": _stub_rapidocr,
    "pytesseract": _stub_pytesseract,
    "windows_ocr": _stub_windows_ocr,
    "googlevision": _stub_googlevision,
    "remote_ocr": _stub_remote_ocr,
}


def _make_harness(engine_name: str, monkeypatch, tag: str = "main"):
    state, gate = _make_gate()
    item = _BUILDERS[engine_name](monkeypatch, state, gate, tag)
    item.monkeypatch = monkeypatch
    return item


def _freeze_until_entered(item):
    real_monotonic = time.monotonic
    base_t = real_monotonic()
    item.monkeypatch.setattr(
        text_interface_mod,
        "time",
        SimpleNamespace(monotonic=lambda: base_t if not item.state.entered.is_set() else real_monotonic()),
    )


def _join_all(state, *callers):
    state.release.set()
    for caller in callers:
        if caller is not None:
            caller.join(2)
    for worker in state.workers:
        if worker is not threading.current_thread():
            worker.join(2)


@pytest.fixture
def harness(request, monkeypatch):
    item = _make_harness(request.param, monkeypatch)
    yield item
    _join_all(item.state)


def _start_blocked(item, timeout_s=0.05):
    item.state.block = True
    _freeze_until_entered(item)
    engine = item.build({"timeout_s": timeout_s})
    done, outcome, caller = _call_in_thread(engine, FRAME)
    assert item.state.entered.wait(2), f"{item.name} worker did not enter SDK call"
    return engine, done, outcome, caller


@pytest.mark.parametrize("harness", ALL_ENGINES, indirect=True)
@pytest.mark.parametrize("timeout_s", [0.05, "0.05"], ids=["float", "numeric string"])
def test_engine_times_out_blocked_read(harness, timeout_s):
    started = time.monotonic()
    _, done, outcome, caller = _start_blocked(harness, timeout_s)
    try:
        assert done.wait(1), f"{harness.name} blocked caller hung"
        elapsed = time.monotonic() - started
        assert isinstance(outcome[0], OpticsError)
        assert outcome[0].code == Code.E0401
        assert harness.name in str(outcome[0])
        assert "0.05" in str(outcome[0])
        assert 0.04 <= elapsed < 1.0
        assert harness.state.workers[0].daemon
        assert harness.state.sdk_threads[0] != threading.get_ident()
    finally:
        _join_all(harness.state, caller)


@pytest.mark.parametrize("harness", ALL_ENGINES, indirect=True)
def test_engine_refuses_concurrent_read_while_worker_is_stuck(harness):
    engine, done, _, caller = _start_blocked(harness, timeout_s=0.05)
    refused_caller = None
    try:
        assert done.wait(1)
        started = time.monotonic()
        refused_done, refused, refused_caller = _call_in_thread(engine, FRAME + 1)
        assert refused_done.wait(1), f"{harness.name} busy caller hung"
        elapsed = time.monotonic() - started
        assert isinstance(refused[0], OpticsError)
        assert refused[0].code == Code.E0401
        assert STILL_RUNNING_TEXT in str(refused[0])
        assert elapsed < 0.05
        assert harness.state.calls == 1
    finally:
        _join_all(harness.state, caller, refused_caller)
    harness.state.block = False
    detected = engine.detect_text(FRAME + 2)
    assert detected[1][0][1] == "Continue"
    assert harness.state.calls == 2


@pytest.mark.parametrize("harness", ALL_ENGINES, indirect=True)
def test_overlapping_healthy_read_shares_one_budget(harness):
    harness.state.delay_s = 0.35
    engine = harness.build({"timeout_s": 0.45})
    first_done, first, first_caller = _call_in_thread(engine, FRAME)
    assert harness.state.entered.wait(2)
    started = time.monotonic()
    second_done, second, second_caller = _waiting_for_slot(engine, FRAME + 1)
    try:
        assert second_done.wait(2), f"{harness.name} overlapping read hung"
        waited = time.monotonic() - started
    finally:
        _join_all(harness.state, first_caller, second_caller)
    assert first_done.is_set()
    assert first[0][1][0][1] == "Continue"
    assert isinstance(second[0], OpticsError)
    assert second[0].code == Code.E0401
    assert waited < 0.65, f"{harness.name} spent {waited:.2f}s (> 1 budget)"


@pytest.mark.parametrize("harness", ALL_ENGINES, indirect=True)
def test_overlapping_fast_reads_wait_for_turn_and_succeed(harness):
    harness.state.block = True
    engine = harness.build({"timeout_s": 2.0})
    first_done, first, first_caller = _call_in_thread(engine, FRAME)
    assert harness.state.entered.wait(2)
    second_done, second, second_caller = _waiting_for_slot(engine, FRAME + 1)
    assert not first_done.is_set()
    try:
        harness.state.release.set()
        assert first_done.wait(2)
        assert second_done.wait(2)
    finally:
        _join_all(harness.state, first_caller, second_caller)
    assert first[0][1][0][1] == "Continue"
    assert second[0][1][0][1] == "Continue"
    assert harness.state.sequence == ["start", "end", "start", "end"]
    assert harness.state.calls == 2


@pytest.mark.parametrize("harness", ALL_ENGINES, indirect=True)
@pytest.mark.parametrize("timeout", BAD_TIMEOUT_VALUES)
def test_engine_rejects_invalid_timeout_s(harness, timeout):
    caps = {"timeout_s": timeout}
    with pytest.raises(OpticsError, match="timeout_s") as invalid:
        harness.build(caps)
    assert invalid.value.code == Code.E0501
    assert harness.state.calls == 0


@pytest.mark.parametrize("harness", ALL_ENGINES, indirect=True)
def test_engine_default_timeout_s(harness):
    engine = harness.build()
    assert engine._timeout_s == harness.default_timeout_s


@pytest.mark.parametrize("harness", LOCAL_NP_ENGINES, indirect=True)
def test_abandoned_worker_receives_isolated_frame_copy(harness):
    harness.state.block = True
    _freeze_until_entered(harness)
    frame = np.zeros((32, 48, 3), dtype=np.uint8)
    frame[:, 24:] = 255
    engine = harness.build({"timeout_s": 0.05})
    done, outcome, caller = _call_in_thread(engine, frame)
    try:
        assert harness.state.entered.wait(2)
        assert done.wait(1)
        frame[:] = 0
        assert isinstance(outcome[0], OpticsError)
        assert outcome[0].code == Code.E0401
    finally:
        _join_all(harness.state, caller)
    assert int(harness.state.after_release_frames[0][:, 30].mean()) == 255


def test_windows_ocr_resizes_on_isolated_frame_copy(monkeypatch):
    state, gate = _make_gate()
    win_result = SimpleNamespace(text_angle=0, lines=[])
    captured = []

    @contextmanager
    def _create_bitmap(bgra, *_rest):
        gate()
        captured.append(bgra.copy())
        yield SimpleNamespace()

    modules = {
        "winrt": SimpleNamespace(),
        "winrt.windows": SimpleNamespace(),
        "winrt.windows.globalization": SimpleNamespace(Language=SimpleNamespace(is_well_formed=lambda _tag: True)),
        "winrt.windows.graphics": SimpleNamespace(),
        "winrt.windows.graphics.imaging": SimpleNamespace(
            BitmapPixelFormat=SimpleNamespace(BGRA8=0),
            SoftwareBitmap=SimpleNamespace(create_copy_from_buffer=_create_bitmap),
        ),
        "winrt.windows.media": SimpleNamespace(),
        "winrt.windows.media.ocr": SimpleNamespace(
            OcrEngine=SimpleNamespace(
                max_image_dimension=4096,
                try_create_from_user_profile_languages=lambda: SimpleNamespace(
                    recognize_async=lambda _bmp: SimpleNamespace(get=lambda: win_result)
                ),
                is_language_supported=lambda _lang: True,
                try_create_from_language=lambda _lang: SimpleNamespace(
                    recognize_async=lambda _bmp: SimpleNamespace(get=lambda: win_result)
                ),
            )
        ),
    }
    mod = _load_module(monkeypatch, "optics_framework/engines/vision_models/ocr_models/windows_ocr.py", "win_copy", modules)
    state.block = True
    engine = mod.WindowsOCRHelper({"capabilities": {"timeout_s": 0.05}})
    frame = np.full((24, 32, 3), 77, dtype=np.uint8)
    done, outcome, caller = _call_in_thread(engine, frame)
    try:
        assert state.entered.wait(2)
        frame[:] = 0
        assert done.wait(1)
        assert isinstance(outcome[0], OpticsError)
    finally:
        _join_all(state, caller)
    assert int(captured[0][0, 0, 0]) == 77


@pytest.mark.parametrize(
    ("caps", "expected"),
    [
        ({}, 30.0),
        ({"timeout": 12}, 12.0),
        ({"timeout": 0.25}, 0.25),
        ({"timeout": "1.5"}, 1.5),
        ({"timeout_s": 5}, 5.0),
        ({"timeout_s": 5, "timeout": 5}, 5.0),
        ({"timeout_s": 5, "timeout": "5.0"}, 5.0),
    ],
)
def test_remote_ocr_timeout_precedence_and_defaults(monkeypatch, caps, expected):
    harness = _make_harness("remote_ocr", monkeypatch, tag="precedence")
    engine = harness.build(caps)
    assert engine._timeout_s == expected
    assert engine.timeout == expected
    assert engine.detect_text(FRAME)[1][0][1] == "Continue"
    assert 0 < harness.state.recorded_timeouts[0] <= expected


@pytest.mark.parametrize(
    "caps",
    [
        {"timeout_s": 5, "timeout": 10},
        {"timeout_s": 5, "timeout": "abc"},
        {"timeout_s": "abc", "timeout": 5},
        {"timeout": True},
        {"timeout": False},
        {"timeout": 0},
        {"timeout": -2},
        {"timeout": float("nan")},
        {"timeout": float("inf")},
        {"timeout": threading.TIMEOUT_MAX + 1},
        {"timeout": None},
    ],
)
def test_remote_ocr_rejects_conflicting_or_invalid_timeout(monkeypatch, caps):
    harness = _make_harness("remote_ocr", monkeypatch, tag="invalid_alias")
    with pytest.raises(OpticsError) as invalid:
        harness.build(caps)
    assert invalid.value.code == Code.E0501


@pytest.mark.parametrize(
    "exc",
    [requests.exceptions.ReadTimeout("read timed out"), requests.exceptions.ConnectTimeout("connect timed out")],
)
def test_remote_ocr_maps_requests_timeout_to_e0401(monkeypatch, exc):
    harness = _make_harness("remote_ocr", monkeypatch, tag="req_timeout")
    harness.state.failure = exc
    engine = harness.build({"timeout_s": 2.0})
    with pytest.raises(OpticsError, match="timed out") as err:
        engine.detect_text(FRAME)
    assert err.value.code == Code.E0401


def test_remote_ocr_preserves_http_503_runtime_error(monkeypatch):
    harness = _make_harness("remote_ocr", monkeypatch, tag="http503")
    harness.state.failure = requests.exceptions.HTTPError("503 Service Unavailable")
    engine = harness.build({"timeout_s": 2.0})
    with pytest.raises(RuntimeError, match="503"):
        engine.detect_text(FRAME)


def test_googlevision_bounds_rpc_and_maps_deadline_exceeded(monkeypatch):
    class DeadlineExceeded(Exception):
        pass

    harness = _make_harness("googlevision", monkeypatch, tag="deadline")
    engine = harness.build({"timeout_s": 0.5})
    assert engine.detect_text(FRAME) == (None, [([(20, 20), (120, 20), (120, 60), (20, 60)], "Continue", None)])
    assert 0 < harness.state.recorded_timeouts[0] <= 0.5

    harness.state.failure = DeadlineExceeded("rpc deadline")
    with pytest.raises(OpticsError, match="timed out") as err:
        engine.detect_text(FRAME + 1)
    assert err.value.code == Code.E0401

    stub_response = SimpleNamespace(error=None, text_annotations=[])
    engine._client = SimpleNamespace(text_detection=lambda image: stub_response)
    assert engine.detect_text(FRAME + 2) == (None, [])


def test_pytesseract_forwards_timeout_and_maps_subprocess_timeout(monkeypatch):
    harness = _make_harness("pytesseract", monkeypatch, tag="subproc")
    engine = harness.build({"timeout_s": 0.5})
    engine.detect_text(FRAME)
    assert 0 < harness.state.recorded_timeouts[0] <= 0.5

    harness.state.failure = RuntimeError("Tesseract process timeout")
    with pytest.raises(OpticsError, match="timed out") as err:
        engine.detect_text(FRAME + 1)
    assert err.value.code == Code.E0401

    harness.state.failure = RuntimeError("unexpected psm failure")
    with pytest.raises(RuntimeError, match="unexpected psm failure"):
        engine.detect_text(FRAME + 2)


def test_strategy_manager_falls_through_after_ocr_timeout_and_busy_refusal(monkeypatch):
    hung = _make_harness("easyocr", monkeypatch, tag="sm_hung")
    hung.state.block = True
    _freeze_until_entered(hung)
    hung_engine = hung.build({"timeout_s": 0.05})

    phone = Phone([Node("Continue", (50, 50), ocr=True), Node("continue.png", (60, 80), image="continue.png")])
    source = PhoneSource(phone, PhoneDriver(phone))
    fallback_ocr = PhoneOCR(phone)
    manager = StrategyManager(
        InstanceFallback([source]),
        InstanceFallback([hung_engine, fallback_ocr]),
        InstanceFallback([PhoneImages(phone)]),
    )
    try:
        started = time.monotonic()
        hits = list(manager.locate("Continue"))
        first_elapsed = time.monotonic() - started
        assert hung.state.entered.wait(2)
        assert hits[0].value == (50, 50)
        assert isinstance(hits[0].strategy, TextDetectionStrategy)
        assert first_elapsed < 0.5

        busy_started = time.monotonic()
        busy_hits = list(manager.locate("Continue"))
        assert busy_hits[0].value == (50, 50)
        assert time.monotonic() - busy_started < 0.05
        assert hung.state.calls == 1
    finally:
        _join_all(hung.state)


def test_strategy_manager_sole_timed_out_ocr_does_not_kill_session_and_image_still_works(monkeypatch):
    hung = _make_harness("rapidocr", monkeypatch, tag="sm_sole")
    hung.state.block = True
    hung_engine = hung.build({"timeout_s": 0.05})

    phone = Phone([Node("ContinueIcon", (60, 80), image="continue.png")])
    source = PhoneSource(phone, PhoneDriver(phone))
    manager = StrategyManager(
        InstanceFallback([source]),
        InstanceFallback([hung_engine]),
        InstanceFallback([PhoneImages(phone)]),
    )
    try:
        results = manager.locate("MissingText")
        with pytest.raises(OpticsError) as miss:
            list(results)
        assert miss.value.code == Code.E0201
        image_hits = list(manager.locate("continue.png"))
        assert image_hits[0].value == (60, 80)
        assert isinstance(image_hits[0].strategy, ImageDetectionStrategy)
    finally:
        _join_all(hung.state)


def test_ocr_probe_completes_within_budget_when_engine_times_out(monkeypatch):
    monkeypatch.setattr(ocr_probe_mod, "HEAD_START_S", 0.0)
    hung = _make_harness("easyocr", monkeypatch, tag="probe")
    hung.state.block = True
    hung_engine = hung.build({"timeout_s": 0.05})

    phone = Phone([Node("Continue", (50, 50), ocr=True)])
    source = PhoneSource(phone, PhoneDriver(phone))
    hung_strategy = TextDetectionStrategy(source, InstanceFallback([hung_engine]), None)
    probe = OcrProbe(source.capture, lambda frame: hung_strategy.read(frame, "Continue"))
    try:
        started = time.monotonic()
        assert probe.wait(0.0, 5.0) is False
        assert hung.state.entered.wait(2)
        probe.finish()
        elapsed = time.monotonic() - started
        assert probe.hit is None
        assert elapsed < 0.8
    finally:
        probe.close()
        _join_all(hung.state)

    healthy_strategy = TextDetectionStrategy(source, InstanceFallback([PhoneOCR(phone)]), None)
    second_probe = OcrProbe(source.capture, lambda frame: healthy_strategy.read(frame, "Continue"))
    try:
        assert second_probe.wait(1.0, 5.0) is True
        assert second_probe.hit.point == (50, 50)
    finally:
        second_probe.close()


class _FailingCopyArray(np.ndarray):
    def copy(self, order="C"):
        raise MemoryError("simulated oom")


class _FailingCopyBytes(bytearray):
    def copy(self):
        raise MemoryError("simulated oom")


class _ClockAdvancingArray(np.ndarray):
    def __new__(cls, shape, on_copy):
        obj = np.zeros(shape, dtype=np.uint8).view(cls)
        obj._on_copy = on_copy
        return obj

    def copy(self, order="C"):
        self._on_copy()
        return np.zeros(self.shape, dtype=self.dtype)


def _install_fake_clock(
    monkeypatch,
    step_after_worker_start: float = 0.0,
    step_after_wait: float = 0.0,
    event_factory=None,
):
    now = [100.0]
    waits: list[float] = []
    threads: list[threading.Thread] = []
    real_event = event_factory or threading.Event
    real_thread = threading.Thread

    def tracked_event():
        evt = real_event()
        orig_wait = evt.wait

        def wait(timeout=None):
            waits.append(timeout)
            result = orig_wait(timeout)
            if step_after_wait:
                now[0] += step_after_wait[0] if isinstance(step_after_wait, list) else step_after_wait
            return result

        evt.wait = wait
        return evt

    def tracked_thread(*args, **kwargs):
        worker = real_thread(*args, **kwargs)
        orig_start = worker.start

        def start():
            threads.append(worker)
            orig_start()
            if step_after_worker_start:
                now[0] += step_after_worker_start

        worker.start = start
        return worker

    monkeypatch.setattr(text_interface_mod, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(
        text_interface_mod,
        "threading",
        SimpleNamespace(
            TIMEOUT_MAX=threading.TIMEOUT_MAX,
            Lock=threading.Lock,
            RLock=threading.RLock,
            Event=tracked_event,
            Thread=tracked_thread,
        ),
    )
    return SimpleNamespace(now=now, waits=waits, threads=threads)


@pytest.mark.parametrize("engine_name", ["easyocr", "pytesseract"])
def test_worker_preserves_caller_context_for_runtime_secret_masking(monkeypatch, engine_name):
    harness = _make_harness(engine_name, monkeypatch, tag=f"secret_{engine_name}")
    secret_text = "RuntimeOnlySecretToken42"
    harness.state.detected_text = secret_text
    use_secrets(set())
    register_marked_secret(f"@:{secret_text}")

    capture = LogCaptureBuffer()
    capture.setLevel(logging.DEBUG)
    old_level = internal_logger.level
    internal_logger.setLevel(logging.DEBUG)
    internal_logger.addHandler(capture)
    engine = harness.build()
    try:
        engine.detect_text(FRAME)
        messages = "\n".join(rec.getMessage() for rec in capture.get_records())
    finally:
        internal_logger.removeHandler(capture)
        internal_logger.setLevel(old_level)

    assert "****" in messages
    assert secret_text not in messages


def test_numpy_copy_memory_error_releases_inflight_slot(monkeypatch):
    harness = _make_harness("easyocr", monkeypatch, tag="copy_oom_np")
    engine = harness.build({"timeout_s": 0.5})
    failing_frame = np.zeros((16, 16, 3), dtype=np.uint8).view(_FailingCopyArray)

    with pytest.raises(MemoryError, match="simulated oom"):
        engine.detect_text(failing_frame)

    assert harness.state.calls == 0
    assert engine.detect_text(FRAME)[1][0][1] == "Continue"
    assert harness.state.calls == 1


def test_bytearray_copy_memory_error_releases_inflight_slot(monkeypatch):
    harness = _make_harness("remote_ocr", monkeypatch, tag="copy_oom_bytes")
    engine = harness.build({"timeout_s": 0.5})
    failing_bytes = _FailingCopyBytes(b"raw-frame-bytes")

    with pytest.raises(MemoryError, match="simulated oom"):
        engine.detect_text(failing_bytes)

    assert harness.state.calls == 0
    assert engine.detect_text(FRAME)[1][0][1] == "Continue"
    assert harness.state.calls == 1


def test_done_wait_receives_only_remaining_budget_after_frame_prep(monkeypatch):
    clock = _install_fake_clock(monkeypatch)
    harness = _make_harness("easyocr", monkeypatch, tag="prep_partial")
    engine = harness.build({"timeout_s": 0.10})
    timed_frame = _ClockAdvancingArray((16, 16, 3), lambda: clock.now.__setitem__(0, clock.now[0] + 0.04))

    assert engine.detect_text(timed_frame)[1][0][1] == "Continue"
    assert clock.waits == [pytest.approx(0.06, abs=1e-6)]


@pytest.mark.parametrize("engine_name", ["pytesseract", "googlevision", "remote_ocr"])
def test_prep_exhausting_budget_raises_e0401_without_waiting_or_outbound_call(monkeypatch, engine_name):
    clock = _install_fake_clock(monkeypatch)
    harness = _make_harness(engine_name, monkeypatch, tag=f"prep_exhaust_{engine_name}")
    engine = harness.build({"timeout_s": 0.10})
    exhaust_step = [0.12]
    timed_frame = _ClockAdvancingArray((16, 16, 3), lambda: clock.now.__setitem__(0, clock.now[0] + exhaust_step[0]))

    with pytest.raises(OpticsError, match="timed out") as err:
        engine.detect_text(timed_frame)

    assert err.value.code == Code.E0401
    assert clock.waits == []
    assert harness.state.calls == 0

    exhaust_step[0] = 0.0
    assert engine.detect_text(FRAME)[1][0][1] == "Continue"
    assert harness.state.calls == 1


def test_post_start_exhaustion_skips_done_wait_and_worker_releases_inflight(monkeypatch):
    clock = _install_fake_clock(monkeypatch, step_after_worker_start=0.12)
    harness = _make_harness("easyocr", monkeypatch, tag="post_start_exhaust")
    harness.state.block = True
    engine = harness.build({"timeout_s": 0.10})

    try:
        with pytest.raises(OpticsError, match="timed out") as err:
            engine.detect_text(FRAME)
        assert err.value.code == Code.E0401
        assert clock.waits == []
        assert harness.state.entered.wait(2)
    finally:
        _join_all(harness.state, *clock.threads)

    harness.state.block = False
    _install_fake_clock(monkeypatch, step_after_worker_start=0.0)
    assert engine.detect_text(FRAME + 1)[1][0][1] == "Continue"


@pytest.mark.parametrize("engine_name", ["pytesseract", "googlevision", "remote_ocr"])
def test_outbound_dispatch_uses_recomputed_remaining_deadline(monkeypatch, engine_name):
    clock = _install_fake_clock(monkeypatch)
    harness = _make_harness(engine_name, monkeypatch, tag=f"worker_deadline_{engine_name}")
    engine = harness.build({"timeout_s": 0.10})
    prep_cost = [0.04]

    def advance():
        clock.now[0] += prep_cost[0]
        return b"ok"

    if engine_name == "pytesseract":
        orig = harness.module.cv2.threshold
        monkeypatch.setattr(harness.module.cv2, "threshold", lambda *a, **kw: (clock.now.__setitem__(0, clock.now[0] + prep_cost[0]), orig(*a, **kw))[1])
    elif engine_name == "googlevision":
        monkeypatch.setattr(harness.module.cv2, "imencode", lambda _ext, _frame: (True, np.frombuffer(advance(), dtype=np.uint8)))
    else:
        monkeypatch.setattr(engine, "_encode_image", lambda _data: advance().decode())

    engine.detect_text(FRAME)
    assert harness.state.recorded_timeouts[0] == pytest.approx(0.06, abs=1e-6)

    prep_cost[0] = 0.12
    with pytest.raises(OpticsError, match="timed out") as err:
        engine.detect_text(FRAME + 1)

    assert err.value.code == Code.E0401
    assert harness.state.calls == 1


def test_event_allocation_failure_releases_inflight_slot(monkeypatch):
    fail_once = [True]

    def flaky_event():
        if fail_once[0]:
            fail_once[0] = False
            raise MemoryError("event alloc oom")
        return threading.Event()

    _install_fake_clock(monkeypatch, event_factory=flaky_event)
    harness = _make_harness("easyocr", monkeypatch, tag="event_oom")
    engine = harness.build({"timeout_s": 0.5})

    with pytest.raises(MemoryError, match="event alloc oom"):
        engine.detect_text(FRAME)

    assert harness.state.calls == 0
    assert engine.detect_text(FRAME)[1][0][1] == "Continue"
    assert harness.state.calls == 1


def test_done_set_after_deadline_expired_raises_e0401_without_caching_late_result(monkeypatch):
    step = [0.10]
    _install_fake_clock(monkeypatch, step_after_wait=step)
    harness = _make_harness("easyocr", monkeypatch, tag="late_done")
    engine = harness.build({"timeout_s": 0.10})

    with pytest.raises(OpticsError, match="timed out") as err:
        engine.detect_text(FRAME)

    assert err.value.code == Code.E0401
    assert harness.state.calls == 1

    step[0] = 0.0
    assert engine.detect_text(FRAME)[1][0][1] == "Continue"
    assert harness.state.calls == 2
