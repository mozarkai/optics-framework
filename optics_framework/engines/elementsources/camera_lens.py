"""Manual focus for a webcam, so its lens holds on the device screen instead of hunting."""
import ctypes
import glob
import json
import os
import re
import shutil
import statistics
import subprocess  # nosec B404 - runs v4l2-ctl with fixed arguments
import sys
from typing import Any, Callable, Protocol

import cv2

from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_home import optics_home

# A value at least this many times the median sharpness of the sweep is a focus peak, not noise.
PEAK_RATIO = 3.0
COARSE_POINTS = 25
NEAR_STEPS = 3
VIDEO, VIDEO_CONTROL = 14, 1
CS_INTERFACE, INPUT_TERMINAL, CAMERA_TERMINAL = 0x24, 0x02, 0x0201
FOCUS_ABSOLUTE, FOCUS_AUTO = 0x06, 0x08
FOCUS_ABSOLUTE_BIT, FOCUS_AUTO_BIT = 5, 17
SET_CUR, GET_CUR, GET_MIN, GET_MAX, GET_RES = 0x01, 0x81, 0x82, 0x83, 0x84
TO_INTERFACE, FROM_INTERFACE = 0x21, 0xA1
UTF8 = 0x08000100
SINT64 = 4
_V4L2_CTRL_RE = re.compile(
    r"^\s*(?P<name>\w+)\s+0x[0-9a-f]+\s+\([^)]+\)\s*:\s*(?P<fields>.+)$"
)
_V4L2_INT_RE = re.compile(r"\b(min|max|step|default|value)=(-?\d+)\b")
_USB_ID_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{4}$", re.IGNORECASE)
_OPENCV_FOCUS_STEP = 5
_OPENCV_FOCUS_MAX = 255
# Slots in IOUSBInterfaceStruct220 (IOUSBLib.h).
RELEASE, GET_INTERFACE_NUMBER, CONTROL_REQUEST, FIND_NEXT_ASSOCIATED_DESCRIPTOR = 3, 17, 24, 56
QUERY_INTERFACE = 1
USER_CLIENT = bytes.fromhex("2d9786c69ef311d4ad51000a27052861")
PLUGIN = bytes.fromhex("c244e858109c11d491d40050e4c6426f")
INTERFACE_220 = bytes.fromhex("770de60c2fe811d8a582000393dcb1d0")


class Lens(Protocol):
    span: range
    key: str

    def focus(self, value: int | None) -> None:
        """Hold the lens at ``value``; ``None`` gives focus back to the camera."""


def sharpest(lens: Lens, sharpness: Callable[[], float], near: int | None = None) -> int | None:
    """Hold the lens where ``sharpness`` peaks, looking ``near`` a value first; ``None``, with autofocus back on, when no value stands out of the blur."""
    span = lens.span
    if not span:
        return None
    if near is not None and near in span:
        if _holds(lens, sharpness, near):
            return near
        reach = NEAR_STEPS * _coarse(span)
        near_span = range(max(span.start, near - reach), min(span.stop, near + reach + 1), span.step)
        if near_span:
            found = _peak(lens, sharpness, near_span)
            if found is not None:
                return found
    found = _peak(lens, sharpness, span)
    if found is None:
        internal_logger.warning("No focus value stands out of the blur; the camera keeps its autofocus")
        lens.focus(None)
    return found


def _holds(lens: Lens, sharpness: Callable[[], float], value: int) -> bool:
    """Whether ``value`` is still a focus peak: PEAK_RATIO times sharper than one coarse step on each side of it."""
    step = _coarse(lens.span)
    if value not in lens.span:
        return False
    scores = {}
    for at in (value - step, value, value + step):
        if at in lens.span:
            lens.focus(at)
            scores[at] = sharpness()
    lens.focus(value)
    sides = [score for at, score in scores.items() if at != value]
    return bool(sides) and scores[value] > PEAK_RATIO * max(sides)


def saved_focus(lens: Lens) -> int | None:
    """The focus value last held for this camera model, so a new session can confirm it instead of sweeping the lens."""
    try:
        with open(_focus_file(), encoding="utf-8") as file:
            value = json.load(file).get(lens.key)
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, int) else None


def save_focus(lens: Lens, value: int) -> None:
    path = _focus_file()
    try:
        with open(path, encoding="utf-8") as file:
            saved = json.load(file)
    except (OSError, ValueError):
        saved = {}
    if not isinstance(saved, dict) or saved.get(lens.key) == value:
        return
    saved[lens.key] = value
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as file:
            json.dump(saved, file)
    except OSError as exc:
        internal_logger.info(f"Cannot save the camera's focus to {path}: {exc}")


def _focus_file() -> str:
    return os.path.join(optics_home(), "camera_focus.json")


def _coarse(span: range) -> int:
    return max(span.step, (span.stop - span.start) // COARSE_POINTS // span.step * span.step)


def _peak(lens: Lens, sharpness: Callable[[], float], span: range) -> int | None:
    if not span:
        return None
    step = _coarse(span)
    candidates = range(span.start, span.stop, step)
    if not candidates:
        return None
    seen: dict[int, float] = {}

    def look(value: int) -> float:
        if value not in seen:
            lens.focus(value)
            seen[value] = sharpness()
        return seen[value]

    best = max(candidates, key=look)
    while step > span.step:
        step = max(span.step, step // 2 // span.step * span.step)
        best = max((value for value in (best - step, best, best + step) if value in span), key=look)
    if look(best) <= PEAK_RATIO * statistics.median(seen.values()):
        return None
    lens.focus(best)
    return best


def _select_by_usb_id(lenses: list[Lens], usb_id: str | None) -> Lens | None:
    if usb_id is not None:
        wanted = usb_id.lower()
        matches = [lens for lens in lenses if lens.key.lower() == wanted]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            internal_logger.warning(
                f"{len(matches)} UVC cameras share usb_id '{wanted}'; Optics cannot tell them apart, so each keeps its autofocus"
            )
            return None
        available = ", ".join(lens.key for lens in lenses) or "none"
        internal_logger.warning(
            f"No focusing UVC camera matches usb_id '{wanted}' (found: {available}); keeping autofocus"
        )
        return None
    if len(lenses) != 1:
        if lenses:
            internal_logger.warning(
                f"{len(lenses)} UVC cameras can focus; set capabilities.usb_id (vid:pid) to pick one, otherwise each keeps its autofocus"
            )
        return None
    return lenses[0]


def _sysfs_usb_id(device_index: int) -> str | None:
    """Read ``vid:pid`` from Linux sysfs for ``/dev/video{device_index}``, or None."""
    base = f"/sys/class/video4linux/video{device_index}/device"
    uevent_path = os.path.join(base, "uevent")
    try:
        with open(uevent_path, encoding="utf-8") as file:
            for line in file:
                if line.startswith("PRODUCT="):
                    parts = line.partition("=")[2].strip().split("/")
                    if len(parts) >= 2:
                        return f"{int(parts[0], 16):04x}:{int(parts[1], 16):04x}"
    except (OSError, ValueError):
        pass
    for parent in (base, os.path.join(base, "..")):
        try:
            with open(os.path.join(parent, "idVendor"), encoding="utf-8") as vf, open(
                os.path.join(parent, "idProduct"), encoding="utf-8"
            ) as pf:
                vid = int(vf.read().strip(), 16)
                pid = int(pf.read().strip(), 16)
                return f"{vid:04x}:{pid:04x}"
        except (OSError, ValueError):
            continue
    return None


def _linux_video_indices(usb_id: str | None, camera_index: int | None) -> list[int]:
    """Candidate ``/dev/videoN`` indices on Linux, bound to ``camera_index`` when provided."""
    if camera_index is not None:
        if usb_id is not None:
            actual = _sysfs_usb_id(camera_index)
            if actual is not None and actual != usb_id.lower():
                return []
        return [camera_index]
    if usb_id is None:
        return []
    wanted = usb_id.lower()
    matches: list[int] = []
    for path in sorted(glob.glob("/sys/class/video4linux/video*")):
        suffix = os.path.basename(path).removeprefix("video")
        if suffix.isdigit():
            idx = int(suffix)
            if _sysfs_usb_id(idx) == wanted:
                matches.append(idx)
    return matches


def _run_v4l2(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # nosec B603 B607 - runs v4l2-ctl with fixed device and control flags
            ["v4l2-ctl", *args], capture_output=True, text=True, check=False, timeout=5
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"v4l2-ctl timed out: {' '.join(args)}") from exc


def _parse_v4l2_controls(output: str) -> tuple[range | None, str | None, int | None]:
    focus_span: range | None = None
    auto_ctrl: str | None = None
    auto_val: int | None = None
    for line in output.splitlines():
        matched = _V4L2_CTRL_RE.match(line)
        if not matched:
            continue
        name, fields = matched.group("name"), matched.group("fields")
        ints = {k: int(v) for k, v in _V4L2_INT_RE.findall(fields)}
        if name == "focus_absolute" and {"min", "max"} <= ints.keys():
            step = max(ints.get("step", 1), 1)
            focus_span = range(ints["min"], ints["max"] + 1, step)
        elif name in ("focus_automatic_continuous", "focus_auto") and auto_ctrl is None:
            auto_ctrl = name
            auto_val = ints.get("value")
    return focus_span, auto_ctrl, auto_val


class _V4l2Lens:
    """Manual focus on Linux via ``v4l2-ctl``."""

    def __init__(self, device: str, span: range, auto_ctrl: str | None, auto_before: int | None, key: str) -> None:
        self._device = device
        self.span = span
        self._auto_ctrl = auto_ctrl
        self._auto_before = auto_before
        self.key = key
        self._manual = False

    @classmethod
    def find(cls, camera_index: int | None = None, usb_id: str | None = None) -> "_V4l2Lens | None":
        if shutil.which("v4l2-ctl") is None:
            return None
        for idx in _linux_video_indices(usb_id, camera_index):
            device = f"/dev/video{idx}"
            if not os.path.exists(device):
                continue
            try:
                done = _run_v4l2(["-d", device, "--list-ctrls"])
            except OSError as exc:
                internal_logger.info(f"Skipping {device}: {exc}")
                continue
            if done.returncode != 0:
                continue
            span, auto_ctrl, auto_val = _parse_v4l2_controls(done.stdout)
            if span is not None and len(span) > 1:
                key = _sysfs_usb_id(idx) or f"v4l2:{device}"
                return cls(device, span, auto_ctrl, auto_val, key)
        return None

    def _set_ctrl(self, name: str, value: int) -> None:
        done = _run_v4l2(["-d", self._device, "-c", f"{name}={value}"])
        if done.returncode != 0:
            raise OSError(f"v4l2-ctl failed setting {name}={value} on {self._device}: {done.stderr.strip()}")

    def focus(self, value: int | None) -> None:
        if value is None:
            if self._auto_ctrl is not None:
                self._set_ctrl(self._auto_ctrl, 1)
            self._manual = False
            return
        if not self._manual and self._auto_ctrl is not None:
            self._set_ctrl(self._auto_ctrl, 0)
            self._manual = True
        self._set_ctrl("focus_absolute", value)

    def __del__(self) -> None:
        if self._manual and self._auto_ctrl is not None and self._auto_before is not None:
            try:
                self._set_ctrl(self._auto_ctrl, self._auto_before)
            except OSError as exc:
                internal_logger.warning(f"The camera's focus mode could not be set back: {exc}")


class _OpenCvLens:
    """Manual focus via OpenCV ``CAP_PROP_FOCUS`` (Windows / cross-platform fallback)."""

    def __init__(self, cap: Any, key: str, span: range = range(0, _OPENCV_FOCUS_MAX + 1, _OPENCV_FOCUS_STEP)) -> None:
        if not span or span.step <= 0:
            raise ValueError(f"Focus span must be non-empty with positive step, got {span}")
        self._cap = cap
        self.key = key
        self.span = span
        self._manual = False

    @classmethod
    def probe(cls, cap: Any, key: str) -> "_OpenCvLens | None":
        if cap is None or not getattr(cap, "isOpened", lambda: False)():
            return None
        current = cap.get(cv2.CAP_PROP_FOCUS)
        if current is None or current < 0 or current > _OPENCV_FOCUS_MAX:
            return None
        prior_auto = cap.get(cv2.CAP_PROP_AUTOFOCUS)
        if not cap.set(cv2.CAP_PROP_AUTOFOCUS, 0):
            return None
        ok = False
        try:
            ok = bool(cap.set(cv2.CAP_PROP_FOCUS, current))
        finally:
            restore = prior_auto if prior_auto is not None and prior_auto >= 0 else 1
            cap.set(cv2.CAP_PROP_AUTOFOCUS, restore)
        return cls(cap, key) if ok else None

    def focus(self, value: int | None) -> None:
        if value is None:
            if not self._cap.set(cv2.CAP_PROP_AUTOFOCUS, 1):
                raise OSError("OpenCV camera could not enable autofocus")
            self._manual = False
            return
        if not self._manual:
            if not self._cap.set(cv2.CAP_PROP_AUTOFOCUS, 0):
                raise OSError("OpenCV camera could not disable autofocus")
            self._manual = True
        if not self._cap.set(cv2.CAP_PROP_FOCUS, float(value)):
            raise OSError(f"OpenCV camera could not set focus to {value}")

    def __del__(self) -> None:
        if self._manual:
            try:
                self._cap.set(cv2.CAP_PROP_AUTOFOCUS, 1)
            except Exception as exc:
                internal_logger.warning(f"The camera's focus mode could not be set back: {exc}")


def uvc_lens(
    camera_index: int | None = None,
    webcam: Any = None,
    usb_id: str | None = None,
) -> Lens | None:
    """A focusable camera lens on macOS, Linux, or Windows; ``None`` when unavailable or ambiguous."""
    if sys.platform == "darwin":
        try:
            lenses: list[Lens] = list(_MacUvc.all())
        except OSError as exc:
            internal_logger.info(f"Cannot read the UVC cameras: {exc}")
            return None
        return _select_by_usb_id(lenses, usb_id)

    if sys.platform.startswith("linux"):
        if usb_id is not None and camera_index is not None:
            actual = _sysfs_usb_id(camera_index)
            if actual is not None and actual != usb_id.lower():
                internal_logger.warning(
                    f"Camera {camera_index} has usb_id '{actual}', not '{usb_id.lower()}'; keeping autofocus"
                )
                return None
        lens = _V4l2Lens.find(camera_index=camera_index, usb_id=usb_id)
        if lens is not None:
            return lens

    cap = getattr(webcam, "cap", None)
    key = (usb_id.lower() if usb_id else None) or f"opencv:{camera_index if camera_index is not None else 0}"
    return _OpenCvLens.probe(cap, key)


class _Request(ctypes.Structure):
    _fields_ = [
        ("bmRequestType", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
        ("pData", ctypes.c_void_p),
        ("wLenDone", ctypes.c_uint32),
    ]


class _UuidBytes(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_uint8 * 16)]


def _method(obj: ctypes.c_void_p, slot: int, restype, *argtypes) -> Callable:
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    function = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(table[slot])
    return lambda *args: function(obj, *args)


class _IOKit:
    def __init__(self) -> None:
        self.io = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.io.IOServiceMatching.restype = ctypes.c_void_p
        self.io.IOServiceGetMatchingServices.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        self.io.IOIteratorNext.argtypes = [ctypes.c_uint32]
        self.io.IOIteratorNext.restype = ctypes.c_uint32
        self.io.IOObjectRelease.argtypes = [ctypes.c_uint32]
        self.io.IORegistryEntryCreateCFProperty.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        self.io.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
        self.io.IOCreatePlugInInterfaceForService.argtypes = [
            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int32)
        ]
        self.cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self.cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFUUIDGetConstantUUIDWithBytes.argtypes = [ctypes.c_void_p] + [ctypes.c_uint8] * 16
        self.cf.CFUUIDGetConstantUUIDWithBytes.restype = ctypes.c_void_p

    def services(self, kind: bytes) -> list[int]:
        iterator = ctypes.c_uint32()
        if self.io.IOServiceGetMatchingServices(0, self.io.IOServiceMatching(kind), ctypes.byref(iterator)):
            raise OSError(f"cannot list {kind.decode()}")
        found = []
        while service := self.io.IOIteratorNext(iterator):
            found.append(service)
        self.io.IOObjectRelease(iterator)
        return found

    def number(self, service: int, key: str) -> int | None:
        name = self.cf.CFStringCreateWithCString(None, key.encode(), UTF8)
        value = self.io.IORegistryEntryCreateCFProperty(service, name, None, 0)
        self.cf.CFRelease(name)
        if not value:
            return None
        out = ctypes.c_int64()
        self.cf.CFNumberGetValue(value, SINT64, ctypes.byref(out))
        self.cf.CFRelease(value)
        return out.value

    def interface(self, service: int) -> ctypes.c_void_p:
        plugin, score = ctypes.c_void_p(), ctypes.c_int32()
        user_client = self.cf.CFUUIDGetConstantUUIDWithBytes(None, *USER_CLIENT)
        plugin_id = self.cf.CFUUIDGetConstantUUIDWithBytes(None, *PLUGIN)
        if self.io.IOCreatePlugInInterfaceForService(service, user_client, plugin_id, ctypes.byref(plugin), ctypes.byref(score)) or not plugin:
            raise OSError("cannot reach the USB interface")
        found = ctypes.c_void_p()
        query = _method(plugin, QUERY_INTERFACE, ctypes.c_int32, _UuidBytes, ctypes.POINTER(ctypes.c_void_p))
        failed = query(_UuidBytes((ctypes.c_uint8 * 16)(*INTERFACE_220)), ctypes.byref(found))
        _method(plugin, RELEASE, ctypes.c_uint32)()
        if failed or not found:
            raise OSError("the USB interface has no control requests")
        return found


class _MacUvc:
    """Focus by UVC control requests on the camera's video control interface; the camera's driver may keep it open."""

    def __init__(self, interface: ctypes.c_void_p, key: str) -> None:
        self._interface = interface
        self.key = key
        self._release = _method(interface, RELEASE, ctypes.c_uint32)
        self._control = _method(interface, CONTROL_REQUEST, ctypes.c_int32, ctypes.c_uint8, ctypes.POINTER(_Request))
        number = ctypes.c_uint8()
        _method(interface, GET_INTERFACE_NUMBER, ctypes.c_int32, ctypes.POINTER(ctypes.c_uint8))(ctypes.byref(number))
        self._number = number.value
        self._terminal, self.can_focus = self._camera_terminal()
        self.span = range(0)
        self._manual = False
        self._auto_before: int | None = None
        if self.can_focus:
            low, high, step = (self._get(kind, FOCUS_ABSOLUTE, 2) for kind in (GET_MIN, GET_MAX, GET_RES))
            self.span = range(low, high + 1, max(step, 1))

    @classmethod
    def all(cls) -> list["_MacUvc"]:
        kit = _IOKit()
        lenses = []
        for service in kit.services(b"IOUSBHostInterface"):
            try:
                if (kit.number(service, "bInterfaceClass"), kit.number(service, "bInterfaceSubClass")) == (VIDEO, VIDEO_CONTROL):
                    model = f"{kit.number(service, 'idVendor') or 0:04x}:{kit.number(service, 'idProduct') or 0:04x}"
                    lens = cls(kit.interface(service), model)
                    if lens.can_focus:
                        lenses.append(lens)
            except OSError as exc:
                internal_logger.info(f"Skipping a UVC camera: {exc}")
            finally:
                kit.io.IOObjectRelease(service)
        return lenses

    def _camera_terminal(self) -> tuple[int, bool]:
        find = _method(self._interface, FIND_NEXT_ASSOCIATED_DESCRIPTOR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint8)
        descriptor = find(None, CS_INTERFACE)
        while descriptor:
            head = ctypes.string_at(descriptor, 3)
            body = ctypes.string_at(descriptor, head[0])
            if body[2] == INPUT_TERMINAL and int.from_bytes(body[4:6], "little") == CAMERA_TERMINAL:
                controls = int.from_bytes(body[15:15 + body[14]], "little")
                wanted = (1 << FOCUS_ABSOLUTE_BIT) | (1 << FOCUS_AUTO_BIT)
                return body[3], controls & wanted == wanted
            descriptor = find(descriptor, CS_INTERFACE)
        return 0, False

    def _transfer(self, kind: int, request: int, selector: int, data: ctypes.Array) -> None:
        message = _Request(kind, request, selector << 8, (self._terminal << 8) | self._number, len(data), ctypes.addressof(data), 0)
        status = self._control(0, ctypes.byref(message))
        if status:
            raise OSError(f"UVC request {request:#04x} for control {selector:#04x} failed with {status & 0xFFFFFFFF:#010x}")

    def _get(self, request: int, selector: int, length: int) -> int:
        data = (ctypes.c_uint8 * length)()
        self._transfer(FROM_INTERFACE, request, selector, data)
        return int.from_bytes(bytes(data), "little")

    def _set(self, selector: int, value: int, length: int) -> None:
        self._transfer(TO_INTERFACE, SET_CUR, selector, (ctypes.c_uint8 * length)(*value.to_bytes(length, "little")))

    def focus(self, value: int | None) -> None:
        if value is None:
            self._set(FOCUS_AUTO, 1, 1)
            self._manual = False
            return
        if not self._manual:
            if self._auto_before is None:
                self._auto_before = self._get(GET_CUR, FOCUS_AUTO, 1)
            self._set(FOCUS_AUTO, 0, 1)
            self._manual = True
        self._set(FOCUS_ABSOLUTE, value, 2)

    def __del__(self) -> None:
        if not getattr(self, "_release", None):
            return
        if self._auto_before is not None:
            try:
                self._set(FOCUS_AUTO, self._auto_before, 1)
            except OSError as exc:
                internal_logger.warning(f"The camera's focus mode could not be set back: {exc}")
        self._release()
