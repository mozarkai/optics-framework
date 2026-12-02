"""Visual Test Builder state, locator inspection, single-step execution, and CSV/YAML sync."""
from __future__ import annotations

import csv
import hashlib
import io
import os
import time
import uuid
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field

from optics_framework.api import Verifier
from optics_framework.api.flow_control import reads_environment
from optics_framework.api.keywords import build_keywords
from optics_framework.common import fallback, keyword_outcome, locator_stability, screen_snapshot
from optics_framework.common.error import Code, OpticsError, plain
from optics_framework.common.image_decode import image_size
from optics_framework.common.logging_config import internal_logger, use_secrets
from optics_framework.common.runner.data_reader import CSVDataReader, YAMLDataReader
from optics_framework.common.runner.step_params import refuse_store_as, step_arguments, step_candidates
from optics_framework.common.session_manager import Session
from optics_framework.common.utils import encode_numpy_to_base64, escape_csv_value
from optics_framework.helper.execute import find_files

SuiteFormat = Literal["yaml", "csv"]

_YAML_EXTS = (".yaml", ".yml")
_DEFAULT_TEST_CASE = "Visual Test"
_DEFAULT_MODULE = "Main Flow"
_YAML_TEST_CASES_REL = "test_cases/test_cases.yaml"
_YAML_MODULES_REL = "modules/modules.yaml"
_YAML_ELEMENTS_REL = "test_data/elements.yaml"
_CSV_TEST_CASES_REL = "test_cases/test_cases.csv"
_CSV_MODULES_REL = "modules/modules.csv"
_CSV_ELEMENTS_REL = "test_data/elements.csv"


class BuilderStep(BaseModel):
    """One keyword step inside a visual builder module."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    keyword: str
    params: list[str] = Field(default_factory=list)
    last_status: Optional[str] = None
    last_duration_ms: Optional[float] = None
    last_strategy: Optional[str] = None
    last_error: Optional[str] = None
    last_result: Optional[Any] = None


class BuilderSuite(BaseModel):
    """In-memory test suite synchronized with YAML or CSV project files."""

    format: SuiteFormat = "yaml"
    project_path: Optional[str] = None
    test_cases: dict[str, list[str]] = Field(default_factory=lambda: {_DEFAULT_TEST_CASE: [_DEFAULT_MODULE]})
    modules: dict[str, list[BuilderStep]] = Field(default_factory=lambda: {_DEFAULT_MODULE: []})
    elements: dict[str, list[str]] = Field(default_factory=dict)
    secret_elements: set[str] = Field(default_factory=set)
    file_map: dict[str, str] = Field(default_factory=dict)
    disk_digest: Optional[str] = None
    dirty: bool = False


def _humanize_keyword(name: str) -> str:
    parts = [p for p in name.replace("_", " ").split() if p]
    return " ".join(p.capitalize() for p in parts)


def _format_yaml_param(value: str) -> str:
    if value == "":
        return '""'
    if any(ch.isspace() for ch in value) and not (value.startswith(('"', "'")) and value.endswith(('"', "'"))):
        escaped = value.replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _step_to_yaml_line(step: BuilderStep) -> str:
    parts = [_humanize_keyword(step.keyword), *(_format_yaml_param(p) for p in step.params)]
    return " ".join(parts)


def _collect_suite_files(project_path: str) -> tuple[list[str], list[str], list[str]]:
    tc_files, mod_files, el_files, _, _, _ = find_files(project_path)
    return [str(p) for p in tc_files], [str(p) for p in mod_files], [str(p) for p in el_files]


def _digest_files(paths: list[str], root: str) -> str:
    hasher = hashlib.sha256()
    for path in sorted(set(paths)):
        if not os.path.isfile(path):
            continue
        rel = os.path.relpath(path, root).replace("\\", "/")
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(Path(path).read_bytes())
        hasher.update(b"\x00")
    return hasher.hexdigest()


def _is_yaml_path(path: str) -> bool:
    return path.lower().endswith(_YAML_EXTS)


def _detect_format(paths: list[str]) -> SuiteFormat:
    if any(p.lower().endswith(".csv") for p in paths) and not any(_is_yaml_path(p) for p in paths):
        return "csv"
    return "yaml"


def _read_with_reader(path: str, kind: str, module_names: Optional[set[str]] = None) -> dict[str, Any]:
    if _is_yaml_path(path):
        yaml_reader = YAMLDataReader()
        if kind == "test_cases":
            return yaml_reader.read_test_cases(path)
        if kind == "modules":
            return yaml_reader.read_modules(path, module_names=module_names)
        return yaml_reader.read_elements(path)
    csv_reader = CSVDataReader()
    if kind == "test_cases":
        return csv_reader.read_test_cases(path)  # NOSONAR - upstream CSVDataReader false positive
    if kind == "modules":
        return csv_reader.read_modules(path, module_names=module_names)
    return csv_reader.read_elements(path)


def _load_modules_map(mod_files: list[str]) -> dict[str, list[BuilderStep]]:
    module_names: set[str] = set()
    for path in mod_files:
        reader = YAMLDataReader() if _is_yaml_path(path) else CSVDataReader()
        module_names.update(reader.read_module_names(path))
    modules: dict[str, list[BuilderStep]] = {}
    for path in mod_files:
        for mod_name, steps in _read_with_reader(path, "modules", module_names).items():
            modules[mod_name] = [
                BuilderStep(keyword=_humanize_keyword(kw), params=[str(p) for p in params])
                for kw, params in steps
            ]
    return modules


def load_suite_from_project(project_path: str) -> BuilderSuite:
    """Load test cases, modules, and elements from ``project_path`` into a ``BuilderSuite``."""
    tc_files, mod_files, el_files = _collect_suite_files(project_path)
    all_files = [*tc_files, *mod_files, *el_files]
    # Snapshot baseline digest before reading files so mid-load edits are flagged as conflicts.
    baseline_digest = _digest_files(all_files, project_path)
    fmt = _detect_format(all_files)

    test_cases: dict[str, list[str]] = {}
    for path in tc_files:
        for tc_name, steps in _read_with_reader(path, "test_cases").items():
            test_cases.setdefault(tc_name, []).extend(str(s) for s in steps)

    modules = _load_modules_map(mod_files)
    elements: dict[str, list[str]] = {}
    for path in el_files:
        for el_name, locators in _read_with_reader(path, "elements").items():
            elements[el_name] = [str(v) for v in locators]

    if not test_cases:
        first_mod = next(iter(modules), _DEFAULT_MODULE)
        test_cases[_DEFAULT_TEST_CASE] = [first_mod]
    if not modules:
        modules[_DEFAULT_MODULE] = []

    file_map: dict[str, str] = {}
    if tc_files:
        file_map["test_cases"] = os.path.relpath(tc_files[0], project_path).replace("\\", "/")
    if mod_files:
        file_map["modules"] = os.path.relpath(mod_files[0], project_path).replace("\\", "/")
    if el_files:
        file_map["elements"] = os.path.relpath(el_files[0], project_path).replace("\\", "/")

    return BuilderSuite(
        format=fmt,
        project_path=project_path,
        test_cases=test_cases,
        modules=modules,
        elements=elements,
        file_map=file_map,
        disk_digest=baseline_digest,
        dirty=False,
    )


def _yaml_element_value(vals: list[str], is_secret: bool) -> Any:
    if is_secret:
        return [screen_snapshot.REDACTED]
    return vals[0] if len(vals) == 1 else list(vals)


def _render_yaml_files(suite: BuilderSuite) -> dict[str, str]:
    tc_path = suite.file_map.get("test_cases") or _YAML_TEST_CASES_REL
    mod_path = suite.file_map.get("modules") or _YAML_MODULES_REL
    el_path = suite.file_map.get("elements") or _YAML_ELEMENTS_REL
    if not _is_yaml_path(tc_path):
        tc_path = _YAML_TEST_CASES_REL
    if not _is_yaml_path(mod_path):
        mod_path = _YAML_MODULES_REL
    if not _is_yaml_path(el_path):
        el_path = _YAML_ELEMENTS_REL

    tc_doc = {"Test Cases": {name: list(steps) for name, steps in suite.test_cases.items()}}
    mod_doc = {
        "Modules": {
            name: [_step_to_yaml_line(step) for step in steps]
            for name, steps in suite.modules.items()
        }
    }
    el_doc = {
        "Elements": {
            name: _yaml_element_value(vals, name in suite.secret_elements)
            for name, vals in suite.elements.items()
            if vals
        }
    }
    return {
        tc_path: yaml.safe_dump(tc_doc, sort_keys=False, allow_unicode=True),
        mod_path: yaml.safe_dump(mod_doc, sort_keys=False, allow_unicode=True),
        el_path: yaml.safe_dump(el_doc, sort_keys=False, allow_unicode=True),
    }


def _csv_text(header: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=header, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: row.get(key, "") for key in header})
    return buf.getvalue()


def _csv_path(existing: Optional[str], default: str) -> str:
    return existing if existing and existing.lower().endswith(".csv") else default


def _csv_modules_text(modules: dict[str, list[BuilderStep]]) -> str:
    max_params = max((len(step.params) for steps in modules.values() for step in steps), default=1)
    header = ["module_name", "module_step", *[f"param_{i}" for i in range(1, max_params + 1)]]
    rows: list[dict[str, str]] = []
    for mod_name, steps in modules.items():
        for step in steps:
            row = {"module_name": mod_name, "module_step": _humanize_keyword(step.keyword)}
            for idx, val in enumerate(step.params, start=1):
                row[f"param_{idx}"] = escape_csv_value(val)
            rows.append(row)
    return _csv_text(header, rows)


def _csv_elements_text(elements: dict[str, list[str]], secret_elements: set[str]) -> str:
    max_locs = max((len(vals) for vals in elements.values()), default=1)
    header = ["Element_Name", "Element_ID", *[f"Element_ID_{i}" for i in range(2, max_locs + 1)]]
    rows: list[dict[str, str]] = []
    for el_name, vals in elements.items():
        effective = [screen_snapshot.REDACTED] if el_name in secret_elements else vals
        if not effective:
            continue
        row = {"Element_Name": el_name, "Element_ID": escape_csv_value(effective[0])}
        for idx, loc in enumerate(effective[1:], start=2):
            row[f"Element_ID_{idx}"] = escape_csv_value(loc)
        rows.append(row)
    return _csv_text(header, rows)


def _render_csv_files(suite: BuilderSuite) -> dict[str, str]:
    tc_path = _csv_path(suite.file_map.get("test_cases"), _CSV_TEST_CASES_REL)
    mod_path = _csv_path(suite.file_map.get("modules"), _CSV_MODULES_REL)
    el_path = _csv_path(suite.file_map.get("elements"), _CSV_ELEMENTS_REL)

    tc_rows = [
        {"test_case": tc_name, "test_step": mod_name}
        for tc_name, mod_list in suite.test_cases.items()
        for mod_name in mod_list
    ]
    return {
        tc_path: _csv_text(["test_case", "test_step"], tc_rows),
        mod_path: _csv_modules_text(suite.modules),
        el_path: _csv_elements_text(suite.elements, suite.secret_elements),
    }


def render_suite_files(suite: BuilderSuite) -> dict[str, str]:
    """Render ``suite`` into relative file path -> file content strings."""
    if suite.format == "csv":
        return _render_csv_files(suite)
    return _render_yaml_files(suite)


def sync_status(suite: BuilderSuite) -> dict[str, Any]:
    """Compute synchronization state between the in-memory builder suite and disk."""
    if not suite.project_path:
        return {"status": "unsaved", "dirty": suite.dirty, "disk_changed": False}
    tc_files, mod_files, el_files = _collect_suite_files(suite.project_path)
    current_digest = _digest_files([*tc_files, *mod_files, *el_files], suite.project_path)
    disk_changed = suite.disk_digest is not None and current_digest != suite.disk_digest
    if suite.dirty and disk_changed:
        status = "conflict"
    elif disk_changed:
        status = "disk_modified"
    elif suite.dirty:
        status = "builder_modified"
    else:
        status = "in_sync"
    return {"status": status, "dirty": suite.dirty, "disk_changed": disk_changed}


def _safe_join(root: Path, rel_path: str) -> Path:
    resolved_root = root.resolve()
    candidate = (resolved_root / rel_path).resolve()
    if resolved_root not in candidate.parents and candidate != resolved_root:
        raise OpticsError(Code.E0501, f"Refusing path outside project root: {rel_path}")
    return candidate


def _remove_stale_other_format_files(target: str, suite_format: SuiteFormat, kept_paths: set[Path]) -> None:
    tc_files, mod_files, el_files = _collect_suite_files(target)
    for raw in (*tc_files, *mod_files, *el_files):
        resolved = Path(raw).resolve()
        if resolved in kept_paths:
            continue
        is_other = _is_yaml_path(raw) if suite_format == "csv" else raw.lower().endswith(".csv")
        if is_other and resolved.is_file():
            resolved.unlink()


def save_suite_to_project(
    suite: BuilderSuite,
    project_path: Optional[str] = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Write ``suite`` to ``project_path`` as YAML or CSV files and update sync digest."""
    target = project_path or suite.project_path
    if not target:
        raise OpticsError(Code.E0501, "No project path configured for saving")

    suite.project_path = target
    state = sync_status(suite)
    if state["disk_changed"] and not force:
        raise OpticsError(
            Code.E0501,
            "Suite files on disk changed since loading; reload or pass force=true to overwrite",
        )

    rendered = render_suite_files(suite)
    root = Path(target)
    written_paths: list[str] = []
    written_resolved: set[Path] = set()
    rel_keys = list(rendered.keys())
    for rel_path, content in rendered.items():
        dest = _safe_join(root, rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written_paths.append(str(dest))
        written_resolved.add(dest.resolve())

    _remove_stale_other_format_files(target, suite.format, written_resolved)
    if len(rel_keys) == 3:
        suite.file_map = {"test_cases": rel_keys[0], "modules": rel_keys[1], "elements": rel_keys[2]}

    suite.disk_digest = _digest_files(written_paths, target)
    suite.dirty = False
    return {
        "saved_files": written_paths,
        "format": suite.format,
        "sync": sync_status(suite),
    }


def _normalize_bounds(raw: Any) -> Optional[list[int]]:
    box = screen_snapshot._bounds(raw)
    return list(box) if box is not None else None


def _screenshot_dimensions(screenshot_np: Any, screenshot_b64: str) -> tuple[int, int]:
    if screenshot_np is not None:
        return int(screenshot_np.shape[1]), int(screenshot_np.shape[0])
    if not screenshot_b64:
        return 0, 0
    try:
        import base64
        return image_size(base64.b64decode(screenshot_b64))
    except Exception:
        return 0, 0


def _serialize_inspected_row(
    row: screen_snapshot.Row, rep: Optional[locator_stability.ElementStabilityReport]
) -> dict[str, Any]:
    return {
        "ref": row.ref,
        "label": row.label,
        "cls": row.cls,
        "act": list(row.act),
        "bounds": list(row.bounds) if row.bounds else None,
        "offscreen": row.offscreen,
        "secret": row.secret,
        "state": row.state,
        "suggested_name": rep.suggested_name if rep else row.ref,
        "recommended": rep.recommended if rep else (row.loc or None),
        "best_score": rep.best_score if rep else 0,
        "best_grade": rep.best_grade if rep else "D",
        "candidates": [c.to_dict() for c in rep.candidates] if rep else [],
    }


def inspect_screen_with_stability(
    session: Session,
    filter_config: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Capture live screenshot + interactive elements and score every element's candidate locators."""
    verifier = session.optics.build(Verifier)
    keywords = build_keywords(session)
    screenshot_np = verifier._safe_capture_screenshot_np()
    elements: list[dict[str, Any]] = []
    if keywords.action_keyword is not None and not filter_config:
        try:
            elements = keywords.action_keyword.strategy_manager.get_interactive_elements(None, compact=True) or []
        except Exception:
            elements = []
    if not elements:
        elements = verifier._collect_interactive_elements(filter_config, screenshot_np) or []
    try:
        ps_result = verifier.strategy_manager.capture_pagesource()
        page_source = ps_result[0] if ps_result else ""
    except Exception:
        page_source = ""

    screenshot_b64 = encode_numpy_to_base64(screenshot_np) if screenshot_np is not None else ""
    width, height = _screenshot_dimensions(screenshot_np, screenshot_b64)
    if screenshot_np is not None and keywords.action_keyword is not None:
        from optics_framework.common import utils
        utils.scale_interactive_element_bounds(elements, keywords.action_keyword.element_source, screenshot_np)

    snap, reports = locator_stability.analyze_screen(elements, page_source=page_source)
    report_by_ref = {r.ref: r for r in reports}
    enriched = [_serialize_inspected_row(row, report_by_ref.get(row.ref)) for row in snap.all_rows]

    return {
        "screenshot": screenshot_b64,
        "image_width": width,
        "image_height": height,
        "digest": snap.digest,
        "elements": enriched,
    }


def inspect_point(inspect_data: dict[str, Any], x: int, y: int) -> Optional[dict[str, Any]]:
    """Return the innermost element in ``inspect_data`` whose bounds contain ``(x, y)``."""
    matches: list[tuple[int, dict[str, Any]]] = []
    for el in inspect_data.get("elements") or []:
        bounds = _normalize_bounds(el.get("bounds"))
        if not bounds:
            continue
        x1, y1, x2, y2 = bounds
        if x1 <= x <= x2 and y1 <= y <= y2:
            area = max(1, (x2 - x1) * (y2 - y1))
            matches.append((area, el))
    if not matches:
        return None
    matches.sort(key=lambda item: item[0])
    return matches[0][1]


def verify_locator_live(session: Session, locator: str) -> dict[str, Any]:
    """Test ``locator`` against the active session's ``StrategyManager`` without acting."""
    start = time.perf_counter()
    keywords = build_keywords(session)
    if keywords.action_keyword is None:
        raise OpticsError(Code.E0501, "Session has no active driver for live locator verification")
    manager = keywords.action_keyword.strategy_manager
    try:
        located = next(manager.locate(locator), None)
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        if located is None:
            return {"found": False, "strategy": None, "duration_ms": elapsed_ms, "error": "Not found"}
        strategy_name = located.strategy.__class__.__name__ if located.strategy else None
        return {"found": True, "strategy": strategy_name, "duration_ms": elapsed_ms, "error": None}
    except OpticsError as exc:
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return {"found": False, "strategy": None, "duration_ms": elapsed_ms, "error": exc.summary}


def _sync_element_refs(session: Session, suite: BuilderSuite) -> None:
    for name, locators in suite.elements.items():
        if locators:
            session.elements.elements[name] = list(locators)


def execute_builder_step(
    session: Session,
    suite: BuilderSuite,
    keyword: str,
    params: list[str],
) -> dict[str, Any]:
    """Execute one step synchronously against ``session`` and return outcome + timing."""
    _sync_element_refs(session, suite)
    use_secrets(session.elements.secrets)

    keywords = build_keywords(session)
    if keywords.action_keyword is not None:
        keywords.action_keyword._start_popup_run()

    slug = "_".join(keyword.replace("_", " ").split()).lower()
    method = keywords.keyword_map.get(slug)
    if method is None:
        raise OpticsError(Code.E0402, f"Unknown keyword: {keyword}")
    if getattr(session.config, "remote_caller", False) and slug == "read_data" and any(reads_environment(p) for p in params):
        raise OpticsError(Code.E0501, "Read Data ENV: is not available to remote builder callers")

    refuse_store_as(keyword, method, params)
    candidates = step_candidates(method, list(params), session.elements)

    def _call(combo: tuple[Any, ...]) -> Any:
        args, kwargs = step_arguments(method, combo, session.elements)
        return method(*args, **kwargs)

    start = time.perf_counter()
    with keyword_outcome.capture() as outcome:
        try:
            result = fallback.run(candidates, _call, keyword)
            duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
            silent_err = outcome.silent
            return {
                "status": "FAIL" if silent_err else "PASS",
                "duration_ms": duration_ms,
                "strategy": outcome.strategy,
                "result": result,
                "error": silent_err,
                "hint": None,
            }
        except Exception as exc:
            duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
            internal_logger.debug("Builder step %s failed: %s", keyword, exc)
            hint = exc.hint if isinstance(exc, OpticsError) else None
            return {
                "status": "FAIL",
                "duration_ms": duration_ms,
                "strategy": outcome.strategy,
                "result": None,
                "error": exc.summary if isinstance(exc, OpticsError) else plain(exc),
                "hint": hint,
            }


class BuilderWorkspaceManager:
    """Manages per-session ``BuilderSuite`` instances and optional bound local project root."""

    def __init__(self) -> None:
        self._suites: dict[str, BuilderSuite] = {}
        self.bound_project_path: Optional[str] = None

    def bind_project(self, project_path: Optional[str]) -> None:
        self.bound_project_path = os.path.abspath(project_path) if project_path else None

    def get_or_create(self, session_id: str) -> BuilderSuite:
        suite = self._suites.get(session_id)
        if suite is not None:
            return suite
        if self.bound_project_path and os.path.isdir(self.bound_project_path):
            suite = load_suite_from_project(self.bound_project_path)
        else:
            suite = BuilderSuite()
        self._suites[session_id] = suite
        return suite

    def replace(self, session_id: str, suite: BuilderSuite) -> BuilderSuite:
        self._suites[session_id] = suite
        return suite

    def drop(self, session_id: str) -> None:
        self._suites.pop(session_id, None)
