"""ADB identity shared by an Android USB screenshot and its opt-in log reader."""
import shutil
import subprocess  # nosec B404 - fixed adb command, no host shell
import threading
import time
from dataclasses import dataclass

from optics_framework.common.error import Code, OpticsError

ADB_TIMEOUT_S = 5
_METADATA_BYTES = 1024 * 1024


def adb_selector(serial: str, transport_id: str | None = None) -> list[str]:
    return ["-s", serial] if transport_id is None else ["-t", transport_id]


def _bounded_adb(command: list[str], deadline: float, limit: int) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise OpticsError(Code.E0102, "ADB timed out while reading USB application logs")
    timed_out = threading.Event()
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:  # nosec B603
            def expire() -> None:
                timed_out.set()
                process.kill()

            timer = threading.Timer(remaining, expire)
            timer.start()
            try:
                output = process.stdout.read(limit + 1)
                if len(output) > limit:
                    process.kill()
                status = process.wait()
            finally:
                timer.cancel()
                timer.join()
                if process.poll() is None:
                    process.kill()
    except OSError as exc:
        raise OpticsError(Code.E0102, "Could not run ADB for USB application logs") from exc
    if timed_out.is_set() or status == 124:
        raise OpticsError(Code.E0102, "ADB timed out while reading USB application logs")
    if len(output) > limit:
        raise OpticsError(Code.E0102, "ADB exceeded the USB application log read limit")
    if status:
        raise OpticsError(Code.E0102, "ADB failed while reading USB application logs",
                          hint="Check USB debugging, app installation, and support for logcat --uid.")
    return output


@dataclass(frozen=True)
class AndroidUsbDevice:
    adb: str
    serial: str
    transport_id: str

    @classmethod
    def select(cls, serial: str, deadline: float) -> "AndroidUsbDevice":
        adb = shutil.which("adb")
        if adb is None:
            raise OpticsError(Code.E0501, "USB application logs require adb on PATH")
        transport_id = _usb_transport(adb, serial, deadline, Code.E0501)
        return cls(adb, serial, transport_id)

    def verify(self, deadline: float) -> None:
        if _usb_transport(self.adb, self.serial, deadline, Code.E0106) != self.transport_id:
            raise OpticsError(Code.E0106, "The selected USB phone reconnected; start a new BLE session")

    def command(self, *args: str) -> list[str]:
        return [self.adb, *adb_selector(self.serial, self.transport_id), *args]

    def read(self, *args: str, deadline: float, limit: int = _METADATA_BYTES) -> bytes:
        return _bounded_adb(self.command(*args), deadline, limit)


def _usb_transport(adb: str, serial: str, deadline: float, code: Code) -> str:
    listing = _bounded_adb([adb, "devices", "-l"], deadline, _METADATA_BYTES)
    rows = [line.split() for line in listing.decode(errors="replace").splitlines()]
    matches = [row for row in rows if row and row[0] == serial]
    if len(matches) == 1:
        row = matches[0]
        ids = [field.removeprefix("transport_id:") for field in row[2:] if field.startswith("transport_id:")]
        usb = any(field.startswith("usb:") and len(field) > 4 for field in row[2:])
        if row[1:2] == ["device"] and len(ids) == 1 and ids[0].isascii() and ids[0].isdigit():
            if usb or _is_only_usb_device(adb, serial, deadline):
                return ids[0]
    raise OpticsError(code, "USB application logs require one authorized ADB USB transport for the selected serial",
                      hint="Check adb devices -l or, with one USB phone attached, adb -d get-serialno.")


def _is_only_usb_device(adb: str, serial: str, deadline: float) -> bool:
    # Some ADB USB backends omit the USB path. -d selects only a USB transport and refuses ambiguity.
    try:
        return _bounded_adb([adb, "-d", "get-serialno"], deadline, _METADATA_BYTES).strip() == serial.encode()
    except OpticsError:
        return False
