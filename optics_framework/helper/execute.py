import csv
import inspect
import json
import multiprocessing
import os
import shutil
import signal
import tempfile
import threading
from concurrent.futures import ProcessPoolExecutor
import socket
import subprocess  # nosec B404
import sys
import asyncio
from contextlib import AbstractContextManager, contextmanager, nullcontext
from functools import partial
from typing import AsyncIterable, Collection, NamedTuple, Optional, Tuple, List, Dict, Set, Any, NoReturn
from urllib.parse import urlparse
import xml.etree.ElementTree as ET  # nosec B405 - only reports this run wrote are read
import yaml
from pydantic import BaseModel, Field, field_validator
from pathlib import Path
from optics_framework.api.keywords import device_keyword_names, keyword_shapes
from optics_framework.common import test_context
from optics_framework.common.config_handler import (
    Config, DependencyConfig, config_from, is_devices_block, load_project_yaml, resolve_config_file,
)
from optics_framework.common.logging_config import console_logs_to_stderr, internal_logger, initialize_handlers
from optics_framework.common.runner.data_reader import (
    CSVDataReader,
    YAMLDataReader,
    is_elements_header,
    merge_dicts,
    read_popup_rules,
    yaml_section_name,
)
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.Junit_eventhandler import get_junit_handler_registry, run_plan
from optics_framework.common.execution import ExecutionEngine, ExecutionParams
from optics_framework.common.runner.event_stream import OutputMode, output_mode_for, prints_lines
from optics_framework.common.runner.flaky_runs import emit_flaky_cases
from optics_framework.common.runner.repeat_trace import RepeatRecorder, RepeatTrace, TraceTarget
from optics_framework.common.runner.step_params import names_a_step_may_define
from optics_framework.common.models import (
    CaseKind,
    DeviceStep,
    TestCaseNode,
    ModuleNode,
    KeywordNode,
    ElementData,
    ApiData,
    ModuleData,
    TemplateData,
    ErrorDefinitions,
    PopupRule,
    merge_popup_rules,
)
from optics_framework.common.utils import SKIP_SCAN_DIRS as SKIP_SCAN_DIRS, skip_scan_dir, walk_project
from optics_framework.helper.abort import abort_with_panel, show_start_panel
from optics_framework.helper.case_selection import select_test_cases
from optics_framework.helper.pool_report import PoolRun, write_report


def _reader_accepts_module_names(reader) -> bool:
    try:
        parameters = inspect.signature(reader.read_modules).parameters
    except (TypeError, ValueError):
        return False
    return "module_names" in parameters


def _read_module_names(reader, file_path) -> Set[str]:
    read_names = getattr(reader, "read_module_names", None)
    if read_names is not None:
        return read_names(file_path)
    if _reader_accepts_module_names(reader):
        return set(reader.read_modules(file_path, None))
    return set(reader.read_modules(file_path))


def _reader_for(file_path: str) -> CSVDataReader | YAMLDataReader:
    return CSVDataReader() if file_path.lower().endswith(".csv") else YAMLDataReader()


def load_modules(module_files: List[str]) -> ModuleData:
    """Every module the files define; a later file's module of the same name wins."""
    modules_data = ModuleData()
    # Every module name first, across every file: a YAML step referencing a module is told
    # from a keyword call by name, and the module it names may be defined in another file.
    module_names: Set[str] = set()
    for file_path in module_files:
        module_names |= _read_module_names(_reader_for(file_path), file_path)
    for file_path in module_files:
        reader = _reader_for(file_path)
        modules = (
            reader.read_modules(file_path, module_names)
            if _reader_accepts_module_names(reader)
            else reader.read_modules(file_path)
        )
        for name, definition in modules.items():
            if modules_data.get_module_definition(name):
                internal_logger.warning(f"Duplicate modules key '{name}' found. Overwriting.")
            modules_data.add_module_definition(name, definition)
    return modules_data


def load_test_cases(test_case_files: List[str]) -> Dict[str, Any]:
    """Every test case the files define; a later file's test case of the same name wins."""
    test_cases: Dict[str, Any] = {}
    for file_path in test_case_files:
        test_cases = merge_dicts(test_cases, _reader_for(file_path).read_test_cases(file_path), "test_cases")
    return test_cases


def load_elements(element_files: List[str]) -> ElementData:
    """Every element the files define, the locators of one name in several files merged in file order without repeats."""
    elements_data = ElementData()
    for file_path in element_files:
        for name, values in _reader_for(file_path).read_elements(file_path).items():
            merged = elements_data.get_element(name)
            if merged:
                merged.extend(value for value in values if value not in merged)
            else:
                elements_data.elements[name] = list(values)
    return elements_data


def discover_templates(project_path: str) -> TemplateData:
    """
    Discover all image templates in the project directory.

    :param project_path: The path to the project directory.
    :type project_path: str

    :return: TemplateData containing image name to path mappings.
    :rtype: TemplateData
    """
    template_data = TemplateData()
    project_dir = Path(project_path)

    # Common image extensions
    image_extensions = {'.png', '.jpg', '.jpeg', '.bmp', '.tiff', '.tif'}

    for image_file in project_dir.rglob('*'):
        if image_file.is_file() and image_file.suffix.lower() in image_extensions and not any(
            skip_scan_dir(part) for part in image_file.relative_to(project_dir).parts[:-1]
        ):
            template_data.add_template(image_file.name, str(image_file))
    return template_data


def find_files(folder_path: str) -> tuple[list[Any], list[Any], list[Any], list[Any], list[Any], Config | None]:
    """
    Recursively search for CSV and YAML files under `folder_path` and categorize them by content.

    Returns lists of discovered test case, module, element, api and error_definitions files
    and an optional Config object (if a suitable YAML config is found).
    """
    *collections, config_obj, _config_path = _find_files_with_config_path(folder_path)
    return (*collections, config_obj)


def _find_files_with_config_path(
    folder_path: str,
) -> tuple[list[Any], list[Any], list[Any], list[Any], list[Any], Config | None, str | None]:
    file_collections = _initialize_file_collections()
    config_obj: Config | None = None
    config_path: str | None = None

    for root, _dirs, files in walk_project(folder_path):
        for fname in files:
            file_path = os.path.join(root, fname)
            lname = fname.lower()

            # Only consider common file extensions
            if lname.endswith((".yml", ".yaml")):
                loaded = _process_yaml_file(file_path, file_collections, config_obj, folder_path)
                if loaded is not config_obj:
                    _warn_replaced_config(file_path, config_path)
                    config_obj, config_path = loaded, file_path
            elif lname.endswith(".csv"):
                _process_csv_file(file_path, file_collections)

    return (
        file_collections["test_case"],
        file_collections["module"],
        file_collections["element"],
        file_collections["api"],
        file_collections["error_definitions"],
        config_obj,
        config_path,
    )


POPUP_RULES_FILE = "popup_rules.json"


def find_popup_rules(folder_path: str) -> list[str]:
    """Paths of the ``popup_rules.json`` files under ``folder_path`` (by name: JSON has no header to sniff), sorted."""
    return sorted(
        os.path.join(root, POPUP_RULES_FILE)
        for root, _dirs, files in walk_project(folder_path)
        if POPUP_RULES_FILE in files
    )


def merge_project_popup_rules(rules: List[PopupRule], folder_path: str) -> List[PopupRule]:
    """``rules`` with every ``popup_rules.json`` in the project merged over them by rule name, as each entry point reads them."""
    for path in find_popup_rules(folder_path):
        rules = merge_popup_rules(rules, read_popup_rules(path))
    return rules


def _initialize_file_collections():
    """Initialize collections for different file types."""
    return {
        'test_case': [],
        'module': [],
        'element': [],
        'api': [],
        'error_definitions': [],
    }


def _process_yaml_file(
    file_path: str, file_collections: dict, current_config: Config | None, folder_path: str
) -> Config | None:
    """Process a YAML file for config detection and content categorization."""
    config_obj = _try_load_config_from_yaml(file_path, current_config, folder_path)
    _categorize_file_by_content(file_path, file_collections)
    return config_obj


def _try_load_config_from_yaml(file_path: str, current_config: Config | None, folder_path: str) -> Config | None:
    """Attempt to load configuration from YAML file."""
    try:
        yaml_data = load_project_yaml(file_path) or {}

        if _is_config_file(yaml_data):
            yaml_data = resolve_config_file(yaml_data, folder_path)
            return config_from(yaml_data)

        if isinstance(yaml_data, dict) and not yaml_data.keys().isdisjoint(("driver_sources", "elements_sources", "element_sources")):
            internal_logger.warning(f"{file_path} is not read as the config: a config needs driver_sources and elements_sources (or its alias element_sources); add the one that is missing, an empty list works. "
                                    "With no config, the run uses the default settings and writes execution_output/ to the current folder.")
        return current_config
    except OpticsError as e:
        abort_with_panel([e.message, "", f"Fix it in {file_path}, then re-run."], e.code.value)
    except Exception as e:
        internal_logger.error(f"Failed to load config from {file_path}: {e}")
        return current_config


def _is_config_file(yaml_data: dict) -> bool:
    """Check if YAML data represents a configuration file."""
    if not isinstance(yaml_data, dict):
        return False
    if is_devices_block(yaml_data.get("devices")):
        return True
    return "driver_sources" in yaml_data and ("element_sources" in yaml_data or "elements_sources" in yaml_data)


def _malformed_devices_in(path: str) -> str | None:
    try:
        data = load_project_yaml(path) or {}
    except (OSError, OpticsError, yaml.YAMLError):
        return None
    devices = data.get("devices") if isinstance(data, dict) else None
    if (
        isinstance(devices, dict)
        and devices
        and not is_devices_block(devices)
        and all(isinstance(entry, dict) for entry in devices.values())
    ):
        missing = ", ".join(str(name) for name in devices)
        return f"devices in {path} ({missing}) has no driver_sources; fix the entry key, then re-run."
    return None


def _malformed_devices_block(folder_path: str, config_path: str | None = None) -> str | None:
    """When steps name devices but no devices block loaded, check only the project config for a malformed ``devices`` map."""
    if config_path:
        return _malformed_devices_in(config_path)
    candidates = [
        path for name in ("config.yaml", "config.yml")
        if os.path.isfile(path := os.path.join(folder_path, name))
    ]
    return next((problem for path in candidates if (problem := _malformed_devices_in(path))), None)


def _process_csv_file(file_path: str, file_collections: dict):
    """Process a CSV file and categorize by content."""
    try:
        _categorize_file_by_content(file_path, file_collections)
    except OpticsError as e:
        abort_with_panel([e.message, "", f"Fix it in {file_path}, then re-run."], e.code.value)


def _categorize_file_by_content(file_path: str, file_collections: dict):
    """Categorize a file based on its content type."""
    content_type = identify_file_content(file_path)

    if "test_cases" in content_type:
        file_collections['test_case'].append(file_path)
    if "modules" in content_type:
        file_collections['module'].append(file_path)
    if "elements" in content_type:
        file_collections['element'].append(file_path)
    if "api" in content_type:
        file_collections['api'].append(file_path)
    if "error_definitions" in content_type:
        file_collections['error_definitions'].append(file_path)


def _identify_csv_content(headers: Optional[Set[str]]) -> Set[str]:
    """
    Identify content types based on CSV headers.

    :param headers: Set of CSV header names.
    :return: Set of content types ('test_cases', 'modules', 'elements').
    """
    content_types = set()
    if headers:
        if {"test_case", "test_step"}.issubset(headers):
            content_types.add("test_cases")
        if {"module_name", "module_step"}.issubset(headers):
            content_types.add("modules")
        if is_elements_header(headers):
            content_types.add("elements")
        elif _misnamed_elements_header(headers):
            raise OpticsError(Code.E0503, message=(
                "The elements file has Element_Name but no Element_ID column, so no element has a locator. "
                "Use the header Element_Name,Element_ID; more locators go in Element_ID_2, Element_ID_3, ..."))
        if {"error_code", "match_string"}.issubset(headers):
            content_types.add("error_definitions")
    return content_types


def _misnamed_elements_header(headers: Set[str]) -> bool:
    """Element_Name with another element_* column, such as Element_Locator: an elements file without Element_ID."""
    return "element_name" in headers and any(h != "element_name" and h.startswith("element_") for h in headers)


def _identify_yaml_content(data: Dict) -> Set[str]:
    """
    Identify content types based on YAML keys.

    :param data: Dictionary loaded from YAML file.
    :return: Set of content types ('test_cases', 'modules', 'elements', 'api').
    """
    keys = _normalize_yaml_keys(data)
    # The reader takes a section by the same rule, so a file is read by the key it was sorted by.
    content_types = {section for key in keys if (section := yaml_section_name(key))}
    if any(k in keys for k in ("api", "apis")):
        content_types.add("api")

    return content_types


def _normalize_yaml_keys(data: Dict) -> Set[str]:
    """
    Return a set of normalized (lowercased and stripped) keys from a YAML mapping.

    This centralizes the normalization logic so other functions can reuse it and
    improves readability.
    """
    if not isinstance(data, dict):
        return set()
    return {str(k).strip().lower() for k in data.keys()}


def identify_file_content(file_path: str) -> Set[str]:
    """
    Identify the content type of a file based on its headers (CSV) or keys (YAML).

    :param file_path: Path to the file.
    :return: Set of content types ('test_cases', 'modules', 'elements').
    """
    if file_path.lower().endswith(".csv"):
        return _identify_csv_content(read_csv_headers(file_path))
    try:
        return _identify_yaml_content(load_project_yaml(file_path) or {})
    except Exception as e:
        internal_logger.exception(f"Error reading {file_path}: {e}")
        return set()


def read_csv_headers(file_path: str) -> Optional[Set[str]]:
    """
    Read and return the headers of a CSV file as a set.

    :param file_path: Path to the CSV file.
    :return: Set of header names or None if reading fails.
    """
    try:
        with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
            header = next(csv.reader(f), ())
            return {h.strip().lower() for h in header}
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        internal_logger.exception(f"Error reading {file_path}: {e}")
        return None


def validate_required_files(
    test_case_files: List[str], module_files: List[str], folder_path: str
) -> None:
    """
    Validate that required files (test cases and modules) are present; exit if missing.

    :param test_case_files: List of test case file paths.
    :param module_files: List of module file paths.
    :param folder_path: Path to the project folder.
    """
    if not test_case_files or not module_files:
        missing = [
            f
            for f, p in [("test_cases", test_case_files), ("modules", module_files)]
            if not p
        ]
        error_msg = (
            f"Missing required files in {folder_path}: {', '.join(missing)}. "
            "Run `optics init <name>` to scaffold a complete project."
        )
        internal_logger.error(error_msg)
        abort_with_panel([error_msg], Code.E0501.value)


def filter_test_cases(
    test_cases_dict: Dict[str, Any],
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> Dict[str, Any]:
    """Narrow test cases to the include/exclude selection (see ``case_selection``).

    Setup/teardown cases are the ones ``categorize_test_cases`` wires around
    every test, so they always run; a name that merely contains "setup" but
    runs as a regular test is filtered like any other.
    """
    *_, regular_test_cases = categorize_test_cases(test_cases_dict)
    return select_test_cases(
        test_cases_dict, include, exclude, selectable=regular_test_cases.keys()
    )


_WRAPPER_NAMES = (
    (CaseKind.SUITE_SETUP, ("suite", "setup"), "suite setup"),
    (CaseKind.SUITE_TEARDOWN, ("suite", "teardown"), "suite teardown"),
    (CaseKind.SETUP, ("setup",), "test setup"),
    (CaseKind.TEARDOWN, ("teardown",), "test teardown"),
)


def case_kind(name: str) -> CaseKind:
    """A test case wraps the others only when its name ends with "Suite Setup", "Setup" and so on, in any case."""
    words = tuple(name.casefold().split())
    for kind, suffix, _ in _WRAPPER_NAMES:
        if words[-len(suffix):] == suffix:
            return kind
    return CaseKind.TEST


def categorize_test_cases(
    test_cases_data: Dict[str, Any],
) -> Tuple[
    Optional[Tuple[str, Any]],
    Optional[Tuple[str, Any]],
    Optional[Tuple[str, Any]],
    Optional[Tuple[str, Any]],
    Dict[str, Any],
]:
    """Split test cases into suite setup, suite teardown, test setup, test teardown and regular test cases.

    :raises OpticsError: E0503 when two test cases are the same kind of setup or teardown.
    """
    wrappers: Dict[CaseKind, Tuple[str, Any]] = {}
    regular_test_cases = {}
    for name, steps in test_cases_data.items():
        kind = case_kind(name)
        if kind is CaseKind.TEST:
            regular_test_cases[name] = steps
        elif kind in wrappers:
            raise _second_wrapper(kind, wrappers[kind][0], name)
        else:
            wrappers[kind] = (name, steps)
    return (
        wrappers.get(CaseKind.SUITE_SETUP),
        wrappers.get(CaseKind.SUITE_TEARDOWN),
        wrappers.get(CaseKind.SETUP),
        wrappers.get(CaseKind.TEARDOWN),
        regular_test_cases,
    )


def _second_wrapper(kind: CaseKind, first: str, second: str) -> OpticsError:
    suffix, label = next((" ".join(words).title(), label) for k, words, label in _WRAPPER_NAMES if k is kind)
    return OpticsError(Code.E0503, message=(
        f"The test cases have more than one {label}: '{first}' and '{second}'.\n"
        f"A test case whose name ends with '{suffix}' is the {label}. Rename the others."
    ))


def get_execution_queue(test_cases_data: Dict) -> List[Tuple[str, Any, CaseKind]]:
    """Order the test cases to run: suite setup, each test wrapped in its setup and teardown, suite teardown.

    :return: ``(name, steps, kind)`` triples; a test setup or teardown appears once per test, named after it.
    """
    suite_setup, suite_teardown, setup, teardown, regular_test_cases = (
        categorize_test_cases(test_cases_data)
    )
    queue: List[Tuple[str, Any, CaseKind]] = []
    if suite_setup:
        queue.append((*suite_setup, CaseKind.SUITE_SETUP))
    for name, steps in regular_test_cases.items():
        if setup:
            queue.append((f"{setup[0]} ({name})", setup[1], CaseKind.SETUP))
        queue.append((name, steps, CaseKind.TEST))
        if teardown:
            queue.append((f"{teardown[0]} ({name})", teardown[1], CaseKind.TEARDOWN))
    if suite_teardown:
        queue.append((*suite_teardown, CaseKind.SUITE_TEARDOWN))
    return queue


def create_test_case_nodes(queue: List[Tuple[str, Any, CaseKind]]) -> Optional[TestCaseNode]:
    """
    Create a linked list of TestCaseNode objects from the execution queue.

    :param queue: Ordered ``(name, steps, kind)`` triples.
    :return: Head of the TestCaseNode linked list, or None if empty.
    """
    head = None
    for name, _, kind in reversed(queue):
        head = TestCaseNode(name=name, kind=kind, next=head)
    return head


_SHOWN_PROBLEMS = 10


def device_problems(test_cases: Dict[str, List[str]], devices: Collection[str]) -> List[str]:
    """One line for each step that names no device of the ``devices`` block of config.yaml, and one for those past the first few; none without a block."""
    if not devices:
        return []
    named = [getattr(step, "device", None) for steps in test_cases.values() for step in steps]
    if named and not any(named):
        return [f"No step names a device, and config.yaml has {', '.join(devices)}.",
                "Name the devices to run the suite on with --on, or give each step its device in the device column."]
    problems = []
    for case, steps in test_cases.items():
        for step in steps:
            device = getattr(step, "device", None)
            if device not in devices:
                names = f"names device {device}" if device else "names no device"
                problems.append(f"{case}: step '{step}' {names}, and config.yaml has {', '.join(devices)}.")
    if len(problems) > _SHOWN_PROBLEMS:
        problems[_SHOWN_PROBLEMS:] = [f"and {len(problems) - _SHOWN_PROBLEMS} more steps."]
    return problems


def populate_module_nodes(
    tc_node: TestCaseNode, modules: List[Any], modules_data: ModuleData
) -> None:
    """
    Populate a TestCaseNode with its ModuleNodes and their KeywordNodes.

    :param tc_node: TestCaseNode to populate.
    :param modules: List of module names for the test case.
    :param modules_data: ModuleData object containing module definitions.
    """
    for module_name in modules:
        module_node = ModuleNode(name=module_name, device=getattr(module_name, "device", None))
        tc_node.add_module(module_node)

        # Get the module definition (list of keywords) from ModuleData
        module_definition = modules_data.get_module_definition(module_name)

        if module_definition:  # Check if the module definition exists
            # Iterate through the keyword definitions in the list
            for keyword_name, keyword_params in module_definition:
                # Create a new KeywordNode for the current test case's module
                keyword_node = KeywordNode(name=keyword_name, params=keyword_params)
                module_node.add_keyword(keyword_node)


def load_api_data(file_path: str) -> ApiData:
    """Loads API data from a YAML file and validates it."""
    if not os.path.exists(file_path):
        raise OpticsError(Code.E0501, message=f"API specification file not found: {file_path}")
    try:
        return ApiData(**load_project_yaml(file_path))
    except yaml.YAMLError as e:
        raise OpticsError(Code.E0503, message=f"Error parsing YAML file: {e}", details={"exception": str(e)})
    except Exception as e:
        raise OpticsError(Code.E0503, message=f"Invalid API data structure: {e}", details={"exception": str(e)})


def _tag_case_owners(cases: list[tuple[str, Any, CaseKind]]) -> list[tuple[tuple[str, Any, CaseKind], str]]:
    owners = iter(name for name, _, kind in cases if kind is CaseKind.TEST)
    owner = ""
    named_cases = []
    for row in cases:
        name, _, kind = row
        if kind is CaseKind.SETUP:
            owner = next(owners)
        elif kind is CaseKind.TEST:
            owner = name
        named_cases.append((row, owner))
    return named_cases


def _repeat_queue(
    queue: list[tuple[str, Any, CaseKind]], repeat: int,
) -> tuple[list[tuple[str, Any, CaseKind]], dict[str, tuple[int, str]]]:
    scheduled = [row for row in queue if row[2] is CaseKind.SUITE_SETUP]
    named_cases = _tag_case_owners(
        [row for row in queue if row[2] not in (CaseKind.SUITE_SETUP, CaseKind.SUITE_TEARDOWN)]
    )
    aliases: dict[str, tuple[int, str]] = {}
    used = {name for name, _, _ in queue}
    for index in range(1, repeat + 1):
        for (name, steps, kind), logical in named_cases:
            alias = f"{name} [run {index}]"
            while alias in used:
                alias += "#"
            used.add(alias)
            aliases[alias] = index, logical
            scheduled.append((alias, steps, kind))
    scheduled.extend(row for row in queue if row[2] is CaseKind.SUITE_TEARDOWN)
    return scheduled, aliases


def build_linked_list(
    test_cases_data: Dict[str, Any], modules_data: ModuleData, *, repeat: int = 1,
) -> TestCaseNode:
    """
    Build a nested linked list structure representing the test execution flow.

    :param test_cases_data: Dictionary mapping test case names to a list of module names.
    :param modules_data: Dictionary mapping module names to a list of (keyword, params) tuples.
    :return: Head of the linked list of TestCaseNode objects representing the full execution flow.
    """
    try:
        queue = get_execution_queue(test_cases_data)
        aliases = {}
        if repeat > 1:
            queue, aliases = _repeat_queue(queue, repeat)

        # Create TestCaseNode linked list
        head = create_test_case_nodes(queue)
        if head is None:
            raise OpticsError(Code.E0702, message="No test cases found to build execution linked list.")

        current = head
        for name, modules, _ in queue:
            populate_module_nodes(current, modules, modules_data)
            if name in aliases:
                current.repeat_index, current.logical_case = aliases[name]
            current = current.next
        return head
    except Exception as e:
        internal_logger.error(f"Error building linked list: {e}")
        raise OpticsError(Code.E0701, message=f"Failed to build linked list: {e}", details={"exception": str(e)})

_PREFLIGHT_SKIP_ENV = "OPTICS_SKIP_PREFLIGHT"
_PREFLIGHT_SOCKET_TIMEOUT_S = 2.0
_PREFLIGHT_ADB_TIMEOUT_S = 5.0
_APPIUM_DEFAULT_URL = "http://127.0.0.1:4723"
_SELENIUM_DEFAULT_URL = "http://127.0.0.1:4444/wd/hub"


def _probe_tcp(url: str | None, default_port: int,
               timeout: float = _PREFLIGHT_SOCKET_TIMEOUT_S) -> bool:
    """
    Check whether something is listening at ``url`` with a short TCP probe.

    Deliberately a plain socket attempt (no HTTP round-trip, no retries): it
    only answers "is a server reachable there?" within ``timeout`` seconds.
    Missing or unparseable URLs count as unreachable so callers can report the
    real fix instead of an opaque driver error minutes into the run.

    :param url: Server URL from config.yaml (e.g. ``http://127.0.0.1:4723``).
    :param default_port: Port used when an ``http`` URL carries none; an ``https``
        URL without a port means 443.
    :param timeout: Seconds to wait for the connection.
    :return: True when the TCP connection succeeds.
    """
    if not url or not url.strip():
        return False
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else default_port)
    except ValueError:
        return False
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _adb_device_count() -> int | None:
    """
    Count attached Android devices/emulators via ``adb devices``.

    Counts only entries in the ``device`` state (offline/unauthorized entries
    cannot be driven) and only after the "List of devices attached" header, so
    daemon banners or error text are never mistaken for devices.

    :return: Device count, or None when adb is missing or cannot be executed —
             letting callers tell "no tooling installed" apart from "no device".
    """
    adb = shutil.which("adb")
    if adb is None:
        return None
    try:
        result = subprocess.run(  # nosec B603
            [adb, "devices"], capture_output=True, text=True,
            timeout=_PREFLIGHT_ADB_TIMEOUT_S, check=False, shell=False)
    except (OSError, subprocess.SubprocessError):
        return None
    in_list = False
    count = 0
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("List of devices attached"):
            in_list = True
            continue
        parts = stripped.split() if in_list and stripped else []
        if len(parts) >= 2 and parts[1] == "device":
            count += 1
    return count if in_list else 0


class StartProblem(BaseModel):
    """Why a run cannot start: the panel lines, the first of which names the problem, and the error code."""

    lines: list[str]
    code: str

    @property
    def reason(self) -> str:
        return f"{self.code}: {self.lines[0]}"


def _preflight(config: Config | None, folder_path: str = "<folder>", leased: bool = False) -> StartProblem | None:
    """
    Beginner-facing environment gate for ``optics execute``, run before any
    test executes so failures surface as guidance instead of a fake
    "Launch App | PASS".

    Checks enabled drivers in order until one can proceed:

    - playwright: self-contained, skipped silently.
    - selenium: probes the configured WebDriver URL (~2s).
    - appium: probes the configured Appium server URL (~2s); when capabilities
      say Android, additionally requires adb on PATH and one attached device.
      iOS projects get the server probe only.

    When every enabled driver is blocked, return the first startup problem so
    the caller can explain why the run stopped. Dry runs never invoke this gate.
    With no Config, there is nothing to check. ``BaseRunner._setup_session``
    handles projects without an enabled driver.

    Set the environment variable ``OPTICS_SKIP_PREFLIGHT`` to ``1`` or
    ``true`` to skip the entire preflight (e.g. for CI images where servers
    are known-good or intentionally absent).

    :param config: The project's resolved configuration.
    :param folder_path: Project folder, used in the re-run hint.
    """
    if os.environ.get(_PREFLIGHT_SKIP_ENV, "").strip().lower() in {"1", "true"}:
        return None
    enabled = (
        (name, details)
        for source in (config.driver_sources if config else [])
        for name, details in source.items()
        if details.enabled
    )
    checks = {"appium": partial(_preflight_appium, leased=leased), "selenium": _preflight_selenium}
    first_problem = None
    for name, details in enabled:
        check = checks.get(name)
        if check is None or (problem := check(details, folder_path)) is None:
            return None
        first_problem = first_problem or problem
    return first_problem


def _is_local_server(url: str) -> bool:
    """Whether the server runs on this machine, so its devices are the ones adb sees here."""
    return urlparse(url).hostname in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}  # nosec B104 - a host name compared, not bound


def _first_start_problem(runner: "BaseRunner", folder_path: str) -> StartProblem | None:
    """What ``_preflight`` finds for the project, or for the first device of the run that cannot start, named."""
    config = getattr(runner, "config", None)
    if not (config and config.devices):
        return _preflight(config, folder_path)
    for identifier in runner.named_devices():
        problem = _preflight(config.for_device(identifier), folder_path, leased=identifier == runner.leased_device)
        if problem is not None:
            return StartProblem(lines=[f"Device {identifier}: {problem.lines[0]}", *problem.lines[1:]], code=problem.code)
    return None


def start_problem(runner: "BaseRunner", folder_path: str) -> StartProblem | None:
    """Why ``runner`` cannot start: what the preflight finds, else a device of the run that does not connect."""
    return _first_start_problem(runner, folder_path) or _connect_problem(runner)


def _connect_problem(runner: "BaseRunner") -> StartProblem | None:
    """Connect each device of the run before its first step; the first that cannot connect is the problem."""
    asked: list[int] = []

    def hold(signum: int, frame) -> None:
        # The server finishes a session that is starting, and only a session that Optics knows can be ended.
        if asked:
            _stop_run(signum, frame)
        asked.append(signum)
        internal_logger.warning("The run stops when the session that is starting is ready. Stop again to not wait for it.")

    def stop_if_asked() -> None:
        if asked:
            _stop_run(asked[0], None)

    with stops(hold), runner.connecting(asked):
        try:
            runner.manager.sessions[runner.session_id].connect(stop_if_asked)
        except BaseException as error:
            if isinstance(error, OpticsError) and not asked:
                return StartProblem(lines=[error.summary, "", f"Check the setup with:  optics doctor {runner.folder_path}"],
                                    code=error.code.value)
            # A stop here would cut short the cleanup that ends the sessions that did start.
            with stops(signal.SIG_IGN):
                runner.report_no_start()
                runner.cleanup()
            stop_if_asked()
            raise
    return None


def _preflight_appium(details: DependencyConfig, folder_path: str, leased: bool = False) -> StartProblem | None:
    """Probe the Appium server and, for an Android device of this machine, adb + an attached device. A leased device is its provider's."""
    url = details.url or _APPIUM_DEFAULT_URL
    if not _probe_tcp(url, default_port=4723):
        return StartProblem(lines=[
            f"No Appium server reachable at {url}.",
            "",
            "Start one in another terminal:  appium",
            f"Then re-run:  optics execute {folder_path}",
        ], code=Code.E0102.value)
    platform = str(details.capabilities.get("platformName", "")).lower()
    if platform != "android" or leased or not _is_local_server(url):
        return None
    tunnel = f"If {url} is a tunnel to a server on another machine, skip this check:  {_PREFLIGHT_SKIP_ENV}=1"
    device_count = _adb_device_count()
    if device_count is None:
        return StartProblem(lines=[
            "Android run requested, but the adb tool was not found.",
            "",
            "Install Android platform-tools (any option that puts adb on PATH),",
            "then check:  adb devices",
            f"Then re-run:  optics execute {folder_path}",
            tunnel,
        ], code=Code.E0102.value)
    if device_count == 0:
        return StartProblem(lines=[
            "No Android device/emulator attached (adb reports none).",
            "",
            "Connect a device (USB debugging on) or start an emulator,",
            "then check:  adb devices",
            f"Then re-run:  optics execute {folder_path}",
            tunnel,
        ], code=Code.E0102.value)
    return None


def _preflight_selenium(details: DependencyConfig, folder_path: str) -> StartProblem | None:
    """Probe the configured Selenium/WebDriver URL."""
    url = details.url or _SELENIUM_DEFAULT_URL
    if not _probe_tcp(url, default_port=4444):
        return StartProblem(lines=[
            f"No Selenium/WebDriver server reachable at {url}.",
            "",
            "Start one, e.g.:  docker run -d -p 4444:4444 selenium/standalone",
            f"Then re-run:  optics execute {folder_path}",
        ], code=Code.E0102.value)
    return None


class RunnerArgs(BaseModel):
    """Arguments for BaseRunner initialization."""

    folder_path: str
    runner: str = "test_runner"
    use_printer: bool = True
    output: OutputMode | None = None
    include: list[str] | None = None
    exclude: list[str] | None = None
    device: str | None = None
    # A pool device leased from this entry of the devices block, with the capabilities its provider granted.
    leased_from: str | None = None
    leased_capabilities: dict[str, Any] | None = None
    repeat: int = Field(default=1, ge=1, strict=True)
    # How many test cases a dry run checks at once; only when no step can define a ${name}.
    jobs: int = Field(default=1, ge=1, strict=True)
    # Where this run writes its reports, instead of the project's execution_output.
    output_dir: str | None = None

    @field_validator("folder_path")
    @classmethod
    def folder_path_must_exist(cls, v: str) -> str:
        """Ensure folder_path is an existing directory."""
        abs_path = os.path.abspath(v)
        if not os.path.isdir(abs_path):
            raise OpticsError(Code.E0501, message=f"Invalid project folder: {abs_path}")
        return abs_path

    @field_validator("runner")
    @classmethod
    def strip_runner(cls, v: str) -> str:
        """Strip whitespace from runner."""
        return v.strip()


class BaseRunner:
    """Base class for running test cases from CSV and YAML files using ExecutionEngine."""

    opens_devices = True
    cases: AsyncIterable[TestCaseNode] | None = None
    repeat_recorder: RepeatRecorder | None = None

    def __init__(self, args: RunnerArgs):
        self.folder_path = args.folder_path
        self.runner = args.runner
        self.repeat = args.repeat
        self.output = output_mode_for(args.output, args.use_printer)
        self.selection_override = args.include is not None or args.exclude is not None
        internal_logger.debug(f"Using runner: {self.runner}")

        (
            test_case_files,
            module_files,
            element_files,
            api_files,
            error_definition_files,
            config_obj,
            self._config_path,
        ) = _find_files_with_config_path(self.folder_path)
        validate_required_files(test_case_files, module_files, self.folder_path)

        self._init_data_readers()
        self._load_test_cases(test_case_files)
        self._load_modules(module_files)
        self._load_elements(element_files)
        self._load_api_data(api_files)
        self._load_error_definitions(error_definition_files)

        if not self.test_cases_data:
            internal_logger.debug(f"No test cases found in {test_case_files}")

        # Set self.config from config.yaml (or default if missing)
        if config_obj is not None:
            self.config = config_obj
            self.config.project_path = self.folder_path
        else:
            self.config = Config()
        if self.selection_override:
            self.config.include = args.include
            self.config.exclude = args.exclude
        if args.output_dir is not None:
            self.config.execution_output_path = args.output_dir
            if self.config.file_log:
                # A worker's own logs, which the parent merges, so parallel workers never share one file.
                self.config.log_path = None
            if self.config.json_log and self.config.json_path:
                # A worker's own log, which the parent merges, so parallel workers never share one file.
                self.config.json_path = os.path.join(args.output_dir, "logs.json")
        self.leased_device = args.device if args.leased_from is not None else None
        if self.leased_device is not None:
            self.config.lease_device(self.leased_device, args.leased_from, args.leased_capabilities)
        self.on_device = args.device
        if args.device is not None:
            self._run_on(args.device)
        self._load_popup_rules()

        # Load templates after config is set
        self._load_templates()

        # Ensure logging is configured before any test execution
        initialize_handlers(self.config)

        self._ignore_devices_without_a_block()
        self._filter_and_build_execution_queue()
        self._exit_wrong_devices()
        self._setup_session()

    def _init_data_readers(self):
        self.csv_reader = CSVDataReader()
        self.yaml_reader = YAMLDataReader()

    def _load_test_cases(self, test_case_files):
        try:
            self.test_cases_data: Dict[str, Any] = load_test_cases(test_case_files)
        except OpticsError as e:
            abort_with_panel([e.message], e.code.value)

    def _load_modules(self, module_files):
        self.modules_data: ModuleData = load_modules(module_files)

    def _load_elements(self, element_files):
        self.elements_data: ElementData = load_elements(element_files)

    def _load_api_data(self, api_files):
        self.api_data: ApiData = ApiData()
        for file_path in api_files:
            reader = self.yaml_reader  # API files are expected to be YAML
            self.api_data = reader.read_api_data(file_path, existing_api_data=self.api_data)

    def _load_error_definitions(self, error_definition_files):
        self.error_definitions_data: ErrorDefinitions = ErrorDefinitions()
        for file_path in error_definition_files:
            raw = self.csv_reader.read_error_definitions(file_path)
            for code, meta in raw.items():
                self.error_definitions_data.add_error(code, **meta)

    def _load_popup_rules(self):
        """Merge each ``popup_rules.json`` in the project into the session config, over any rule of the same name there."""
        try:
            self.config.popup_rules = merge_project_popup_rules(self.config.popup_rules, self.folder_path)
        except OpticsError as e:
            abort_with_panel([e.message, "", "Fix that popup_rules.json, then re-run."], e.code.value)

    def _load_templates(self):
        """Load template data by discovering image files in the project directory."""
        self.templates_data: TemplateData = TemplateData()
        if hasattr(self.config, 'project_path') and self.config.project_path:
            self.templates_data = discover_templates(self.config.project_path)



    def _filter_and_build_execution_queue(self):
        if not self.test_cases_data:
            self._exit_no_test_cases()
        try:
            categorize_test_cases(self.test_cases_data)
        except OpticsError as e:
            internal_logger.error(e.message)
            abort_with_panel(e.message.splitlines(), e.code.value)
        try:
            self.filtered_test_cases: Dict[str, Any] = filter_test_cases(
                self.test_cases_data, self.config.include, self.config.exclude
            )
        except OpticsError as e:
            self._exit_invalid_selection(e)
        self.execution_queue: TestCaseNode = build_linked_list(
            self.filtered_test_cases, self.modules_data, repeat=self.repeat,
        )

    def _ignore_devices_without_a_block(self) -> None:
        """A project with no devices block runs on its one device, as before: there a device column means nothing."""
        named = {step.device for steps in self.test_cases_data.values() for step in steps if isinstance(step, DeviceStep)}
        if self.config.devices or not named:
            return
        if problem := _malformed_devices_block(self.folder_path, self._config_path):
            abort_with_panel([problem], Code.E0501.value)
        internal_logger.warning(
            "config.yaml has no devices block, so the device of a step (%s) is ignored and every step runs on the one device.",
            ", ".join(sorted(named)))
        self.test_cases_data = {case: [str(step) for step in steps] for case, steps in self.test_cases_data.items()}

    def _run_on(self, device: str) -> None:
        """Run as a devices run of ``device`` alone: every step on it, and its outputs in a folder of its own.

        The block keeps its other devices: only a named device gets a session, and a device's shared element sources
        leave out those of a driver that only another device enables."""
        output = self.config.execution_output_path or os.path.join(self.folder_path, "execution_output")
        self.config.execution_output_path = os.path.join(output, device)
        # A failure's screenshot is saved into it before any report creates it.
        os.makedirs(self.config.execution_output_path, exist_ok=True)
        for field in ("json_path", "log_path"):
            # Each device's process writes this file whole: a path that config.yaml sets would keep only the last device's.
            if path := getattr(self.config, field):
                own = Path(path).parent / device / Path(path).name
                own.parent.mkdir(parents=True, exist_ok=True)
                setattr(self.config, field, str(own))
        self.test_cases_data = {case: [DeviceStep(step, device) for step in steps] for case, steps in self.test_cases_data.items()}

    def _exit_wrong_devices(self) -> None:
        problems = device_problems(self.filtered_test_cases, self.config.devices)
        # The entry that --on put this run on is the pool's to lease; a step cannot name a leased entry itself.
        leases = [name for name in self.named_devices() if name != self.on_device and self.config.devices[name].lease]
        if leases:
            problems.append(f"Leased entries ({', '.join(leases)}) must be selected with optics execute --on.")
        if problems:
            abort_with_panel(problems, Code.E0503.value)

    def _exit_no_test_cases(self) -> None:
        """Exit with actionable guidance when the project has no test cases."""
        message = (
            f"No test cases to run in {self.folder_path}.\n"
            "Your test_cases file has no rows yet — a freshly created project "
            "starts empty.\n"
            "Add a test case (a row in test_cases/test_cases.csv naming a module) "
            "and define that module in modules/modules.csv, or start from a "
            "ready-made example:\n"
            "    optics init <name> --template <sample>   (see `optics init --help`)\n"
            f"Then re-run:  optics dry_run {self.folder_path}"
        )
        internal_logger.error("No test cases found in %s", self.folder_path)
        abort_with_panel(message.splitlines(), Code.E0702.value)

    def _exit_invalid_selection(self, error: OpticsError) -> NoReturn:
        source = (
            "--include/--exclude"
            if self.selection_override
            else "include/exclude in the project's config.yaml"
        )
        internal_logger.debug("Invalid test case selection: %s", error.message)
        abort_with_panel([
            *error.message.splitlines(),
            "",
            f"Fix the names given via {source}; matching ignores case and accepts * and ? wildcards.",
        ], error.code.value, status=3)

    def _setup_session(self):
        config_path = os.path.join(self.folder_path, "config.yaml")
        if not (self.config.devices or self._has_enabled_driver()) and self._needs_driver():
            abort_with_panel([
                f"No driver enabled in {config_path}.",
                f"Run `optics configure {self.folder_path}`, then re-run.",
            ], Code.E0104.value)
        try:
            self._open_session()
        except OpticsError as error:
            abort_with_panel([
                error.summary,
                "",
                f"Check the setup with:  optics doctor {self.folder_path}",
            ], error.code.value)

    def _open_session(self) -> None:
        self.manager: SessionManager = SessionManager()
        self.session_id: str = self.manager.create_session(
            self.config,
            self.execution_queue,
            self.modules_data,
            self.elements_data,
            self.api_data,
            self.templates_data,
            self.error_definitions_data,
            open_devices=self.opens_devices,
            devices=self.named_devices(),
        )
        self.engine: ExecutionEngine = ExecutionEngine(self.manager)

    def named_devices(self) -> List[str]:
        """The devices that the selected test cases name, in the order of config.yaml."""
        named = {getattr(step, "device", None) for steps in self.filtered_test_cases.values() for step in steps}
        return [identifier for identifier in self.config.devices if identifier in named]

    def _has_enabled_driver(self) -> bool:
        return any(
            details.enabled
            for source in self.config.driver_sources
            for details in source.values()
        )

    def _needs_driver(self) -> bool:
        device_keywords = device_keyword_names()
        modules = self.modules_data.modules
        pending = [name for steps in self.filtered_test_cases.values() for name in steps]
        seen: set[str] = set()
        while pending:
            name = pending.pop().removeprefix("!").strip()
            if name in seen or name not in modules:
                continue
            seen.add(name)
            for keyword, params in modules[name]:
                if "_".join(keyword.split()).lower() in device_keywords:
                    return True
                pending.extend([keyword, *params])
        return False

    async def run(self, mode: str):
        """Run the specified mode using ExecutionEngine."""
        token = test_context.repeat_recorder.set(self.repeat_recorder)
        try:
            params = ExecutionParams(
                session_id=self.session_id,
                mode=mode,
                runner_type=self.runner,
                output=self.output,
                cases=self.cases,
            )
            internal_logger.debug(
                f"Executing with runner_type: {self.runner}, output: {self.output.value}"
            )
            return await self.engine.execute(params)
        except Exception as e:
            internal_logger.error(f"{mode.capitalize()} failed: {e}")
            raise
        finally:
            test_context.repeat_recorder.reset(token)
            try:
                if self.repeat_recorder is not None:
                    self.repeat_recorder.finish_interrupted()
            finally:
                self.cleanup()

    def observe_repeats(self, target: TraceTarget) -> None:
        self.repeat_recorder = RepeatRecorder(target, self.manager.get_session(self.session_id))

    def connecting(self, asked: list[int]) -> AbstractContextManager[None]:  # NOSONAR - a pool's device reads it
        """The block in which the run's devices connect; ``asked`` holds the stops the connect has held."""
        return nullcontext()

    def report_no_start(self, problem: StartProblem | None = None) -> None:
        """Report every queued test case of a run that ends before its first step: as an error when the run could not
        start, and as not run when a stop ended it."""
        handler = get_junit_handler_registry().get_handler(self.session_id)
        if handler is not None:
            handler.plan_run(
                self.session_id, run_plan(self.execution_queue),
                start_error=problem and problem.reason, start_code=problem.code if problem else "",
            )

    def cleanup(self):
        """Clean up session resources."""
        try:
            self.manager.terminate_session(self.session_id)
        except Exception as e:
            internal_logger.error(f"Failed to terminate session {self.session_id}: {e}")


class ExecuteRunner(BaseRunner):
    async def execute(self):
        """Execute test cases."""
        return await self.run("batch")


class DryRunRunner(BaseRunner):
    opens_devices = False

    async def execute(self):
        """Perform dry run of test cases."""
        return await self.run("dry_run")


def _has_failed_results(results: Any) -> bool:
    return isinstance(results, dict) and any(
        getattr(tc, "status", None) != "PASS" for tc in results.values()
    )


def _shares_a_selection(cases: list[str]) -> bool:
    """True when an include of one case could select another: a wildcard, or two names that read the same."""
    if any("*" in name or "?" in name for name in cases):
        return True
    normalized = [" ".join(name.split()).casefold() for name in cases]
    return len(set(normalized)) != len(normalized)


def _store_may_change(runner: BaseRunner) -> bool:
    """True when any step of any module may define a ``${name}``, so one test case could read another's value."""
    shapes = keyword_shapes()
    for steps in runner.modules_data.modules.values():
        for keyword, params in steps:
            method = shapes.get("_".join(keyword.split()).lower())
            try:
                may_define = names_a_step_may_define(method, params)
            except AttributeError:
                # The callback wants a live keyword (Invoke API reads its session for extracts):
                # without one it cannot answer, so assume the step may store.
                return True
            if may_define:
                return True
    return False


class _Share(NamedTuple):
    """One worker's share of a dry run."""

    folder_path: str
    cases: list[str]
    output_dir: str
    output: OutputMode
    runner: str


def _dry_run_group(share: _Share) -> tuple[bool, dict]:
    """A worker: dry-run its share of the cases in a runner of its own, writing its report to its output dir."""
    if prints_lines(share.output):
        console_logs_to_stderr()
    args = RunnerArgs(
        folder_path=share.folder_path, runner=share.runner, use_printer=False,
        output=share.output, include=share.cases, output_dir=share.output_dir,
    )
    runner = DryRunRunner(args)
    # asyncio.run, not run_until_stopped: the pool owns the process's signals. The run cleans itself up.
    passed = not _has_failed_results(asyncio.run(runner.execute()))
    return passed, dict(runner.elements_data.elements)


_WRAPPER_KINDS = frozenset({"setup", "teardown"})


def _outcome_rank(case: ET.Element) -> int:
    """How bad a test case's outcome is: error over failure over skipped over a pass."""
    return (
        3 * (case.find("error") is not None)
        + 2 * (case.find("failure") is not None)
        + 1 * (case.find("skipped") is not None)
    )


def _worse(a: ET.Element, b: ET.Element) -> ET.Element:
    """The test case with the worse outcome."""
    return a if _outcome_rank(a) >= _outcome_rank(b) else b


def _add_wrapper(cases: list[ET.Element], wrappers: dict[tuple[str, str], int], case: ET.Element) -> None:
    """Add a per-test wrapper at its first place, or keep the worse outcome of the one already there."""
    key = (case.get("name") or "", case.get("kind") or "")
    kept = wrappers.get(key)
    if kept is None:
        wrappers[key] = len(cases)
        cases.append(case)
    else:
        cases[kept] = _worse(cases[kept], case)


def _one_of(cases: list[ET.Element], kind: str) -> ET.Element | None:
    """The worst test case of ``kind``, or None when there is none."""
    kept = None
    for case in cases:
        if case.get("kind") == kind:
            kept = case if kept is None else _worse(kept, case)
    return kept


def _dedupe_wrappers(cases: list[ET.Element]) -> list[ET.Element]:
    """The cases in order, each per-test wrapper once at its first place, with the worst outcome."""
    kept: list[ET.Element] = []
    wrappers: dict[tuple[str, str], int] = {}
    for case in cases:
        if (case.get("kind") or "") in _WRAPPER_KINDS:
            _add_wrapper(kept, wrappers, case)
        else:
            kept.append(case)
    return kept


def _merged_cases(suites: list[ET.Element]) -> list[ET.Element]:
    """Every worker's test cases in order, each wrapper once, with the suite setup first and its teardown last.

    Every worker runs the suite setup and teardown around its share, and a per-test wrapper is named after
    its case: the merged report lists them as the sequential run does, keeping the worst outcome of each.
    """
    cases = [case for one in suites for case in one.iter("testcase")]
    suite_setup = _one_of(cases, "suite_setup")
    suite_teardown = _one_of(cases, "suite_teardown")
    body = _dedupe_wrappers([case for case in cases if (case.get("kind") or "") not in ("suite_setup", "suite_teardown")])
    return [
        *([suite_setup] if suite_setup is not None else []),
        *body,
        *([suite_teardown] if suite_teardown is not None else []),
    ]


def _merge_junit_reports(runner: DryRunRunner, output_dirs: list[str]) -> None:
    """Write one report from the workers' own, in the order of their shares, as the sequential run lists them."""
    suites = []
    for output_dir in output_dirs:
        path = Path(output_dir) / "junit_output.xml"
        if path.is_file():
            suites.extend(ET.parse(path).getroot().iter("testsuite"))  # nosec B314
    if not suites:
        return
    merged = ET.Element("testsuites")
    suite = ET.SubElement(merged, "testsuite", dict(suites[0].attrib))
    suite.set("id", runner.session_id)
    suite[:] = _merged_cases(suites)
    entries = list(suite)
    suite.set("tests", str(len(entries)))
    suite.set("failures", str(sum(1 for case in entries if case.find("failure") is not None)))
    suite.set("errors", str(sum(1 for case in entries if case.find("error") is not None)))
    suite.set("skipped", str(sum(1 for case in entries if case.find("skipped") is not None)))
    suite.set("time", f"{sum(float(one.get('time') or 0) for one in suites):.2f}")
    path = Path(runner.config.execution_output_path) / "junit_output.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(merged).write(path, encoding="utf-8", xml_declaration=True)


def _merged_json_entries(groups: list[list[dict]]) -> list[dict]:
    """The workers' events in case order, with one suite setup block and one teardown block, at the two ends.

    Every worker runs the suite setup and teardown around its share and logs their whole blocks; the
    sequential log has one of each. The first worker's setup block and the last one's teardown block
    are kept, and a block that failed still ends the skipping.
    """
    merged: list[dict] = []
    execution: list[dict] = []
    for index, entries in enumerate(groups):
        skip_setup = index > 0 and any((e.get("extra") or {}).get("kind") == "suite_setup" for e in entries)
        for entry in entries:
            kind = (entry.get("extra") or {}).get("kind")
            if entry.get("entity_type") == "execution":
                execution.append(entry)
            elif skip_setup:
                skip_setup = not (kind == "suite_setup" and entry.get("status") in ("PASS", "FAIL", "ERROR"))
            elif index != len(groups) - 1 and kind == "suite_teardown":
                break
            else:
                merged.append(entry)
    before, after = _merged_execution(execution)
    return [*before, *merged, *after]


def _merged_execution(execution: list[dict]) -> tuple[list[dict], list[dict]]:
    """The one start and the worst end, as the sequential log has: each worker opens and ends its own run."""
    start = next((entry for entry in execution if entry.get("status") == "RUNNING"), None)
    rank = {"PASS": 0, "NOT_RUN": 1, "FAIL": 2, "ERROR": 3}
    end = max((entry for entry in execution if entry.get("status") != "RUNNING"),
              key=lambda entry: rank.get(entry.get("status"), 0), default=None)
    return ([start] if start else []), ([end] if end else [])


def _merge_worker_logs(runner: DryRunRunner, output_dirs: list[str]) -> None:
    """Append the workers' file logs, in share order, to this run's own, so none is lost with its folder."""
    if not runner.config.file_log:
        return
    own = Path(runner.config.log_path).expanduser() if runner.config.log_path else Path(runner.config.execution_output_path)
    for name in ("internal_logs.log", "execution_logs.log"):
        texts = [
            (Path(output_dir) / name).read_text(encoding="utf-8", errors="replace")
            for output_dir in output_dirs
            if (Path(output_dir) / name).is_file()
        ]
        if not texts:
            continue
        target = own if runner.config.log_path else own / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as log:
            log.writelines(texts)


def _merge_json_logs(runner: DryRunRunner, output_dirs: list[str]) -> None:
    """Write the workers' JSON event logs, in the order of their shares, to the path the config names."""
    if not (runner.config.json_log and runner.config.json_path):
        return
    groups = []
    for output_dir in output_dirs:
        path = Path(output_dir) / "logs.json"
        groups.append(json.loads(path.read_text(encoding="utf-8")) if path.is_file() else [])
    target = Path(runner.config.json_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(_merged_json_entries(groups), indent=2), encoding="utf-8")


def _merge_finished(runner: DryRunRunner, jobs: list[_Share]) -> None:
    """Merge what the finished workers wrote, for a run that stopped: a partial file must not replace the stop."""
    output_dirs = [share.output_dir for share in jobs]
    for merge in (_merge_junit_reports, _merge_json_logs, _merge_worker_logs):
        try:
            merge(runner, output_dirs)
        except Exception as exc:  # noqa: BLE001 - the stop that ended the run is the error to report
            internal_logger.warning("Could not merge a worker's output after the stop: %s", exc)


def _parallel_dry_run(args: RunnerArgs) -> bool:
    """Dry-run the cases in several processes when none can pass a value to another; in order otherwise."""
    runner = DryRunRunner(args)
    jobs: list[_Share] = []
    cleaned = False
    try:
        if runner.output is OutputMode.TREE:
            internal_logger.warning("--jobs runs test cases out of order, which the tree display cannot follow; running them in order. Use --output plain to run them in parallel.")
            cleaned = True
            return not _has_failed_results(run_until_stopped(runner.execute()))
        node, cases = runner.execution_queue, []
        while node:
            if node.kind is CaseKind.TEST:
                cases.append(node.name)
            node = node.next
        # A repeat renames its cases, which a worker's own run would not select; cases that share a
        # store must keep their order, and a device only exists in the parent's run.
        if args.device is not None or args.repeat > 1 or _shares_a_selection(cases) or _store_may_change(runner) or len(cases) < 2:
            cleaned = True  # the run cleans itself up, as the sequential path does
            return not _has_failed_results(run_until_stopped(runner.execute()))
        initial = dict(runner.elements_data.elements)
        # Contiguous shares, so the merged report lists the cases in the order they were read.
        size = -(-len(cases) // args.jobs)
        groups = [cases[start:start + size] for start in range(0, len(cases), size)]
        jobs = [
            _Share(args.folder_path, group, tempfile.mkdtemp(prefix="optics-dry-"), runner.output, args.runner)
            for group in groups
        ]
        context = multiprocessing.get_context("spawn")
        executors = [ProcessPoolExecutor(max_workers=1, mp_context=context) for _ in jobs]
        try:
            with stops(_stop_run):
                futures = [executor.submit(_dry_run_group, job) for executor, job in zip(executors, jobs)]
                batches = [future.result() for future in futures]
        finally:
            for executor in executors:
                executor.shutdown(wait=True, cancel_futures=True)
        if any(store != initial for _, store in batches):
            # A case did change the store, so the shares were not independent after all: run in order.
            cleaned = True
            return not _has_failed_results(run_until_stopped(runner.execute()))
        passed = all(group_passed for group_passed, _ in batches)
        runner.cleanup()  # writes this run's own (empty) report, replaced below by the merged one
        cleaned = True
        _merge_junit_reports(runner, [share.output_dir for share in jobs])
        _merge_json_logs(runner, [share.output_dir for share in jobs])
        _merge_worker_logs(runner, [share.output_dir for share in jobs])
        return passed
    finally:
        if not cleaned:  # an interrupted or refused run still ends the session it opened
            runner.cleanup()
            if jobs:  # a stopped run keeps the report of the shares that finished
                _merge_finished(runner, jobs)
        for share in jobs:
            shutil.rmtree(share.output_dir, ignore_errors=True)


def _output_for_process(output: OutputMode | None, use_printer: bool) -> OutputMode:
    # Only the entry points that own the process move the consoles, so a run_project caller keeps its own.
    mode = output_mode_for(output, use_printer)
    if prints_lines(mode):
        console_logs_to_stderr()
    return mode


def execute_main(
    folder_path: str,
    runner: str = "test_runner",
    use_printer: bool = True,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    output: OutputMode | None = None,
    *,
    repeat: int = 1,
):
    """Entry point for execute command."""
    output = _output_for_process(output, use_printer)
    try:
        passed = run_project(folder_path, runner, use_printer, include, exclude, output, repeat=repeat)
    except (KeyboardInterrupt, SystemExit):
        # This process ends as stopped: one more stop would only cut its exit short, on Windows with 0xC000013A.
        ignore_stops()
        raise
    if not passed:
        sys.exit(1)


def run_project(
    folder_path: str,
    runner: str = "test_runner",
    use_printer: bool = True,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    output: OutputMode | None = None,
    *,
    repeat: int = 1,
) -> bool:
    """Execute a project; True when nothing failed.

    ``include``/``exclude`` replace the selection in config.yaml when either
    is given. ``output`` picks how progress is shown; without it ``use_printer``
    picks ``auto`` or ``none``. A run that cannot start shows why, writes its
    report and returns False. Split out of ``execute_main`` so an in-process
    caller can read the outcome instead of catching the ``SystemExit`` the CLI
    reports failure with."""
    args = RunnerArgs(
        folder_path=folder_path, runner=runner, use_printer=use_printer,
        output=output, include=include, exclude=exclude, repeat=repeat,
    )
    runner_instance = ExecuteRunner(args)
    with _trace_project(runner_instance) if repeat > 1 else nullcontext():
        return _run_project(runner_instance, folder_path)


@contextmanager
def _trace_project(runner: ExecuteRunner):
    handler = get_junit_handler_registry().get_handler(runner.session_id)
    if handler is None:
        runner.cleanup()
        raise OpticsError(Code.E0701, message="Repeated runs require an execution output directory.")
    trace = RepeatTrace(handler.output_path.parent)
    try:
        runner.observe_repeats(trace.target())
    except BaseException:
        trace.close()
        runner.cleanup()
        raise
    try:
        yield
    finally:
        with stops(signal.SIG_IGN):
            try:
                flaky = trace.publish(handler.testsuites)
                elapsed = sum(float(suite.get('time', '0')) for suite in handler.testsuites.iter('testsuite'))
                write_report(PoolRun(project=handler.suite_name or Path(runner.folder_path).name, devices=[], split=False,
                                     elapsed=elapsed, suites=handler.testsuites, notes={}, output_dir=trace.output,
                                     repeat=runner.repeat, flaky=flaky, solo=True))
                emit_flaky_cases(flaky, runner.output)
            finally:
                trace.close()


def _run_project(runner_instance: ExecuteRunner, folder_path: str) -> bool:
    problem = start_problem(runner_instance, folder_path)
    if problem is not None:
        show_start_panel(problem.lines, problem.code)
        runner_instance.report_no_start(problem)
        runner_instance.cleanup()
        return False
    results = run_until_stopped(runner_instance.execute())
    return not _has_failed_results(results)


# Ctrl-Break is SIGBREAK, on Windows only: the second stop of a GitHub Actions cancel there, as SIGTERM is elsewhere.
_STOP_SIGNALS = tuple(getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGBREAK") if hasattr(signal, name))


@contextmanager
def stops(handler):
    """Ctrl-C, SIGTERM and Ctrl-Break call ``handler`` in the main thread for as long as the block runs."""
    in_main_thread = threading.current_thread() is threading.main_thread()
    previous = {stop: signal.signal(stop, handler) for stop in _STOP_SIGNALS} if in_main_thread else {}
    try:
        yield
    finally:
        for stop, earlier in previous.items():
            signal.signal(stop, earlier)


def run_until_stopped(coroutine):
    """Run ``coroutine``; Ctrl-C, SIGTERM and Ctrl-Break raise in it at once, so the cleanup that writes the JUnit report and ends
    the sessions runs."""
    with stops(_stop_run):
        return asyncio.run(coroutine)


def ignore_stops() -> None:
    """Ignore every stop from now on, in the main thread: a run that ends as stopped would only be cut short by one.

    For the cleanup of a stopped run, and for a command whose process ends with its stop. An in-process caller of
    ``run_project`` gets its own handlers back from ``stops``."""
    if threading.current_thread() is threading.main_thread():
        for stop in _STOP_SIGNALS:
            signal.signal(stop, signal.SIG_IGN)


def _stop_run(signum: int, _frame) -> NoReturn:
    # A second stop would cut short the cleanup that writes the report and closes the driver.
    ignore_stops()
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + signum)


def dryrun_main(
    folder_path: str,
    runner: str = "test_runner",
    use_printer: bool = True,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    output: OutputMode | None = None,
    jobs: int = 1,
):
    """Entry point for dry run command."""
    output = _output_for_process(output, use_printer)
    args = RunnerArgs(
        folder_path=folder_path, runner=runner, use_printer=use_printer,
        output=output, include=include, exclude=exclude, jobs=jobs,
    )
    passed = dry_run_project(args)
    dry_run_note(output)
    if not passed:
        sys.exit(1)


def dry_run_project(args: RunnerArgs) -> bool:
    """Dry-run the project as ``args`` select it; True when every check passed."""
    if args.jobs > 1:
        return _parallel_dry_run(args)
    return not _has_failed_results(run_until_stopped(DryRunRunner(args).execute()))


def dry_run_note(output: OutputMode) -> None:
    note_stream = sys.stderr if prints_lines(output) else sys.stdout
    print("\ndry_run checks the keywords, their params and the names they use. "
          "It does not check locators, the app or the device: optics execute does.", file=note_stream)


def _warn_replaced_config(file_path: str, previous_path: str | None) -> None:
    if previous_path is not None:
        internal_logger.warning(
            f"More than one config file in the project: {file_path} replaces {previous_path}."
        )
