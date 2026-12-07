"""Tests for cross-platform and usb_id-selected camera focus locking."""

import subprocess
from types import SimpleNamespace

import cv2
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.elementsources import camera_lens
from optics_framework.engines.elementsources.camera_screenshot import CapabilitiesConfig, CameraScreenshot

pytestmark = pytest.mark.white_box


class _FakeLens:
    def __init__(self, key: str, span: range = range(0, 100, 5)):
        self.key = key
        self.span = span
        self.calls: list[int | None] = []

    def focus(self, value: int | None) -> None:
        self.calls.append(value)


class _FakeCapture:
    def __init__(self, supports_focus: bool = True, autofocus: float = 1.0, fail_auto_set: bool = False):
        self.supports_focus = supports_focus
        self.fail_auto_set = fail_auto_set
        self.props: dict[int, float] = {
            cv2.CAP_PROP_FOCUS: 20.0 if supports_focus else -1.0,
            cv2.CAP_PROP_AUTOFOCUS: autofocus,
        }
        self.set_calls: list[tuple[int, float]] = []

    def isOpened(self) -> bool:
        return True

    def get(self, prop: int) -> float:
        return self.props.get(prop, -1.0)

    def set(self, prop: int, value: float) -> bool:
        self.set_calls.append((prop, value))
        if prop == cv2.CAP_PROP_AUTOFOCUS and self.fail_auto_set:
            return False
        if not self.supports_focus and prop in (cv2.CAP_PROP_FOCUS, cv2.CAP_PROP_AUTOFOCUS):
            return False
        self.props[prop] = value
        return True


def test_capabilities_normalizes_and_validates_usb_id():
    cfg = CapabilitiesConfig(camera_index=0, usb_id="046D:085C")
    assert cfg.usb_id == "046d:085c"

    with pytest.raises(OpticsError) as exc:
        CameraScreenshot({"capabilities": {"camera_index": 0, "usb_id": "invalid-usb-id"}})
    assert exc.value.code == Code.E0503


def test_darwin_uvc_lens_selects_by_usb_id(monkeypatch):
    cam_a = _FakeLens("046d:085c")
    cam_b = _FakeLens("05ac:8514")
    monkeypatch.setattr(camera_lens.sys, "platform", "darwin")
    monkeypatch.setattr(camera_lens._MacUvc, "all", classmethod(lambda cls: [cam_a, cam_b]))

    assert camera_lens.uvc_lens() is None
    assert camera_lens.uvc_lens(usb_id="046d:085c") is cam_a
    assert camera_lens.uvc_lens(usb_id="dead:beef") is None


def test_linux_v4l2_lens_parses_controls_and_focuses(monkeypatch):
    ctrl_output = (
        "focus_absolute 0x009a090a (int)    : min=0 max=250 step=5 default=0 value=40 flags=inactive\n"
        "focus_automatic_continuous 0x009a090c (bool)   : default=1 value=1\n"
    )
    commands: list[list[str]] = []

    def fake_run(args):
        commands.append(args)
        if "--list-ctrls" in args:
            return subprocess.CompletedProcess(["v4l2-ctl", *args], 0, stdout=ctrl_output, stderr="")
        return subprocess.CompletedProcess(["v4l2-ctl", *args], 0, stdout="", stderr="")

    monkeypatch.setattr(camera_lens.sys, "platform", "linux")
    monkeypatch.setattr(camera_lens.shutil, "which", lambda _name: "/usr/bin/v4l2-ctl")
    monkeypatch.setattr(camera_lens.os.path, "exists", lambda path: path == "/dev/video2")
    monkeypatch.setattr(camera_lens, "_sysfs_usb_id", lambda idx: "046d:085c" if idx == 2 else None)
    monkeypatch.setattr(camera_lens, "_run_v4l2", fake_run)

    lens = camera_lens.uvc_lens(camera_index=2, usb_id="046d:085c")
    assert lens is not None
    assert lens.key == "046d:085c"
    assert lens.span == range(0, 251, 5)

    lens.focus(65)
    lens.focus(None)

    assert ["-d", "/dev/video2", "-c", "focus_automatic_continuous=0"] in commands
    assert ["-d", "/dev/video2", "-c", "focus_absolute=65"] in commands
    assert ["-d", "/dev/video2", "-c", "focus_automatic_continuous=1"] in commands


def test_linux_usb_id_mismatch_rejects_before_v4l2_discovery(monkeypatch):
    called: list[bool] = []
    monkeypatch.setattr(camera_lens.sys, "platform", "linux")
    monkeypatch.setattr(camera_lens, "_sysfs_usb_id", lambda _idx: "1111:2222")
    monkeypatch.setattr(camera_lens._V4l2Lens, "find", classmethod(lambda cls, **kw: called.append(True) or _FakeLens("046d:085c")))

    assert camera_lens.uvc_lens(camera_index=0, usb_id="046d:085c") is None
    assert called == []


def test_run_v4l2_timeout_raises_oserror_and_find_skips_oserror(monkeypatch):
    def timeout_subproc(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="v4l2-ctl", timeout=5)

    monkeypatch.setattr(camera_lens.subprocess, "run", timeout_subproc)
    with pytest.raises(OSError, match="timed out"):
        camera_lens._run_v4l2(["-d", "/dev/video0", "--list-ctrls"])

    monkeypatch.setattr(camera_lens.shutil, "which", lambda _name: "/usr/bin/v4l2-ctl")
    monkeypatch.setattr(camera_lens.os.path, "exists", lambda _path: True)
    monkeypatch.setattr(camera_lens, "_run_v4l2", lambda _args: (_ for _ in ()).throw(OSError("busy")))
    assert camera_lens._V4l2Lens.find(camera_index=0) is None


def test_windows_opencv_lens_probes_restores_prior_autofocus_and_checks_errors(monkeypatch):
    monkeypatch.setattr(camera_lens.sys, "platform", "win32")
    cap = _FakeCapture(supports_focus=True, autofocus=0.0)
    webcam = SimpleNamespace(cap=cap)

    lens = camera_lens.uvc_lens(camera_index=1, webcam=webcam, usb_id="046d:085c")
    assert lens is not None
    assert lens.key == "046d:085c"
    assert cap.props[cv2.CAP_PROP_AUTOFOCUS] == 0.0

    lens.focus(120)
    assert cap.props[cv2.CAP_PROP_AUTOFOCUS] == 0
    assert cap.props[cv2.CAP_PROP_FOCUS] == 120.0

    lens.focus(None)
    assert cap.props[cv2.CAP_PROP_AUTOFOCUS] == 1

    cap.fail_auto_set = True
    with pytest.raises(OSError, match="disable autofocus"):
        lens.focus(80)
    assert lens._manual is False

    unsupported = SimpleNamespace(cap=_FakeCapture(supports_focus=False))
    assert camera_lens.uvc_lens(camera_index=0, webcam=unsupported) is None


def test_sharpest_rejects_incompatible_near_and_empty_span():
    lens = _FakeLens("cam", span=range(0, 100, 5))
    assert camera_lens.sharpest(lens, lambda: 1.0, near=1000) is None

    empty_lens = _FakeLens("empty", span=range(0, 0, 1))
    assert camera_lens.sharpest(empty_lens, lambda: 1.0, near=10) is None
