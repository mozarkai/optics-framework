"""Bounded Android USB Logcat reader: device-wide by default, or UID-scoped for one package."""
import hashlib
import re
import struct
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from optics_framework.common.android_usb import ADB_TIMEOUT_S, AndroidUsbDevice
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_logs import KEPT_RECORDS, LogRecord, log_record
from optics_framework.engines.drivers.appium_logs import logcat_level

MAX_DUMP_BYTES = 8 * 1024 * 1024
_MAX_PACKET_BYTES = 5 * 1024
_NANOSECONDS = 1_000_000_000
_REPLAY_NS = _NANOSECONDS
_MAX_REPLAY_RECORDS = 65_536
_HEADER = struct.Struct("<HHiIIIII")
_PRIORITIES = {2: "V", 3: "D", 4: "I", 5: "W", 6: "E", 7: "F"}
_PACKAGE_ROW = re.compile(rb"package:([\w.]+) uid:(\d{1,10})")
_ANDROID_PACKAGE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")


def validate_android_package(package: str) -> str:
    if len(package) > 255 or not _ANDROID_PACKAGE.fullmatch(package):
        raise OpticsError(Code.E0503, f"Invalid Android package name '{package}' in capabilities.log_package")
    return package


@dataclass(frozen=True)
class DeviceIdentity:
    boot: bytes
    user: bytes
    uid: int | None = None
    apk_paths: tuple[bytes, ...] = ()


@dataclass(frozen=True)
class _StampedRecord:
    stamp_ns: int
    seq: int
    record: LogRecord


class _OrderedLogBuffer:
    """Retains the newest ``kept`` records by nanosecond timestamp while delivering each arrival once for since_last_call."""

    def __init__(self, kept: int = KEPT_RECORDS) -> None:
        self._kept = kept
        self._seq = 0
        self._history: list[_StampedRecord] = []
        self._pending: deque[_StampedRecord] = deque(maxlen=kept)
        self._pending_count = 0

    def add(self, items: list[tuple[int, LogRecord]]) -> None:
        if not items:
            return
        added: list[_StampedRecord] = []
        for stamp_ns, record in items:
            self._seq += 1
            entry = _StampedRecord(stamp_ns, self._seq, record)
            added.append(entry)
            self._pending.append(entry)
            self._pending_count += 1
        self._history.extend(added)
        self._history.sort(key=lambda item: (item.stamp_ns, item.seq))
        if len(self._history) > self._kept:
            self._history = self._history[-self._kept:]

    def read(self, since_last_call: bool) -> list[LogRecord]:
        if not since_last_call:
            return [item.record for item in self._history]
        items = list(self._pending)
        dropped = max(0, self._pending_count - len(items))
        self._pending.clear()
        self._pending_count = 0
        if dropped:
            internal_logger.warning(
                "[Get Logs] %d log lines arrived since the last read and were dropped; only the newest %d are kept",
                dropped, len(items),
            )
        items.sort(key=lambda item: (item.stamp_ns, item.seq))
        return [item.record for item in items]


def _parse_clock_boot_user(lines: list[bytes]) -> tuple[bytes, bytes, bytes]:
    if len(lines) < 3:
        raise OpticsError(Code.E0102, "ADB could not establish the Android boot, user and device time")
    clock, boot, user = lines[0].strip(), lines[1].strip(), lines[2].strip()
    if not re.fullmatch(rb"\d{1,10}\.\d{9}", clock) or not re.fullmatch(rb"[0-9a-f-]{36}", boot) or not user.isdigit():
        raise OpticsError(Code.E0102, "ADB could not establish the Android boot, user and device time")
    return clock, boot, user


def _package_uid_and_paths(packages: list[bytes], package: str, user: bytes) -> tuple[int, tuple[bytes, ...]]:
    owners = [(row[1], int(row[2])) for line in packages if (row := _PACKAGE_ROW.fullmatch(line.strip()))]
    uid = next((uid for name, uid in owners if name == package.encode()), -1)
    paths = tuple(sorted(line.strip() for line in packages if line.strip().startswith(b"package:/")))
    # Android app UIDs encode the user ID and an app ID. Shared or reserved UIDs cannot identify one app.
    if uid // 100_000 != int(user) or not 10_000 <= uid % 100_000 < 20_000 or not paths or sum(
        other_uid == uid for _, other_uid in owners
    ) != 1:
        raise OpticsError(
            Code.E0501,
            "USB application logs require an installed package with its own Android app UID",
            hint="Select the installed package for Android's current user. Shared UIDs are refused.",
        )
    return uid, paths


def _snapshot(device: AndroidUsbDevice, package: str | None, deadline: float) -> tuple[DeviceIdentity, int]:
    device.verify(deadline)
    script = "set -e; date +%s.%N; cat /proc/sys/kernel/random/boot_id; am get-current-user"
    if package is not None:
        # package is validated as an Android application ID before reaching the device shell.
        script = f"{script}; cmd package list packages -U --user current; cmd package path --user current {package} || true"
    lines = device.read("shell", "-T", script, deadline=deadline).splitlines()
    clock, boot, user = _parse_clock_boot_user(lines)
    stamp = int(clock.replace(b".", b""))
    if package is None:
        return DeviceIdentity(boot, user), stamp
    uid, paths = _package_uid_and_paths(lines[3:], package, user)
    return DeviceIdentity(boot, user, uid, paths), stamp


def _unpack_header(data: bytes, offset: int) -> tuple[int, int, int, int, int, int, int, int]:
    if len(data) - offset < _HEADER.size:
        raise OpticsError(Code.E0102, "ADB returned a partial binary Logcat header")
    size, header_size, pid, tid, sec, nanos, buffer, writer = _HEADER.unpack_from(data, offset)
    end = offset + header_size + size
    if header_size != _HEADER.size or size < 3 or size + header_size > _MAX_PACKET_BYTES or end > len(data):
        raise OpticsError(Code.E0102, "ADB returned an invalid binary Logcat record")
    return end, header_size, pid, tid, sec, nanos, buffer, writer


def _format_payload(
    pid: int, tid: int, sec: int, nanos: int, payload: bytes, packet: bytes,
) -> tuple[int, bytes, LogRecord] | None:
    priority = _PRIORITIES.get(payload[0])
    tag, separator, message = payload[1:].partition(b"\0")
    if not (priority and separator):
        return None
    text = f"{pid:5} {tid:5} {priority} {tag.decode(errors='replace')}: {message.rstrip(b'\0').decode(errors='replace')}"
    record = log_record("logcat", logcat_level(priority), text, sec + nanos / _NANOSECONDS)
    return sec * _NANOSECONDS + nanos, hashlib.blake2s(packet).digest(), record


def _decode_packet(data: bytes, offset: int, uid: int | None) -> tuple[int, tuple[int, bytes, LogRecord] | None]:
    end, header_size, pid, tid, sec, nanos, buffer, writer = _unpack_header(data, offset)
    # Logd supplies the UID from the writer's credentials. Text, tags and embedded newlines cannot supply it.
    if (uid is not None and writer != uid) or buffer not in (0, 4) or nanos >= _NANOSECONDS:
        return end, None
    return end, _format_payload(pid, tid, sec, nanos, data[offset + header_size:end], data[offset:end])


def _packets(data: bytes, uid: int | None) -> Iterator[tuple[int, bytes, LogRecord]]:
    offset = 0
    while offset < len(data):
        offset, parsed = _decode_packet(data, offset, uid)
        if parsed is not None:
            yield parsed


class AndroidUsbLogs:
    """Reads bounded binary Logcat over a pinned USB ADB transport; implements ``LogReader``."""

    def __init__(
        self,
        select_device: Callable[[float], AndroidUsbDevice],
        package: str | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        self._select_device = select_device
        self._package = validate_android_package(package) if package is not None else None
        self._device: AndroidUsbDevice | None = None
        self._identity: DeviceIdentity | None = None
        self._started = 0
        self._stamp = 0
        self._seen: Counter[tuple[int, bytes]] = Counter()
        self._buffer = _OrderedLogBuffer()
        self._lock = threading.Lock()
        self._closed = False
        if self._package is not None:
            init_deadline = time.monotonic() + ADB_TIMEOUT_S if deadline is None else deadline
            device = self._select_device(init_deadline)
            self._identity, self._started = _snapshot(device, self._package, init_deadline)
            self._device = device
            self._stamp = self._started

    @property
    def device(self) -> AndroidUsbDevice | None:
        return self._device

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def read(self, since_last_call: bool = False) -> list[LogRecord]:
        deadline = time.monotonic() + ADB_TIMEOUT_S
        with self._lock:
            if self._closed:
                raise OpticsError(Code.E0106, "USB application logs need a new session")
            try:
                self._poll(deadline)
            except OpticsError as error:
                if error.code == Code.E0106:
                    self._closed = True
                raise
            return self._buffer.read(since_last_call)

    def _check_identity(self, device: AndroidUsbDevice, expected: DeviceIdentity, floor: int, deadline: float) -> None:
        try:
            current, clock = _snapshot(device, self._package, deadline)
        except OpticsError as error:
            if error.code == Code.E0501:
                raise OpticsError(Code.E0106, "The selected Android app changed; start a new session", cause=error) from error
            raise
        if current != expected or clock < floor:
            raise OpticsError(Code.E0106, "The Android app, boot, user or clock changed; start a new session")

    def _poll(self, deadline: float) -> None:
        if self._device is None or self._identity is None:
            self._initial_unscoped_poll(deadline)
            return
        # Logd can receive entries out of timestamp order when their writers run concurrently.
        floor = max(self._started, self._stamp - _REPLAY_NS)
        self._check_identity(self._device, self._identity, floor, deadline)
        sec, nanos = divmod(max(1, floor) - 1, _NANOSECONDS)
        try:
            data = self._read_dump(self._device, f"{sec}.{nanos:09}", self._identity.uid, deadline)
        except OpticsError:
            self._device.verify(deadline)
            raise
        self._check_identity(self._device, self._identity, floor, deadline)
        self._ingest(data, floor, self._identity.uid)

    def _initial_unscoped_poll(self, deadline: float) -> None:
        device = self._select_device(deadline)
        identity, clock = _snapshot(device, None, deadline)
        try:
            data = self._read_dump(device, str(KEPT_RECORDS), None, deadline)
        except OpticsError:
            device.verify(deadline)
            raise
        self._check_identity(device, identity, 0, deadline)
        self._ingest(data, 0, None, base_stamp=clock)
        self._device = device
        self._identity = identity

    def _read_dump(self, device: AndroidUsbDevice, tail_spec: str, uid: int | None, deadline: float) -> bytes:
        # adbd sends SIGHUP to its direct child on disconnect. Keep the watchdog alive to reap Logcat.
        budget = deadline - time.monotonic() - 0.5
        if budget <= 0:
            raise OpticsError(Code.E0102, "ADB timed out while reading USB application logs")
        uid_args = (f"--uid={uid}",) if uid is not None else ()
        return device.read(
            "shell", "-T", "trap '' HUP; exec timeout", "-k", "0.2", f"{budget:.3f}",
            "logcat", "-B", "-b", "main", "-b", "crash", *uid_args,
            "-t", tail_spec, deadline=deadline, limit=MAX_DUMP_BYTES,
        )

    def _ingest(self, data: bytes, floor: int, uid: int | None, *, base_stamp: int | None = None) -> None:
        observed: Counter[tuple[int, bytes]] = Counter()
        new: list[tuple[int, LogRecord]] = []
        newest = self._stamp if base_stamp is None else base_stamp
        for stamp, digest, record in _packets(data, uid):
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
        self._buffer.add(new)
