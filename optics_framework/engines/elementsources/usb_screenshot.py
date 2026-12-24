import json
import shutil
import subprocess  # nosec B404 - fixed adb and devicectl argument lists, never a shell
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from optics_framework.common.android_usb import ADB_TIMEOUT_S, AndroidUsbDevice, adb_selector
from optics_framework.common.caller_policy import refuse_server_read
from optics_framework.common.elementsource_interface import EncodedScreenshotSource
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_logs import LogReader
from optics_framework.engines.drivers.android_usb_logs import AndroidUsbLogs

CAPTURE_TIMEOUT_S = 20
LIST_TIMEOUT_S = 15


class Capabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # An Android serial or an iOS UDID; optional when one device is attached.
    serial: Optional[str] = None
    # Taken from the driver when unset.
    platform: Optional[Literal["android", "ios"]] = None
    # Optional Android package ID to scope USB Get Logs to that app's exclusive UID.
    log_package: Optional[str] = Field(None, min_length=1, max_length=255)


@dataclass(frozen=True)
class UsbLogBinding:
    reader: LogReader
    capture_pinned: Callable[[], Optional[bytes]]


@dataclass(frozen=True)
class UsbPlatform:
    tool: str
    missing: str
    hint: str
    devices: Callable[[], list[str]]
    capture: Callable[[str], bytes]
    open_logs: Optional[Callable[[Callable[[], Optional[str]], Optional[str]], UsbLogBinding]] = None


def _remote_config(driver: Optional[Any], config: Optional[dict[str, Any]]) -> Any:
    session_cfg = getattr(getattr(getattr(driver, "event_sdk", None), "config_handler", None), "config", None)
    if session_cfg is not None:
        return session_cfg
    if isinstance(config, dict) and config.get("remote_caller") is True:
        return SimpleNamespace(remote_caller=True)
    return None


class UsbScreenshot(EncodedScreenshotSource):
    """Reads the screen (and local USB logs where supported) of a phone on USB; it never acts, so taps stay with the driver."""

    DEPENDENCY_TYPE = "elements_sources"
    NAME = "usb_screenshot"
    ACCEPTS_ANY_DRIVER = True

    def __init__(self, config: Optional[dict[str, Any]] = None, driver: Optional[Any] = None) -> None:
        refuse_server_read(_remote_config(driver, config), "usb_screenshot")
        try:
            caps = Capabilities(**(config or {}).get("capabilities", {}))
        except ValidationError as exc:
            raise OpticsError(Code.E0503, message=f"Invalid usb_screenshot capabilities: {exc}") from exc
        self.driver = driver
        name = caps.platform or (driver.device_platform() if driver is not None else None)
        self.platform = usb_platform(name)
        if shutil.which(self.platform.tool) is None:
            raise OpticsError(Code.E0501, message=self.platform.missing)
        self.serial = caps.serial
        self._log_binding: Optional[UsbLogBinding] = None
        self._attach_logs(caps.log_package)

    def _attach_logs(self, log_package: Optional[str]) -> None:
        if self.platform.open_logs is None:
            if log_package is not None:
                raise OpticsError(Code.E0501, "usb_screenshot capabilities.log_package is currently supported only on Android")
            return
        if self.driver is None and log_package is None:
            return
        if self.driver is not None and self.driver.supports("read_logs"):
            return
        binding = self.platform.open_logs(lambda: self.serial, log_package)
        self._log_binding = binding
        if self.driver is not None:
            self.driver.attach_log_reader(binding.reader)

    def capture_screenshot_bytes(self) -> bytes:
        if self._log_binding is not None:
            pinned = self._log_binding.capture_pinned()
            if pinned is not None:
                return pinned
        if self.serial is None:
            self.serial = only_device(self.platform)
        return self.platform.capture(self.serial)

    def close(self) -> None:
        if self._log_binding is not None:
            self._log_binding.reader.close()
            if self.driver is not None:
                self.driver.attach_log_reader(None)
            self._log_binding = None


def usb_platform(name: Optional[str]) -> UsbPlatform:
    if name not in PLATFORMS:
        found = f"the driver's platform is {name}" if name else "the driver names no platform"
        raise OpticsError(Code.E0501, message=f"usb_screenshot reads Android and iOS phones, but {found}; set capabilities.platform")
    return PLATFORMS[name]


def only_device(platform: UsbPlatform) -> str:
    """The serial of the one device of ``platform`` attached to this computer."""
    attached = platform.devices()
    if len(attached) != 1:
        found = ", ".join(attached) or "none"
        raise OpticsError(Code.E0501, message=f"usb_screenshot needs exactly one attached device or capabilities.serial; attached: {found}")
    return attached[0]


def _android_devices() -> list[str]:
    lines = _run(["adb", "devices"], "adb", LIST_TIMEOUT_S, Code.E0501).stdout.decode().splitlines()[1:]
    return [line.split()[0] for line in lines if line.endswith("\tdevice")]


def _android_capture(serial: str) -> bytes:
    return _run(["adb", *adb_selector(serial), "exec-out", "screencap", "-p"], "adb").stdout


def _open_android_logs(get_serial: Callable[[], Optional[str]], log_package: Optional[str]) -> UsbLogBinding:
    reader = AndroidUsbLogs(
        lambda deadline: AndroidUsbDevice.select(get_serial(), deadline),
        log_package,
        deadline=time.monotonic() + ADB_TIMEOUT_S if log_package is not None else None,
    )

    def capture_pinned() -> Optional[bytes]:
        device = reader.device
        if device is None:
            return None
        device.verify(time.monotonic() + ADB_TIMEOUT_S)
        return _run(device.command("exec-out", "screencap", "-p"), "adb").stdout

    return UsbLogBinding(reader=reader, capture_pinned=capture_pinned)


def _ios_devices() -> list[str]:
    with tempfile.TemporaryDirectory() as folder:
        listing = Path(folder) / "devices.json"
        _run(["xcrun", "devicectl", "list", "devices", "--quiet", "--json-output", str(listing)], "devicectl", LIST_TIMEOUT_S, Code.E0501)
        devices = json.loads(listing.read_text())["result"]["devices"]
    return [
        device["hardwareProperties"]["udid"]
        for device in devices
        if device["hardwareProperties"].get("reality") == "physical"
        and device["connectionProperties"].get("tunnelState") not in (None, "unavailable")
    ]


def _ios_capture(serial: str) -> bytes:
    with tempfile.TemporaryDirectory() as folder:
        shot = Path(folder) / "screen.png"
        _run(["xcrun", "devicectl", "device", "capture", "screenshot", "--quiet",
              "--device", serial, "--destination", str(shot)], "devicectl")
        return shot.read_bytes()


def _run(command: list[str], tool: str, timeout: float = CAPTURE_TIMEOUT_S, code: Code = Code.E0303) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout, check=False)  # nosec B603
    except subprocess.TimeoutExpired as exc:
        raise OpticsError(code, message=f"{tool} did not answer within {timeout:g} s") from exc
    if result.returncode != 0:
        said = [line.strip() for line in result.stderr.decode(errors="replace").splitlines() if line.strip()]
        reason = next((line for line in said if line.lower().startswith(("error", "adb: error"))), said[0] if said else f"exit {result.returncode}")
        raise OpticsError(code, message=f"{tool} failed: {reason}")
    return result


PLATFORMS = {
    "android": UsbPlatform(
        tool="adb",
        missing="usb_screenshot needs adb: install the Android platform tools and put adb on PATH",
        hint="Plug the phone in, turn on USB debugging and accept the prompt on the phone; check with adb devices.",
        devices=_android_devices,
        capture=_android_capture,
        open_logs=_open_android_logs,
    ),
    "ios": UsbPlatform(
        tool="xcrun",
        missing="usb_screenshot needs devicectl: run on a Mac with Xcode installed",
        hint="Plug the phone in, turn on Developer Mode and trust this Mac; check with xcrun devicectl list devices.",
        devices=_ios_devices,
        capture=_ios_capture,
    ),
}
