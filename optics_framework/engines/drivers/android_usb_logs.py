"""Bounded, application-scoped Logcat reads for a BLE session."""
import hashlib
import re
import struct
import threading
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from operator import itemgetter

from optics_framework.common.android_usb import ADB_TIMEOUT_S, AndroidUsbDevice
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_logs import LogRecord, SessionLog, log_record
from optics_framework.engines.drivers.appium_logs import logcat_level

MAX_DUMP_BYTES = 8 * 1024 * 1024
_MAX_PACKET_BYTES = 5 * 1024
_NANOSECONDS = 1_000_000_000
_REPLAY_NS = _NANOSECONDS
_MAX_REPLAY_RECORDS = 65_536
_HEADER = struct.Struct("<HHiIIIII")
_PRIORITIES = {2: "V", 3: "D", 4: "I", 5: "W", 6: "E", 7: "F"}
_PACKAGE_ROW = re.compile(rb"package:([\w.]+) uid:(\d{1,10})")


@dataclass(frozen=True)
class AppIdentity:
    boot: bytes
    user: bytes
    uid: int
    apk_paths: tuple[bytes, ...]


def _app_snapshot(device: AndroidUsbDevice, package: str, deadline: float) -> tuple[AppIdentity, int]:
    device.verify(deadline)
    # The package is validated as an Android application ID before reaching the device shell.
    output = device.read("shell", "-T", (
        "set -e; date +%s.%N; cat /proc/sys/kernel/random/boot_id; am get-current-user; "
        "cmd package list packages -U --user current; "
        f"cmd package path --user current {package} || true"
    ), deadline=deadline)
    clock, boot, user, *packages = output.splitlines() if output.count(b"\n") >= 3 else (b"", b"", b"")
    if not re.fullmatch(rb"\d{1,10}\.\d{9}", clock) or not re.fullmatch(rb"[0-9a-f-]{36}", boot) or not user.isdigit():
        raise OpticsError(Code.E0102, "ADB could not establish the Android boot, user and device time")
    owners = [(row[1], int(row[2])) for line in packages if (row := _PACKAGE_ROW.fullmatch(line))]
    uid = next((uid for name, uid in owners if name == package.encode()), -1)
    paths = tuple(sorted(line for line in packages if line.startswith(b"package:/")))
    # Android app UIDs encode the user ID and an app ID. Shared or reserved UIDs cannot identify one app.
    if uid // 100_000 != int(user) or not 10_000 <= uid % 100_000 < 20_000 or not paths or sum(
        other_uid == uid for _, other_uid in owners
    ) != 1:
        raise OpticsError(Code.E0501, "USB application logs require an installed package with its own Android app UID",
                          hint="Select the installed package for Android's current user. Shared UIDs are refused.")
    return AppIdentity(boot, user, uid, paths), int(clock.replace(b".", b""))


def _packets(data: bytes, uid: int) -> Iterator[tuple[int, bytes, LogRecord]]:
    offset = 0
    while offset < len(data):
        if len(data) - offset < _HEADER.size:
            raise OpticsError(Code.E0102, "ADB returned a partial binary Logcat header")
        size, header_size, pid, tid, sec, nanos, buffer, writer = _HEADER.unpack_from(data, offset)
        end = offset + header_size + size
        if header_size != _HEADER.size or size < 3 or size + header_size > _MAX_PACKET_BYTES or end > len(data):
            raise OpticsError(Code.E0102, "ADB returned an invalid binary Logcat record")
        payload = data[offset + header_size:end]
        packet = data[offset:end]
        offset = end
        # Logd supplies the UID from the writer's credentials. Text, tags and embedded newlines cannot supply it.
        if writer != uid or buffer not in (0, 4) or nanos >= _NANOSECONDS:
            continue
        priority = _PRIORITIES.get(payload[0])
        tag, separator, message = payload[1:].partition(b"\0")
        if priority and separator:
            text = f"{pid:5} {tid:5} {priority} {tag.decode(errors='replace')}: {message.rstrip(b'\0').decode(errors='replace')}"
            yield sec * _NANOSECONDS + nanos, hashlib.blake2s(packet).digest(), log_record(
                "logcat", logcat_level(priority), text, sec + nanos / _NANOSECONDS,
            )


class AndroidUsbLogs:
    def __init__(self, device: AndroidUsbDevice, package: str, deadline: float):
        self._device = device
        self._package = package
        self._app, self._started = _app_snapshot(device, package, deadline)
        self._stamp = self._started
        self._seen: Counter[tuple[int, bytes]] = Counter()
        self._logs = SessionLog()
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def read(self, since_last_call: bool) -> list[LogRecord]:
        deadline = time.monotonic() + ADB_TIMEOUT_S
        with self._lock:
            if self._closed:
                raise OpticsError(Code.E0106, "USB application logs need a new BLE session")
            try:
                self._poll(deadline)
            except OpticsError as error:
                if error.code == Code.E0106:
                    self._closed = True
                raise
            return sorted(self._logs.read(since_last_call), key=itemgetter("timestamp"))

    def _check_identity(self, deadline: float) -> None:
        try:
            current, clock = _app_snapshot(self._device, self._package, deadline)
        except OpticsError as error:
            if error.code == Code.E0501:
                raise OpticsError(Code.E0106, "The selected Android app changed; start a new BLE session", cause=error) from error
            raise
        if current != self._app or clock < self._stamp:
            raise OpticsError(Code.E0106, "The Android app, boot, user or clock changed; start a new BLE session")

    def _poll(self, deadline: float) -> None:
        self._check_identity(deadline)
        # Logd can receive entries out of timestamp order when their writers run concurrently.
        floor = max(self._started, self._stamp - _REPLAY_NS)
        sec, nanos = divmod(floor - 1, _NANOSECONDS)
        try:
            data = self._read_dump(sec, nanos, deadline)
        except OpticsError:
            self._device.verify(deadline)
            raise
        self._check_identity(deadline)
        self._logs.add(self._new_records(data, floor))

    def _read_dump(self, sec: int, nanos: int, deadline: float) -> bytes:
        # adbd sends SIGHUP to its direct child on disconnect. Keep the watchdog alive to reap Logcat.
        budget = deadline - time.monotonic() - 0.5
        if budget <= 0:
            raise OpticsError(Code.E0102, "ADB timed out while reading USB application logs")
        return self._device.read(
            "shell", "-T", "trap '' HUP; exec timeout", "-k", "0.2", f"{budget:.3f}",
            "logcat", "-B", "-b", "main", "-b", "crash", f"--uid={self._app.uid}",
            "-t", f"{sec}.{nanos:09}", deadline=deadline, limit=MAX_DUMP_BYTES,
        )

    def _new_records(self, data: bytes, floor: int) -> list[LogRecord]:
        observed: Counter[tuple[int, bytes]] = Counter()
        new: list[tuple[int, LogRecord]] = []
        newest = self._stamp
        for stamp, digest, record in _packets(data, self._app.uid):
            if stamp < floor:
                continue
            key = stamp, digest
            observed[key] += 1
            newest = max(newest, stamp)
            if observed[key] > self._seen[key]:
                new.append((stamp, record))
        cutoff = max(self._started, newest - _REPLAY_NS)
        seen = Counter({key: count for key, count in (self._seen | observed).items() if key[0] >= cutoff})
        if len(seen) > _MAX_REPLAY_RECORDS:
            raise OpticsError(Code.E0102, "Logcat exceeded the USB application log replay limit")
        self._seen, self._stamp = seen, newest
        new.sort(key=itemgetter(0))
        return [record for _, record in new]
