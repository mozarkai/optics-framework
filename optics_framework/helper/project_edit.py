"""Add steps, elements and test case steps to a project's own CSV and YAML text without changing a byte already there.

Every edit inserts text and nothing else. Before the new text is returned it is read back the way ``optics execute``
reads a project, and refused unless the project it holds is the old one with exactly the asked additions.
"""
import csv
import inspect
import io
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Callable

import yaml

from optics_framework.api.keywords import keyword_shapes
from optics_framework.common.agent_core import keyword_params, runner_params
from optics_framework.common.config_handler import BASE_KEY, compose_yaml, config_from, is_devices_block, parse_yaml
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import SENSITIVE_PREFIX
from optics_framework.common.models import DeviceStep
from optics_framework.common.runner.data_reader import (
    CSVDataReader, YAMLDataReader, is_element_id_column, parse_module_step,
)
from optics_framework.common.runner.step_params import split_params_by_signature
from optics_framework.common.utils import SKIP_SCAN_DIRS, escape_csv_value, skip_scan_dir
from optics_framework.helper.execute import identify_file_content, load_elements, load_modules, load_test_cases

PROJECT_SUFFIXES = (".csv", ".yml", ".yaml")
MODULES, ELEMENTS, TEST_CASES = "modules", "elements", "test_cases"
YAML_SECTIONS = {TEST_CASES: "Test Cases", MODULES: "Modules", ELEMENTS: "Elements"}
CSV_HEADERS = {
    MODULES: ["module_name", "module_step", "param_1"],
    ELEMENTS: ["Element_Name", "Element_ID"],
    TEST_CASES: ["test_case", "test_step"],
}
_ENV_NAME = re.compile(r"[A-Za-z_]\w*")
# A stored value whose name holds "secret" is masked in every log line (logging_config.SECRET_NAME_WORDS).
MASKED_STORE_PREFIX = "secret_"
READ_DATA = "Read Data"
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r|$)")
_NEWLINE = re.compile(r"\r\n|\n|\r")


@dataclass(frozen=True)
class Step:
    """A keyword and its params by name; ``secrets`` names, for a param, the environment variable a run reads it from."""
    keyword: str
    params: Mapping[str, str] = field(default_factory=dict)
    secrets: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AddSteps:
    module: str
    steps: Sequence[Step]
    file: str | None = None


@dataclass(frozen=True)
class AddElement:
    name: str
    locators: Sequence[str]
    file: str | None = None


@dataclass(frozen=True)
class AddTestStep:
    test_case: str
    module: str
    device: str = ""
    file: str | None = None


Change = AddSteps | AddElement | AddTestStep


@dataclass
class Project:
    """A project as ``optics execute`` reads it, and the files that define each name."""
    test_cases: dict[str, list[str]]
    modules: dict[str, list[tuple[str, list[str]]]]
    elements: dict[str, list[str]]
    kinds: dict[str, set[str]]
    defined_in: dict[str, dict[str, list[str]]]

    def owners(self, kind: str, name: str) -> list[str]:
        return self.defined_in[kind].get(name, [])

    def files_of(self, kind: str) -> list[str]:
        return [name for name, kinds in self.kinds.items() if kind in kinds]


def refuse(message: str, hint: str | None = None, cause: BaseException | None = None) -> OpticsError:
    return OpticsError(Code.E0501, message=message, hint=hint, cause=cause)


def _invalid_relpath(name: str, path: PurePosixPath) -> bool:
    if not path.parts or path.is_absolute() or name.endswith("/") or path.as_posix() != name:
        return True
    if any(part in ("", ".", "..") for part in path.parts):
        return True
    return any(ch in name for ch in ("\\", ":", "\0"))


def _read_by_runner(name: str) -> bool:
    """False for a file in a folder that optics execute does not read (hidden folders or ``SKIP_SCAN_DIRS``)."""
    return not any(skip_scan_dir(part) for part in PurePosixPath(name).parts[:-1])


def checked_name(name: str) -> str:
    """A project file's name relative to the project folder, refused when it could leave the folder."""
    path = PurePosixPath(name)
    if _invalid_relpath(name, path) or path.suffix.lower() not in PROJECT_SUFFIXES:
        raise refuse(f"{name!r} is not a project file name: give a .csv, .yml or .yaml path inside the project folder")
    return name


def _check_paths(files: Mapping[str, str]) -> None:
    seen_lower: dict[str, str] = {}
    dirs_lower: set[str] = set()
    for name in files:
        low = name.lower()
        if low in seen_lower:
            raise refuse(f"{name!r} and {seen_lower[low]!r} name the same file on case-insensitive filesystems")
        seen_lower[low] = name
        for parent in PurePosixPath(low).parents:
            if parent.parts:
                dirs_lower.add(parent.as_posix())
    for low, orig in seen_lower.items():
        if low in dirs_lower:
            raise refuse(f"{orig!r} collides with a folder name in the same project")


@contextmanager
def _on_disk(files: Mapping[str, str]) -> Iterator[dict[str, str]]:
    """The files written to a folder of their own, so the runner's own readers read them."""
    _check_paths(files)
    with tempfile.TemporaryDirectory(prefix="optics-project-") as root:
        paths = {}
        try:
            for name in sorted(files):
                path = os.path.join(root, *PurePosixPath(name).parts)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8", newline="") as stream:
                    stream.write(files[name])
                paths[name] = path
        except (OSError, UnicodeError) as exc:
            raise refuse("Could not stage project files for reading", cause=exc) from exc
        yield paths


def _collect_defined_in(paths: Mapping[str, str], kinds: Mapping[str, set[str]]) -> dict[str, dict[str, list[str]]]:
    csv_reader, yaml_reader = CSVDataReader(), YAMLDataReader()
    defined_in: dict[str, dict[str, list[str]]] = {kind: {} for kind in YAML_SECTIONS}
    for name in sorted(paths):
        reader = csv_reader if name.lower().endswith(".csv") else yaml_reader
        owned = {
            TEST_CASES: reader.read_test_cases(paths[name]) if TEST_CASES in kinds[name] else {},
            MODULES: reader.read_module_names(paths[name]) if MODULES in kinds[name] else set(),
            ELEMENTS: reader.read_elements(paths[name]) if ELEMENTS in kinds[name] else {},
        }
        for kind, names in owned.items():
            for owned_name in names:
                defined_in[kind].setdefault(owned_name, []).append(name)
    return defined_in


def read_project(files: Mapping[str, str], *, required: set[str] | None = None) -> Project:
    """The project the files hold, read by the runner's readers and merged as ``optics execute`` merges it."""
    for name in files:
        checked_name(name)
    read = {name: text for name, text in files.items() if _read_by_runner(name)}
    must_parse = required or set()
    with _on_disk(read) as paths:
        kinds = {name: _kinds(name, read[name], path, strict=name in must_parse) for name, path in paths.items()}
        listed = {kind: [paths[name] for name in sorted(paths) if kind in kinds[name]] for kind in YAML_SECTIONS}
        return Project(
            test_cases=load_test_cases(listed[TEST_CASES]),
            modules=load_modules(listed[MODULES]).modules,
            elements=load_elements(listed[ELEMENTS]).elements,
            kinds=kinds,
            defined_in=_collect_defined_in(paths, kinds),
        )


def _kinds(name: str, text: str, path: str, *, strict: bool = False) -> set[str]:
    """What a file holds, as the runner tells it; unrelated invalid YAML is skipped unless a change targets it."""
    if not name.lower().endswith(".csv"):
        try:
            parse_yaml(text, name)
        except yaml.YAMLError as e:
            if strict:
                raise refuse(f"{name} is not valid YAML, so the runner would read nothing from it", cause=e) from e
            return set()
    return identify_file_content(path) & set(YAML_SECTIONS)


def _copy_project(old: Project) -> Project:
    return Project(
        test_cases={k: list(v) for k, v in old.test_cases.items()},
        modules={k: list(v) for k, v in old.modules.items()},
        elements={k: list(v) for k, v in old.elements.items()},
        kinds={k: set(v) for k, v in old.kinds.items()},
        defined_in={k: {n: list(files_list) for n, files_list in m.items()} for k, m in old.defined_in.items()},
    )


def _record_owner(current: Project, kind: str, name: str, target: str) -> None:
    owners = current.defined_in[kind].setdefault(name, [])
    if target not in owners:
        owners.append(target)


def _apply_change(
    change: Change,
    current: Project,
    texts: dict[str, str],
    expected: "_Expected",
    newline: str,
    changes: Sequence[Change],
) -> None:
    target, created = _target(change, current, texts)
    text = texts.get(target, "")
    kind, name = _kind_of(change)
    new_kind = kind if created else None
    edit = _CsvEdit(text, newline, new_kind) if target.lower().endswith(".csv") else _YamlEdit(text, target, newline)
    if isinstance(change, AddSteps):
        steps = [written for step in change.steps for written in _written_steps(step, current)]
        tokens = [(step.keyword, _tokens_of(step, current, changes)) for step in steps]
        texts[target] = edit.add_steps(change.module, tokens, _module_names(current, changes))
        expected.add_steps(change.module, tokens, steps)
        current.modules.setdefault(change.module, []).extend(tokens)
    elif isinstance(change, AddElement):
        texts[target] = edit.add_element(change.name, list(change.locators))
        expected.elements[change.name] = list(change.locators)
        current.elements[change.name] = list(change.locators)
    else:
        texts[target] = edit.add_test_step(change.test_case, change.module, change.device)
        expected.add_test_step(change.test_case, change.module, change.device)
        current.test_cases.setdefault(change.test_case, []).append(
            DeviceStep(change.module, change.device) if change.device else change.module
        )
    current.kinds.setdefault(target, set()).add(kind)
    _record_owner(current, kind, name, target)


def edit_project(files: Mapping[str, str], changes: Sequence[Change]) -> tuple[dict[str, str], Project]:
    """The files the changes alter, with their new text, and the project they then hold."""
    targets = {change.file for change in changes if change.file}
    old = read_project(files, required=targets)
    current = _copy_project(old)
    texts = dict(files)
    expected = _Expected(old)
    newline = _project_newline(files)
    devices = config_devices(files)
    for change in changes:
        _refuse_secret_marks(change)
        _refuse_unknown_device(change, devices, current.test_cases)
        _apply_change(change, current, texts, expected, newline, changes)
    changed_names = {name for name, text in texts.items() if files.get(name) != text}
    new = read_project(texts, required=targets | changed_names)
    expected.check(new)
    return {name: texts[name] for name in changed_names}, new


def _refuse_unknown_device(change: Change, devices: list[str] | None, test_cases: Mapping[str, list]) -> None:
    """In a project with a devices block, a test case step names a device the block has when the suite's steps do,
    and none when they name none: such a suite runs with ``optics execute --on``, which refuses a step that names one."""
    if not isinstance(change, AddTestStep) or devices is None:
        return
    steps = [step for case in test_cases.values() for step in case]
    named = any(getattr(step, "device", "") for step in steps)
    if change.device and change.device not in devices:
        raise refuse(f"config.yaml's devices block has {', '.join(devices)}, and no device {change.device}",
                     hint="Choose the device the steps were recorded on.")
    if steps and bool(change.device) != named:
        raise refuse(
            "The test case steps name their devices, so this step needs one too" if named else
            "The test case steps name no device, so the suite runs with optics execute --on and this step names none",
            hint="Leave the device empty for a suite run with --on; name it when each step runs on its own device.")


def _refuse_secret_marks(change: Change) -> None:
    """A value marked ``@:`` is a secret typed while building; the file gets a step that reads it instead."""
    values: list[str] = []
    if isinstance(change, AddSteps):
        values = [value for step in change.steps for value in step.params.values()]
    elif isinstance(change, AddElement):
        values = list(change.locators)
    if any(str(value).startswith(SENSITIVE_PREFIX) for value in values):
        raise refuse(
            f"A value marked {SENSITIVE_PREFIX} is a secret and is never written to a project file",
            hint="Save a Read Data step with ${name} and ENV:NAME, and type the stored value instead.",
        )


def _written_steps(step: Step, project: Project) -> list[Step]:
    """The steps a step is saved as: each secret param read from its environment variable first, then used by name."""
    if not step.secrets:
        return [step]
    reads, params = [], dict(step.params)
    for param, variable in step.secrets.items():
        if not _ENV_NAME.fullmatch(variable):
            raise refuse(f"{variable!r} is not an environment variable name")
        stored = f"{MASKED_STORE_PREFIX}{variable.lower()}"
        if stored in project.elements:
            raise refuse(f"The project already has an element named {stored!r}, which the secret would overwrite")
        reads.append(Step(READ_DATA, {"input_element": "${" + stored + "}", "file_path": f"ENV:{variable}", "query": "raw"}))
        params[param] = "${" + stored + "}"
    return [*reads, Step(step.keyword, params)]


def _kind_of(change: Change) -> tuple[str, str]:
    if isinstance(change, AddSteps):
        return MODULES, change.module
    if isinstance(change, AddElement):
        return ELEMENTS, change.name
    return TEST_CASES, change.test_case


def _target(change: Change, project: Project, texts: Mapping[str, str]) -> tuple[str, bool]:
    """The file the change goes into, and whether that file is new."""
    kind, name = _kind_of(change)
    label = kind.rstrip("s").replace("_", " ")
    owners = project.owners(kind, name)
    if isinstance(change, AddElement) and owners:
        raise refuse(f"The element {name!r} is already defined in {', '.join(owners)}; give the new one another name")
    if len(owners) > 1:
        raise refuse(
            f"The {label} {name!r} is defined in {' and '.join(owners)}, and the runner keeps only one of them, "
            "so a step added here could be lost",
            hint=f"Keep {name!r} in one file, then add the steps.",
        )
    wanted = checked_name(change.file) if change.file else None
    if wanted and not _read_by_runner(wanted):
        raise refuse(f"optics execute does not read {wanted}: it skips hidden folders and {', '.join(sorted(SKIP_SCAN_DIRS))}",
                     hint="Save into a file outside those folders.")
    if owners:
        if wanted and wanted != owners[0]:
            raise refuse(f"The {label} {name!r} is defined in {owners[0]}, not in {wanted}")
        return owners[0], False
    return _new_target(kind, name, wanted, project, texts)


def _new_target(kind: str, name: str, wanted: str | None, project: Project, texts: Mapping[str, str]) -> tuple[str, bool]:
    """The file a name no file defines yet goes into: the one asked, else the project's only file of its kind."""
    plural = kind.replace("_", " ")
    if wanted:
        empty = not texts.get(wanted, "").strip()
        if not empty and kind not in project.kinds.get(wanted, set()) and wanted.lower().endswith(".csv"):
            raise refuse(f"{wanted} holds no {plural}; a CSV file holds one kind of row")
        return wanted, empty
    candidates = project.files_of(kind)
    if len(candidates) == 1:
        return candidates[0], False
    if not candidates:
        raise refuse(f"The project has no {plural} file; name the file to create")
    raise refuse(f"The project keeps {plural} in {', '.join(candidates)}; name the one for {name!r}")


def _module_names(project: Project, changes: Sequence[Change]) -> set[str]:
    return set(project.modules) | {change.module for change in changes if isinstance(change, AddSteps)}


def _tokens_of(step: Step, project: Project, changes: Sequence[Change]) -> list[str]:
    """A step's params as the runner's params of one step: positional while unambiguous, then by name."""
    if step.keyword in _module_names(project, changes):
        if step.params:
            raise refuse(f"The module {step.keyword!r} takes no params")
        return []
    function = keyword_function(step.keyword)
    params = keyword_params(function)
    known = {param.name for param in params}
    unknown = sorted(set(step.params) - known)
    if unknown:
        raise refuse(f"{step.keyword} has no param {', '.join(unknown)}", hint=f"Run 'optics list {step.keyword}' to see its params.")
    missing = [param.name for param in params if param.default is inspect.Parameter.empty and param.name not in step.params]
    if missing:
        raise refuse(f"{step.keyword} requires {', '.join(missing)}", hint=f"Run 'optics list {step.keyword}' to see its params.")
    return runner_params(function, dict(step.params))


def keyword_function(keyword: str) -> Callable[..., Any]:
    function = keyword_shapes().get("_".join(keyword.split()).lower())
    if function is None:
        raise refuse(f"{keyword!r} is neither a keyword nor a module of the project", hint="Run 'optics list' to see the keywords.")
    return function


def _project_newline(files: Mapping[str, str]) -> str:
    """The line ending most of the project's lines use, for a file that has none yet."""
    endings = Counter(match.group() for text in files.values() for match in _NEWLINE.finditer(text))
    return endings.most_common(1)[0][0] if endings else os.linesep


def _line_end(text: str, index: int) -> int:
    """Where the line holding ``index`` ends, after its line break."""
    match = _NEWLINE.search(text, index)
    return match.end() if match else len(text)


def _insert(text: str, at: int, lines: Sequence[str], newline: str) -> str:
    """``lines`` inserted at ``at``, a line start or the end of a last line that has no line break."""
    if at == len(text) and text and not text.endswith(("\n", "\r")):
        return text + "".join(newline + line for line in lines)
    return text[:at] + "".join(line + newline for line in lines) + text[at:]


class _CsvEdit:
    """Rows added to CSV text in its own dialect: the BOM, line endings, quoting and row width it already uses."""

    def __init__(self, text: str, newline: str, new_kind: str | None = None) -> None:
        """``new_kind`` names what a new, empty file will hold, so it starts with that kind's header row."""
        self.text = text
        self.bom = text.startswith("\ufeff")
        found = _NEWLINE.search(text)
        self.newline = found.group() if found else newline
        self.records = list(self._records())
        self.header = [cell.strip().lower() for cell in self.records[0][2]] if self.records else []
        rows = self.records[1:]
        self.quote_all = bool(rows) and all(self._raw(start, end) == self._row(cells, csv.QUOTE_ALL) for start, end, cells in rows)
        self.padded = bool(rows) and all(len(cells) == len(self.header) for _, _, cells in rows)
        self.new = bool(new_kind)
        if new_kind:
            self._start(CSV_HEADERS[new_kind])

    def _records(self) -> Iterator[tuple[int, int, list[str]]]:
        """Each non-empty record with where it starts and ends, read as ``csv.reader`` reads it."""
        offset = 1 if self.bom else 0
        ends: list[int] = []

        def lines() -> Iterator[str]:
            for match in _LINE.finditer(self.text, offset):
                if not match.group():
                    return
                ends.append(match.end())
                yield match.group()

        start = offset
        for cells in csv.reader(lines()):
            end = ends[-1]
            if cells:
                yield start, end, cells
            start = end

    def _raw(self, start: int, end: int) -> str:
        return self.text[start:end].rstrip("\r\n")

    def _row(self, cells: Sequence[str], quoting: int) -> str:
        out = io.StringIO()
        csv.writer(out, quoting=quoting, lineterminator="").writerow(cells)
        return out.getvalue()

    def _write(self, rows: Sequence[Mapping[str, str]], extra: Sequence[Sequence[str]], at: int | None) -> str:
        lines = []
        for row, more in zip(rows, extra):
            cells = [row.get(column, "") for column in self.header]
            if more:
                cells += list(more)
            elif not self.padded:
                while cells and not cells[-1]:
                    cells.pop()
            lines.append(self._row(cells, csv.QUOTE_ALL if self.quote_all else csv.QUOTE_MINIMAL))
        return _insert(self.text, len(self.text) if at is None else at, lines, self.newline)

    def _start(self, header: Sequence[str]) -> None:
        """A new file's header row."""
        self.text = self._row(header, csv.QUOTE_MINIMAL) + self.newline
        self.records = list(self._records())
        self.header = [cell.lower() for cell in header]
        self.padded, self.quote_all = False, False

    def _after(self, column: str, name: str) -> int | None:
        """The end of the last row whose ``column`` holds ``name``, else of the last row."""
        index = self.header.index(column) if column in self.header else 0
        ends = [end for _, end, cells in self.records[1:] if len(cells) > index and cells[index].strip() == name]
        if ends:
            return ends[-1]
        return self.records[-1][1] if self.records else None

    def _spread(self, values: Sequence[str], is_column: Callable[[str], bool]) -> tuple[dict[str, str], list[str]]:
        """Values in the header's columns of one family, in order; those past them as cells after the last column."""
        columns = [column for column in self.header if is_column(column)]
        return dict(zip(columns, values)), list(values[len(columns):])

    def add_steps(self, module: str, steps: Sequence[tuple[str, list[str]]], _modules: set[str]) -> str:
        rows, extra = [], []
        for keyword, tokens in steps:
            cells, more = self._spread([escape_csv_value(token) for token in tokens], lambda c: c.startswith("param_"))
            rows.append({"module_name": module, "module_step": keyword, **cells})
            extra.append(more)
        return self._write(rows, extra, self._after("module_name", module))

    def add_element(self, name: str, locators: list[str]) -> str:
        cells, more = self._spread([escape_csv_value(locator) for locator in locators], is_element_id_column)
        return self._write([{"element_name": name, **cells}], [more], None)

    def add_test_step(self, test_case: str, module: str, device: str) -> str:
        if device and "device" not in self.header:
            if not self.new:
                raise refuse("The test cases file has no device column to name the step's device in")
            self._start([*CSV_HEADERS[TEST_CASES], "device"])
        row = {"test_case": test_case, "test_step": module, **({"device": device} if device else {})}
        return self._write([row], [[]], self._after("test_case", test_case))


class _YamlEdit:
    """Lines added to YAML text beside the lines that hold the same kind, indented as they are."""

    def __init__(self, text: str, name: str, newline: str) -> None:
        self.text, self.name = text, name
        found = _NEWLINE.search(text)
        self.newline = found.group() if found else newline
        self.root = compose_yaml(text, name) if text.strip() else None
        if self.root is not None and not isinstance(self.root, yaml.MappingNode):
            raise refuse(f"{name} does not hold a mapping of sections")

    def _section(self, kind: str) -> tuple[yaml.Node | None, yaml.Node | None]:
        for key, value in self.root.value if self.root is not None else []:
            if isinstance(key, yaml.ScalarNode) and key.value == YAML_SECTIONS[kind]:
                return key, value
        return None, None

    def _entries(self, kind: str) -> tuple[yaml.Node | None, list[tuple[yaml.ScalarNode, yaml.Node]]]:
        """A section's node and its (name, value) entries, written as one mapping or a list of one-key mappings."""
        _, section = self._section(kind)
        if isinstance(section, yaml.MappingNode):
            return section, list(section.value)
        if isinstance(section, yaml.SequenceNode):
            return section, [pair for item in section.value if isinstance(item, yaml.MappingNode) for pair in item.value]
        return section, []

    def _scalar(self, value: str, as_key: bool = False) -> str:
        """``value`` as YAML text that reads back as the same string: plain if it can be, else quoted."""
        quoted = "'" + value.replace("'", "''") + "'"
        for written in (value, quoted, json.dumps(value, ensure_ascii=False)):
            if "\n" in written or "\r" in written:
                continue
            try:
                read = parse_yaml(f"{written}: x" if as_key else f"- {written}", self.name)
            except yaml.YAMLError:
                continue
            if read == ({value: "x"} if as_key else [value]):
                return written
        raise refuse(f"{value!r} cannot be written as one YAML line")

    @staticmethod
    def _last_scalar(node: yaml.Node) -> yaml.Node:
        while isinstance(node, (yaml.SequenceNode, yaml.MappingNode)) and node.value:
            last = node.value[-1]
            node = last[1] if isinstance(last, tuple) else last
        return node

    def _after(self, node: yaml.Node) -> int:
        end = self._last_scalar(node).end_mark.index
        if end > 0 and self.text[end - 1] in ("\n", "\r"):
            return end
        return _line_end(self.text, end)

    def _items(self, entry: str, value: yaml.Node, items: Sequence[str]) -> str:
        """Items appended to the block list of one entry."""
        if not isinstance(value, yaml.SequenceNode) or value.flow_style or not value.value:
            raise refuse(
                f"{self.name}: {entry!r} is not written as a block list (one '- item' per line), "
                "so an item cannot be added without rewriting it",
            )
        indent = " " * value.start_mark.column
        return _insert(self.text, self._after(value), [f"{indent}- {item}" for item in items], self.newline)

    def _new_entry(self, kind: str, name: str, lines: Sequence[str]) -> str:
        """A new ``name:`` entry at the end of its section; ``lines`` are its value's lines, indented by the caller."""
        key_node, section = self._section(kind)
        section_node, entries = self._entries(kind)
        if isinstance(section, yaml.CollectionNode) and section.flow_style:
            raise refuse(f"{self.name}: the {YAML_SECTIONS[kind]} section is written on one line")
        if section_node is None or not entries:
            return self._new_section(kind, key_node, name, lines)
        key, _ = entries[0]
        step = self._step(entries)
        head = " " * key.start_mark.column
        if isinstance(section_node, yaml.SequenceNode):
            dash = " " * section_node.start_mark.column
            block = [f"{dash}- {self._scalar(name, True)}:", *(f"{head}{' ' * step}{line}" for line in lines)]
        else:
            block = [f"{head}{self._scalar(name, True)}:", *(f"{head}{' ' * step}{line}" for line in lines)]
        return _insert(self.text, self._after(section_node), block, self.newline)

    @staticmethod
    def _step(entries: Sequence[tuple[yaml.Node, yaml.Node]]) -> int:
        """How far the file indents an entry's list past its name; 2 when no entry shows it."""
        for key, value in entries:
            if isinstance(value, yaml.SequenceNode) and not value.flow_style and value.value:
                return value.start_mark.column - key.start_mark.column
        return 2

    def _new_section(self, kind: str, key_node: yaml.Node | None, name: str, lines: Sequence[str]) -> str:
        """The first entry of a section, under its empty key or in a new section at the end of the file."""
        columns = [key.start_mark.column for key, _ in (self.root.value if self.root is not None else [])]
        base = min(columns) if columns else 0
        width = self._indent_width()
        head = " " * (base + width)
        block = [f"{head}{self._scalar(name, True)}:", *(f"{head}{' ' * width}{line}" for line in lines)]
        if key_node is not None:
            return _insert(self.text, _line_end(self.text, key_node.end_mark.index), block, self.newline)
        return _insert(self.text, len(self.text), [f"{' ' * base}{YAML_SECTIONS[kind]}:", *block], self.newline)

    def _indent_width(self) -> int:
        """The smallest indent step the file uses; 2 in a file that shows none."""
        steps = []
        for _, value in self.root.value if self.root is not None else []:
            for key, _ in value.value if isinstance(value, yaml.MappingNode) else []:
                steps.append(key.start_mark.column)
        steps = [step for step in steps if step > 0]
        return min(steps) if steps else 2

    def _entry(self, kind: str, name: str) -> yaml.Node | None:
        return next((value for key, value in self._entries(kind)[1] if isinstance(key, yaml.ScalarNode) and key.value == name), None)

    def _step_text(self, keyword: str, tokens: Sequence[str], modules: set[str]) -> str:
        """A step line the YAML reader splits back into ``keyword`` and exactly ``tokens``."""
        written: list[str] = []
        for token in tokens:
            for candidate in (token, f'"{token}"', f"'{token}'", *self._named_forms(token)):
                step = " ".join([keyword, *written, candidate])
                if parse_module_step(step, modules)[1] == [*tokens[: len(written)], token]:
                    written.append(candidate)
                    break
            else:
                raise refuse(f"{self.name}: the value {token!r} cannot be written in a YAML step so that it reads back as written")
        return " ".join([keyword, *written])

    @staticmethod
    def _named_forms(token: str) -> list[str]:
        key, sep, value = token.partition("=")
        return [f'{key}="{value}"', f"{key}='{value}'"] if sep else []

    def add_steps(self, module: str, steps: Sequence[tuple[str, list[str]]], modules: set[str]) -> str:
        items = [self._scalar(self._step_text(keyword, tokens, modules)) for keyword, tokens in steps]
        entry = self._entry(MODULES, module)
        if entry is None:
            return self._new_entry(MODULES, module, [f"- {item}" for item in items])
        return self._items(module, entry, items)

    def add_element(self, name: str, locators: list[str]) -> str:
        values = [self._scalar(locator) for locator in locators]
        section, entries = self._entries(ELEMENTS)
        if isinstance(section, yaml.CollectionNode) and section.flow_style:
            raise refuse(f"{self.name}: the {YAML_SECTIONS[ELEMENTS]} section is written on one line")
        if isinstance(section, yaml.SequenceNode):
            raise refuse(f"{self.name}: the Elements section must be a mapping, as the runner reads it")
        if len(values) == 1 and entries:
            key, _ = entries[0]
            line = f"{' ' * key.start_mark.column}{self._scalar(name, True)}: {values[0]}"
            return _insert(self.text, self._after(section), [line], self.newline)
        return self._new_entry(ELEMENTS, name, [f"- {value}" for value in values])

    def add_test_step(self, test_case: str, module: str, device: str) -> str:
        item = f"{self._scalar(module, True)}: {self._scalar(device)}" if device else self._scalar(module)
        entry = self._entry(TEST_CASES, test_case)
        if entry is None:
            return self._new_entry(TEST_CASES, test_case, [f"- {item}"])
        return self._items(test_case, entry, [item])


class _Expected:
    """The project the edits must leave: the old one with exactly the asked additions."""

    def __init__(self, old: Project) -> None:
        self.old = old
        self.test_cases = {name: list(steps) for name, steps in old.test_cases.items()}
        self.modules = {name: list(steps) for name, steps in old.modules.items()}
        self.elements = {name: list(values) for name, values in old.elements.items()}
        self.written: list[tuple[str, list[Step]]] = []

    def add_steps(self, module: str, steps: Sequence[tuple[str, list[str]]], written: Sequence[Step]) -> None:
        self.modules.setdefault(module, []).extend((keyword, list(tokens)) for keyword, tokens in steps)
        self.written.append((module, list(written)))

    def add_test_step(self, test_case: str, module: str, device: str) -> None:
        self.test_cases.setdefault(test_case, []).append(DeviceStep(module, device) if device else module)

    def check(self, new: Project) -> None:
        """Refuse new text whose project differs from the expected one, naming the first difference."""
        _same(self.elements, new.elements, "element")
        _same({name: [_step_key(step) for step in steps] for name, steps in self.test_cases.items()},
              {name: [_step_key(step) for step in steps] for name, steps in new.test_cases.items()}, "test case")
        _same({name: [_slug_step(step) for step in steps] for name, steps in self.modules.items()},
              {name: [_slug_step(step) for step in steps] for name, steps in new.modules.items()}, "module")
        added: dict[str, int] = {}
        for module, steps in reversed(self.written):
            read = new.modules.get(module, [])
            end = len(read) - added.get(module, 0)
            _same_values(module, steps, read[end - len(steps):end])
            added[module] = added.get(module, 0) + len(steps)


def _step_key(step: str) -> tuple[str, str]:
    return str(step), getattr(step, "device", "")


def _slug_step(step: tuple[str, list[str]]) -> tuple[str, list[str]]:
    keyword, params = step
    return "_".join(keyword.split()).lower(), list(params)


def _same(expected: Mapping[str, Any], read: Mapping[str, Any], label: str) -> None:
    for name in [*sorted(expected), *sorted(set(read) - set(expected))]:
        if expected.get(name) != read.get(name):
            raise refuse(
                f"The edited files would read back with the {label} {name!r} as {read.get(name)!r} "
                f"instead of {expected.get(name)!r}, so nothing was changed",
            )


def _same_values(module: str, steps: Sequence[Step], read: Sequence[tuple[str, list[str]]]) -> None:
    """Each added step must hand its keyword exactly the values asked, as the runner binds the params it reads."""
    for step, (_, params) in zip(steps, read):
        if not step.params:
            continue
        function = keyword_function(step.keyword)
        positional, named = split_params_by_signature(function, params)
        bound = {**dict(zip([param.name for param in keyword_params(function)], positional)), **named}
        if bound != dict(step.params):
            raise refuse(f"{step.keyword} in {module!r} would get {bound!r} instead of {dict(step.params)!r}, so nothing was changed")


SOURCE_KEYS = ("driver_sources", "elements_sources", "text_detection", "image_detection")


def _yaml_maps(files: Mapping[str, str]) -> Iterator[dict]:
    """Each project YAML file that parses to a map, in the caller's project-scan order."""
    for name in filter(_read_by_runner, files):
        if name.lower().endswith(PROJECT_SUFFIXES[1:]):
            try:
                data = parse_yaml(files[name], name)
            except yaml.YAMLError:
                continue
            if isinstance(data, dict):
                yield data


def _config_data(files: Mapping[str, str]) -> dict | None:
    """The last config-shaped YAML, matching the runner's last-config-wins scan."""
    configs = [data for data in _yaml_maps(files) if is_devices_block(data.get("devices")) or (
        "driver_sources" in data and ("elements_sources" in data or "element_sources" in data)
    )]
    return configs[-1] if configs else None


def _api_sources(sources: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Dump Config source models in the list shape accepted by SessionConfig."""
    return [{name: details.model_dump(mode="json", exclude_none=True) if hasattr(details, "model_dump") else details
             for name, details in source.items()} for source in sources]


def _unresolved_device_value(value: Any) -> bool:
    if isinstance(value, str):
        return value.startswith("$") and (value.startswith("${") or bool(_ENV_NAME.match(value[1:])))
    if isinstance(value, Mapping):
        return any(_unresolved_device_value(child) for child in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_unresolved_device_value(child) for child in value)
    return False


def _normalize_device_data(data: Mapping[str, Any], devices: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(data)
    if "element_source" in normalized and "elements_sources" not in normalized:
        normalized["elements_sources"] = normalized["element_source"]
    normalized.pop("element_source", None)
    normalized["devices"] = {}
    for identifier, entry in devices.items():
        normalized_entry = dict(entry)
        if "element_source" in normalized_entry and "elements_sources" not in normalized_entry:
            normalized_entry["elements_sources"] = normalized_entry["element_source"]
        normalized_entry.pop("element_source", None)
        normalized["devices"][identifier] = normalized_entry
    return normalized


def _device_sources(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    devices = data.get("devices")
    if BASE_KEY in devices:
        raise refuse("The builder cannot start a devices block that uses $from; write the device entries into config.yaml first")
    for identifier, entry in devices.items():
        if not isinstance(entry, Mapping):
            raise refuse(f"The builder cannot start device {identifier}: its entry must be a map of settings")
    if any(_unresolved_device_value(entry.get("values", {})) for entry in devices.values()):
        raise refuse("The builder cannot start a device whose values use $NAME; resolve the values before opening the builder")
    normalized = _normalize_device_data(data, devices)
    try:
        config = config_from(normalized)
    except Exception as exc:
        raise refuse("The project's devices configuration cannot be sent to the builder", cause=exc) from exc
    result = {}
    for identifier, entry in config.devices.items():
        effective = config.for_device(identifier)
        result[identifier] = {
            "driver_sources": _api_sources(effective.driver_sources),
            "elements_sources": _api_sources(effective.elements_sources),
            "text_detection": _api_sources(effective.text_detection),
            "image_detection": _api_sources(effective.image_detection),
            "permissions": dict(effective.permissions),
            "popup_rules": [rule.model_dump(mode="json", exclude_none=True) for rule in effective.popup_rules],
            "values": dict(entry.values),
        }
        if "llm_models" in data or "llm_models" in devices[identifier]:
            result[identifier]["llm_models"] = _api_sources(effective.llm_models)
    return result


def config_devices(files: Mapping[str, str]) -> list[str] | None:
    """The devices config.yaml's devices block names, or None when it has none or takes them from ``$from`` at run time."""
    data = _config_data(files)
    devices = data.get("devices") if data and is_devices_block(data.get("devices")) else None
    return None if devices is None or BASE_KEY in devices else [str(identifier) for identifier in devices]


def config_sources(files: Mapping[str, str]) -> dict[str, Any]:
    """The source lists of the project's config.yaml as written, for a session start; a ``$NAME`` in them is left as
    it is, so ``optics serve`` refuses it as it refuses any caller's."""
    data = _config_data(files)
    if data is None:
        return {}
    sources = {key: data[key] for key in SOURCE_KEYS if isinstance(data.get(key), list)}
    if "elements_sources" not in sources and isinstance(data.get("element_sources"), list):
        sources["elements_sources"] = data["element_sources"]
    if is_devices_block(data.get("devices")):
        sources["devices"] = _device_sources(data)
    return sources


def session_csv(project: Project) -> tuple[str, str]:
    """The project's modules and elements as the CSV text ``PUT /v1/sessions/{id}/modules`` takes."""
    modules = io.StringIO()
    width = max([1, *(len(params) for steps in project.modules.values() for _, params in steps)])
    writer = csv.writer(modules, lineterminator="\n")
    writer.writerow(["module_name", "module_step", *(f"param_{n}" for n in range(1, width + 1))])
    writer.writerows([name, keyword, *map(escape_csv_value, params)] for name, steps in project.modules.items() for keyword, params in steps)
    elements = io.StringIO()
    depth = max([1, *(len(values) for values in project.elements.values())])
    writer = csv.writer(elements, lineterminator="\n")
    writer.writerow(["Element_Name", "Element_ID", *(f"Element_ID_{n}" for n in range(2, depth + 1))])
    writer.writerows([name, *map(escape_csv_value, values)] for name, values in project.elements.items())
    return modules.getvalue(), elements.getvalue()
