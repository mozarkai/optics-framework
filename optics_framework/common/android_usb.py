"""Pinned ADB USB transport shared by Android USB screenshots and USB log reads."""
import shutil
import subprocess  # nosec B404 - fixed adb command, no host shell
import threading
import time
from dataclasses import dataclass

from optics_framework.common.error import Code, OpticsError

ADB_TIMEOUT_S = 5.0
_METADATA_BYTES = 1024 * 1024
_NO_USB_HINT = "Check adb devices -l or, with one USB phone attached, adb -d get-serialno."


def adb_selector(serial: str, transport_id: str | None = None) -> list[str]:
    return ["-s", serial] if transport_id is None else ["-t", transport_id]


def _check_adb_result(status: int, output: bytes, limit: int, timed_out: bool) -> tuple[int, bytes]:
    if timed_out or status == 124:
        raise OpticsError(Code.E0102, "ADB timed out while communicating with the USB Android device")
    if len(output) > limit:
        raise OpticsError(Code.E0102, "ADB exceeded the USB read limit")
    return status, output


def _run_adb(command: list[str], deadline: float, limit: int) -> tuple[int, bytes]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise OpticsError(Code.E0102, "ADB timed out while communicating with the USB Android device")
    timed_out = threading.Event()
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:  # nosec B603
            def expire() -> None:
                timed_out.set()
                process.kill()

            timer = threading.Timer(remaining, expire)
            timer.start()
            try:
                output = process.stdout.read(limit + 1) if process.stdout is not None else b""
                if len(output) > limit:
                    process.kill()
                status = process.wait()
            finally:
                timer.cancel()
                timer.join()
                if process.poll() is None:
                    process.kill()
    except OSError as exc:
        raise OpticsError(Code.E0102, "Could not run ADB for the USB Android device") from exc
    return _check_adb_result(status, output, limit, timed_out.is_set())


def _bounded_adb(command: list[str], deadline: float, limit: int) -> bytes:
    status, output = _run_adb(command, deadline, limit)
    if status:
        raise OpticsError(
            Code.E0102,
            "ADB failed while communicating with the USB Android device",
            hint="Check USB debugging, app installation, and support for logcat --uid.",
        )
    return output


@dataclass(frozen=True)
class AndroidUsbDevice:
    adb: str
    serial: str
    transport_id: str

    @classmethod
    def select(cls, serial: str | None, deadline: float) -> "AndroidUsbDevice":
        adb = shutil.which("adb")
        if adb is None:
            raise OpticsError(Code.E0501, "Android USB logs require adb on PATH")
        chosen_serial, transport_id = _usb_transport(adb, serial, deadline, Code.E0501)
        return cls(adb, chosen_serial, transport_id)

    def verify(self, deadline: float) -> None:
        _, transport_id = _usb_transport(self.adb, self.serial, deadline, Code.E0106)
        if transport_id != self.transport_id:
            raise OpticsError(Code.E0106, "The selected USB phone reconnected; start a new session")

    def command(self, *args: str) -> list[str]:
        return [self.adb, *adb_selector(self.serial, self.transport_id), *args]

    def read(self, *args: str, deadline: float, limit: int = _METADATA_BYTES) -> bytes:
        return _bounded_adb(self.command(*args), deadline, limit)


def _parse_device_row(row: list[str]) -> tuple[str, str, bool] | None:
    if row[1:2] != ["device"]:
        return None
    ids = [field.removeprefix("transport_id:") for field in row[2:] if field.startswith("transport_id:")]
    if len(ids) != 1 or not (ids[0].isascii() and ids[0].isdigit()):
        return None
    has_usb = any(field.startswith("usb:") and len(field) > 4 for field in row[2:])
    return row[0], ids[0], has_usb


def _only_usb_serial(adb: str, deadline: float) -> str | None:
    # Some ADB USB backends omit the usb: field. -d selects only a USB transport and refuses ambiguity.
    status, output = _run_adb([adb, "-d", "get-serialno"], deadline, _METADATA_BYTES)
    if status != 0:
        return None
    return output.decode(errors="replace").strip() or None


def _pick_named_usb(adb: str, rows: list[list[str]], serial: str, deadline: float) -> tuple[str, str] | None:
    matches = [row for row in rows if row[0] == serial]
    if len(matches) != 1:
        return None
    parsed = _parse_device_row(matches[0])
    if parsed is None:
        return None
    row_serial, transport_id, has_usb = parsed
    if has_usb or _only_usb_serial(adb, deadline) == serial:
        return row_serial, transport_id
    return None


def _match_only_usb(adb: str, parsed: list[tuple[str, str, bool]], deadline: float) -> tuple[str, str] | None:
    only = _only_usb_serial(adb, deadline)
    if only is None:
        return None
    matches = [item for item in parsed if item[0] == only]
    return (matches[0][0], matches[0][1]) if len(matches) == 1 else None


def _pick_single_usb(adb: str, rows: list[list[str]], deadline: float, code: Code) -> tuple[str, str] | None:
    parsed = [item for row in rows if (item := _parse_device_row(row)) is not None]
    usb_rows = [item for item in parsed if item[2]]
    if len(usb_rows) > 1:
        raise OpticsError(
            code,
            "Multiple USB Android devices are attached; set capabilities.serial on usb_screenshot",
            hint=_NO_USB_HINT,
        )
    if len(usb_rows) == 1:
        row_serial, transport_id, _ = usb_rows[0]
        if len(parsed) == 1 or _only_usb_serial(adb, deadline) == row_serial:
            return row_serial, transport_id
        return None
    return _match_only_usb(adb, parsed, deadline)


def _usb_transport(adb: str, serial: str | None, deadline: float, code: Code) -> tuple[str, str]:
    listing = _bounded_adb([adb, "devices", "-l"], deadline, _METADATA_BYTES)
    rows = [
        parts for line in listing.decode(errors="replace").splitlines()
        if (parts := line.split()) and line.strip() != "List of devices attached"
    ]
    found = _pick_named_usb(adb, rows, serial, deadline) if serial is not None else _pick_single_usb(adb, rows, deadline, code)
    if found is not None:
        return found
    raise OpticsError(
        code,
        "Android USB logs require one authorized ADB USB transport for the selected serial",
        hint=_NO_USB_HINT,
    )
