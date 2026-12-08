"""Local journal for a split pool. Each assignment and settlement is a SQLite transaction."""
import hashlib
import hmac
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.common.Junit_eventhandler import run_plan
from optics_framework.common.models import CaseKind
from optics_framework.common.utils import split_store_as, var_refs
from optics_framework.helper.version import VERSION

_SCHEMA = 1
_EVENTS = TypeAdapter(list[Event])
_TERMINAL = {EventStatus.PASS, EventStatus.FAIL, EventStatus.ERROR, EventStatus.NOT_RUN}
_BROWSER_SETTINGS = {
    "action_timeout_ms", "browser", "channel", "device", "element_timeout_ms", "headless",
    "navigation_timeout_ms", "navigation_wait_until", "settle_timeout_ms", "trace_on_failure", "viewport",
}
_INDEPENDENT_KEYWORDS = {
    "assert_absence", "assert_presence", "close_and_terminate_app", "enter_text", "enter_text_direct",
    "get_text", "launch_app", "long_press_element", "press_element", "sleep",
}


class CheckpointError(Exception):
    """An unsupported suite or a checkpoint the caller cannot safely use."""


@dataclass(frozen=True)
class AssignmentRecord:
    device: str
    attempt: str
    events: list[Event] | None


def _signature(project, key: bytes) -> str:
    config = project.config
    inputs = {
        "version": VERSION,
        "config": config.model_dump(mode="json"),
        "devices": project.devices,
        "selection": list(project.filtered_test_cases.items()),
        "modules": project.modules_data.model_dump(mode="json"),
        "elements": project.elements_data.model_dump(mode="json"),
    }
    return hmac.new(key, json.dumps(inputs, sort_keys=True).encode(), hashlib.sha256).hexdigest()


def check_suite(project) -> None:
    config = project.config
    if config.popup_rules or config.ai_self_heal or project.error_definitions_data.errors:
        raise CheckpointError("Recovery requires a suite without popup rules, AI self-heal or custom error detection.")
    if config.event_attributes_json:
        raise CheckpointError("Recovery does not support external event attributes.")
    common = set(project.elements_data.elements)
    for name in project.devices:
        _check_device(config, project.entries[name])
    known = common | set.intersection(*(set(config.devices[name].values) for name in project.devices))
    node = project.execution_queue
    previous = None
    while node:
        _check_case(node, known, after_setup=previous is CaseKind.SETUP)
        previous = node.kind
        node = node.next


def _check_device(config, name: str) -> None:
    if config.devices[name].lease is not None:
        raise CheckpointError("Recovery requires devices without cloud leases.")
    device = config.for_device(name)
    if device.popup_rules or _has_vision(device):
        raise CheckpointError("Recovery supports browser locators without popup rules or vision models.")
    drivers = [(driver, details) for source in device.driver_sources for driver, details in source.items() if details.enabled]
    if len(drivers) != 1 or drivers[0][0] != "playwright":
        raise CheckpointError("Recovery requires fresh local Playwright devices.")
    details = drivers[0][1]
    if details.url or set(details.capabilities) - _BROWSER_SETTINGS:
        raise CheckpointError("Recovery requires local Playwright launch settings without persistent or external inputs.")


def _has_vision(config) -> bool:
    return any(details.enabled for source in (*config.image_detection, *config.text_detection)
               for details in source.values())


def _check_case(node, known: set[str], *, after_setup: bool) -> None:
    if node.kind in {CaseKind.SUITE_SETUP, CaseKind.SUITE_TEARDOWN}:
        raise CheckpointError("Recovery requires per-case setup and teardown. Move suite hooks into each case.")
    module = node.modules_head
    first = module.keywords_head if module else None
    starts_unit = node.kind is CaseKind.SETUP or (node.kind is CaseKind.TEST and not after_setup)
    if starts_unit and (first is None or _keyword(first.name) != "launch_app"):
        raise CheckpointError(f"Recovery requires {node.name!r} to start with Launch App in the case or its setup.")
    while module:
        step = module.keywords_head
        while step:
            _check_keyword(step.name, step.params, known)
            step = step.next
        module = module.next


def _keyword(name: str) -> str:
    return "_".join(name.split()).lower()


def _check_keyword(name: str, params: list[str], known: set[str]) -> None:
    keyword = _keyword(name)
    if keyword not in _INDEPENDENT_KEYWORDS:
        raise CheckpointError(f"Recovery does not support the keyword {name!r}. Use independent browser steps.")
    if split_store_as(params)[1] is not None:
        raise CheckpointError("Recovery does not support writing shared variables with store_as.")
    if any(not ref.escaped and ref.name not in known for param in params for ref in var_refs(param)):
        raise CheckpointError("Recovery requires variables defined in the project or on every selected device.")
    if keyword == "launch_app" and (not params or not params[0].removeprefix("app_identifier=").startswith(("http://", "https://"))):
        raise CheckpointError("Recovery requires Launch App to name an HTTP(S) URL in each case's setup.")


@contextmanager
def open_checkpoint(path: Path, project, *, resume: bool, replay: bool):
    """The owner DB holds a process-lifetime lock, independently of journal write transactions."""
    path = path.resolve()
    if path.is_relative_to(Path(project.folder_path)):
        raise CheckpointError("Put the checkpoint directory outside the project.")
    try:
        if not resume:
            path.mkdir(mode=0o700)
        if not path.is_dir() or (resume and not (path / "run.sqlite3").is_file()):
            raise CheckpointError(f"No checkpoint at {path}. Pass a directory created with --checkpoint.")
        with closing(sqlite3.connect(path / "owner.sqlite3", timeout=0)) as owner:
            try:
                owner.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as error:
                raise CheckpointError(f"Cannot lock {path}. Check permissions and whether another pool owns it.") from error
            with closing(sqlite3.connect(path / "run.sqlite3")) as db:
                yield Checkpoint(path, db, project, resume=resume, replay=replay)
    except FileExistsError as error:
        raise CheckpointError(f"{path} already exists. Use --resume or choose a new directory.") from error
    except (sqlite3.Error, OSError, ValueError) as error:
        raise CheckpointError(f"Cannot use checkpoint {path}. Check its schema, integrity and directory permissions.") from error


class Checkpoint:
    def __init__(self, path: Path, db: sqlite3.Connection, project, *, resume: bool, replay: bool):
        self.path, self.db, self.replay = path, db, replay
        generation = uuid4().hex
        self.attempt = f"attempts/{generation}"
        self.output = path / self.attempt
        if resume:
            self._validate(project)
        else:
            self._create(project)
        self.previous = self._load(project.devices)
        self.output.mkdir(parents=True)

    def _create(self, project) -> None:
        key = uuid4().bytes
        self.db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE identity (key BLOB NOT NULL, signature TEXT NOT NULL);
            CREATE TABLE cases (name TEXT PRIMARY KEY, device TEXT, attempt TEXT, events TEXT);
            CREATE TABLE replays (name TEXT NOT NULL, device TEXT NOT NULL, attempt TEXT NOT NULL);
        """)
        with self.db:
            self.db.execute(f"PRAGMA user_version = {_SCHEMA}")
            self.db.execute("INSERT INTO identity VALUES (?, ?)", (key, _signature(project, key)))
            self.db.executemany("INSERT INTO cases(name) VALUES (?)", ((case,) for case in self._cases(project)))

    @staticmethod
    def _cases(project) -> list[str]:
        return [case.name for case in run_plan(project.execution_queue) if case.kind == CaseKind.TEST.value]

    def _validate(self, project) -> None:
        version, = self.db.execute("PRAGMA user_version").fetchone()
        if version != _SCHEMA:
            raise CheckpointError(f"Checkpoint schema {version} is unsupported. Use the Optics release that created it.")
        [(key, signature)] = self.db.execute("SELECT key, signature FROM identity")
        if not isinstance(key, bytes) or not isinstance(signature, str):
            raise CheckpointError("Checkpoint identity is malformed. Restore the original checkpoint directory.")
        if not hmac.compare_digest(signature, _signature(project, key)):
            raise CheckpointError("Checkpoint inputs changed. Restore the original project, selection and devices, or start a new checkpoint.")
        if {name for name, in self.db.execute("SELECT name FROM cases")} != set(self._cases(project)):
            raise CheckpointError("Checkpoint case list is malformed. Restore the original checkpoint directory.")

    def _load(self, devices: list[str]) -> dict[str, AssignmentRecord]:
        previous = {}
        for name, device, attempt, payload in self.db.execute("SELECT name, device, attempt, events FROM cases"):
            if device is None and attempt is None and payload is None:
                continue
            self._validate_assignment(device, attempt, devices)
            events = _EVENTS.validate_json(payload) if payload is not None else None
            if events is not None and (not _has_result(name, events) or any(
                event.extra.get("device") != device or event.extra.get("pool_attempt") != attempt for event in events
            )):
                raise CheckpointError("Checkpoint result is malformed. Restore the original checkpoint directory.")
            previous[name] = AssignmentRecord(device, attempt, events)
        for _, device, attempt in self.replays():
            self._validate_assignment(device, attempt, devices)
        return previous

    @staticmethod
    def _validate_assignment(device: str, attempt: str, devices: list[str]) -> None:
        if device not in devices or not isinstance(attempt, str) or not attempt.startswith("attempts/"):
            raise CheckpointError("Checkpoint assignment is malformed. Restore the original checkpoint directory.")
        generation = attempt.removeprefix("attempts/")
        if len(generation) != 32 or any(char not in "0123456789abcdef" for char in generation):
            raise CheckpointError("Checkpoint attempt is malformed. Restore the original checkpoint directory.")

    def assign(self, case: str, device: str) -> None:
        with self.db:
            if self.replay and (old := self.previous.pop(case, None)) is not None:
                self.db.execute("INSERT INTO replays VALUES (?, ?, ?)", (case, old.device, old.attempt))
            self.db.execute("UPDATE cases SET device = ?, attempt = ? WHERE name = ?", (device, self.attempt, case))

    def settle(self, case: str, events: list[Event]) -> bool:
        if not _has_result(case, events):
            return False
        with self.db:
            self.db.execute("UPDATE cases SET events = ? WHERE name = ?", (_EVENTS.dump_json(events), case))
        return True

    def assignments(self):
        return self.db.execute("SELECT name, device, attempt FROM cases WHERE device IS NOT NULL AND events IS NULL")

    def replays(self):
        return self.db.execute("SELECT name, device, attempt FROM replays")


def _has_result(case: str, events: list[Event]) -> bool:
    return any(event.entity_type == EntityType.TEST_CASE and event.name == case and event.status in _TERMINAL for event in events)
