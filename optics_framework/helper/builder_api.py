"""FastAPI router for the Optics Visual Test Builder."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from optics_framework.common.error import OpticsError, plain
from optics_framework.common.session_manager import Session
from optics_framework.helper.builder import (
    BuilderStep,
    BuilderSuite,
    BuilderWorkspaceManager,
    SuiteFormat,
    execute_builder_step,
    inspect_point,
    inspect_screen_with_stability,
    load_suite_from_project,
    render_suite_files,
    save_suite_to_project,
    sync_status,
    verify_locator_live,
)

_SESSION_NOT_FOUND = "Session not found"
_DISK_SYNC_FORBIDDEN = "Disk project sync is enabled only when launched via 'optics builder <project_folder>'"
_UI_PATH = Path(__file__).parent / "builder_ui.html"

builder_workspace = BuilderWorkspaceManager()


class PointInspectRequest(BaseModel):
    x: int
    y: int


class VerifyLocatorRequest(BaseModel):
    locator: str


class SuiteUpdateRequest(BaseModel):
    format: SuiteFormat = "yaml"
    test_cases: dict[str, list[str]] = Field(default_factory=dict)
    modules: dict[str, list[BuilderStep]] = Field(default_factory=dict)
    elements: dict[str, list[str]] = Field(default_factory=dict)
    secret_elements: list[str] = Field(default_factory=list)


class RunBuilderStepRequest(BaseModel):
    test_case: str = "Visual Test"
    module_name: str = "Main Flow"
    keyword: str
    params: list[str] = Field(default_factory=list)
    execute: bool = True
    add_to_module: bool = True
    element_name: Optional[str] = None
    locators: list[str] = Field(default_factory=list)
    secret: bool = False


class SaveSuiteRequest(BaseModel):
    force: bool = False


def _suite_payload(suite: BuilderSuite) -> dict[str, Any]:
    return {
        "suite": suite.model_dump(mode="json"),
        "files": render_suite_files(suite),
        "sync": sync_status(suite),
    }


async def _async_suite_payload(suite: BuilderSuite) -> dict[str, Any]:
    return await asyncio.to_thread(_suite_payload, suite)


def _require_session(get_session: Callable[[str], Optional[Session]], session_id: str) -> Session:
    session = get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=_SESSION_NOT_FOUND)
    return session


def _require_disk_access(allow_disk: Callable[[], bool]) -> str:
    if not builder_workspace.bound_project_path and not allow_disk():
        raise HTTPException(status_code=403, detail=_DISK_SYNC_FORBIDDEN)
    if not builder_workspace.bound_project_path:
        raise HTTPException(status_code=400, detail="No project folder is bound to this builder instance")
    return builder_workspace.bound_project_path


def _register_element_in_suite(suite: BuilderSuite, body: RunBuilderStepRequest) -> None:
    if not body.element_name:
        return
    name = body.element_name.strip()
    if not name:
        return
    if body.secret:
        suite.secret_elements.add(name)
        suite.dirty = True
    if body.locators:
        suite.elements[name] = [loc for loc in body.locators if loc.strip()]
        suite.dirty = True
    elif body.secret and name not in suite.elements:
        suite.elements[name] = ["<redacted>"]


def _record_builder_step(suite: BuilderSuite, body: RunBuilderStepRequest, execution: Optional[dict[str, Any]]) -> None:
    tc_mods = suite.test_cases.setdefault(body.test_case, [])
    if body.module_name not in tc_mods:
        tc_mods.append(body.module_name)
    steps = suite.modules.setdefault(body.module_name, [])
    if not body.add_to_module:
        return
    step = BuilderStep(
        keyword=body.keyword,
        params=list(body.params),
        last_status=execution["status"] if execution else None,
        last_duration_ms=execution["duration_ms"] if execution else None,
        last_strategy=execution["strategy"] if execution else None,
        last_error=execution["error"] if execution else None,
        last_result=execution["result"] if execution else None,
    )
    steps.append(step)
    suite.dirty = True


def _raise_for_optics_error(exc: Exception) -> None:
    if isinstance(exc, OpticsError):
        raise HTTPException(status_code=exc.status_code, detail=exc.to_payload(include_status=True)) from exc
    raise HTTPException(status_code=500, detail=plain(exc)) from exc


def _execute_and_record_step(session: Session, body: RunBuilderStepRequest) -> dict[str, Any]:
    suite = builder_workspace.get_or_create(session.session_id)
    _register_element_in_suite(suite, body)
    execution: Optional[dict[str, Any]] = None
    if body.execute:
        execution = execute_builder_step(session, suite, body.keyword, body.params)
    _record_builder_step(suite, body, execution)
    inspect_after: Optional[dict[str, Any]] = None
    if body.execute:
        try:
            inspect_after = inspect_screen_with_stability(session)
        except Exception:
            inspect_after = None
    return {"execution": execution, "inspect": inspect_after, **_suite_payload(suite)}


async def _run_builder_step_impl(session: Session, body: RunBuilderStepRequest) -> dict[str, Any]:
    try:
        async with session.keyword_lock:
            return await asyncio.to_thread(_execute_and_record_step, session, body)
    except Exception as exc:
        _raise_for_optics_error(exc)


async def _inspect_point_impl(session: Session, body: PointInspectRequest) -> dict[str, Any]:
    try:
        async with session.keyword_lock:
            data = await asyncio.to_thread(inspect_screen_with_stability, session)
        return {"element": inspect_point(data, body.x, body.y), "inspect": data}
    except Exception as exc:
        _raise_for_optics_error(exc)


def create_builder_router(
    get_session: Callable[[str], Optional[Session]],
    allow_disk: Callable[[], bool],
) -> APIRouter:
    """Create the FastAPI router for the Visual Test Builder UI and API."""
    router = APIRouter()

    @router.get("/builder", response_class=HTMLResponse)
    async def builder_page() -> HTMLResponse:
        return HTMLResponse(_UI_PATH.read_text(encoding="utf-8"))

    @router.get("/v1/builder/project")
    async def builder_project_info() -> dict[str, Any]:
        bound = builder_workspace.bound_project_path
        has_config = bool(bound and (Path(bound) / "config.yaml").is_file())
        return {"bound": bool(bound), "project_name": Path(bound).name if bound else None, "has_config": has_config}

    @router.get(
        "/v1/builder/sessions/{session_id}/inspect",
        responses={404: {"description": _SESSION_NOT_FOUND}, 500: {"description": "Inspection failed"}},
    )
    async def inspect_session_screen(session_id: str) -> dict[str, Any]:
        session = _require_session(get_session, session_id)
        try:
            async with session.keyword_lock:
                return await asyncio.to_thread(inspect_screen_with_stability, session)
        except Exception as exc:
            _raise_for_optics_error(exc)

    @router.post(
        "/v1/builder/sessions/{session_id}/inspect/point",
        responses={404: {"description": _SESSION_NOT_FOUND}, 500: {"description": "Point inspection failed"}},
    )
    async def inspect_session_point(session_id: str, body: PointInspectRequest) -> dict[str, Any]:
        return await _inspect_point_impl(_require_session(get_session, session_id), body)

    @router.post(
        "/v1/builder/sessions/{session_id}/verify-locator",
        responses={
            400: {"description": "Invalid locator"},
            404: {"description": _SESSION_NOT_FOUND},
            500: {"description": "Verification failed"},
        },
    )
    async def verify_session_locator(session_id: str, body: VerifyLocatorRequest) -> dict[str, Any]:
        session = _require_session(get_session, session_id)
        try:
            async with session.keyword_lock:
                return await asyncio.to_thread(verify_locator_live, session, body.locator)
        except Exception as exc:
            _raise_for_optics_error(exc)

    @router.get("/v1/builder/sessions/{session_id}/suite", responses={404: {"description": _SESSION_NOT_FOUND}})
    async def get_builder_suite(session_id: str) -> dict[str, Any]:
        session = _require_session(get_session, session_id)
        async with session.keyword_lock:
            suite = await asyncio.to_thread(builder_workspace.get_or_create, session_id)
            return await _async_suite_payload(suite)

    @router.put("/v1/builder/sessions/{session_id}/suite", responses={404: {"description": _SESSION_NOT_FOUND}})
    async def update_builder_suite(session_id: str, body: SuiteUpdateRequest) -> dict[str, Any]:
        session = _require_session(get_session, session_id)
        async with session.keyword_lock:
            existing = await asyncio.to_thread(builder_workspace.get_or_create, session_id)
            updated = BuilderSuite(
                format=body.format,
                project_path=existing.project_path,
                test_cases=body.test_cases if "test_cases" in body.model_fields_set else existing.test_cases,
                modules=body.modules if "modules" in body.model_fields_set else existing.modules,
                elements=body.elements if "elements" in body.model_fields_set else existing.elements,
                secret_elements=set(body.secret_elements),
                file_map=existing.file_map,
                disk_digest=existing.disk_digest,
                dirty=True,
            )
            return await _async_suite_payload(builder_workspace.replace(session_id, updated))

    @router.post(
        "/v1/builder/sessions/{session_id}/steps/run",
        responses={
            400: {"description": "Invalid step"},
            404: {"description": _SESSION_NOT_FOUND},
            500: {"description": "Step execution failed"},
        },
    )
    async def run_builder_step(session_id: str, body: RunBuilderStepRequest) -> dict[str, Any]:
        return await _run_builder_step_impl(_require_session(get_session, session_id), body)

    @router.post(
        "/v1/builder/sessions/{session_id}/suite/save",
        responses={
            400: {"description": "Cannot save suite"},
            403: {"description": _DISK_SYNC_FORBIDDEN},
            404: {"description": _SESSION_NOT_FOUND},
            500: {"description": "Save failed"},
        },
    )
    async def save_builder_suite(session_id: str, body: SaveSuiteRequest) -> dict[str, Any]:
        session = _require_session(get_session, session_id)
        bound = _require_disk_access(allow_disk)
        try:
            async with session.keyword_lock:
                suite = await asyncio.to_thread(builder_workspace.get_or_create, session_id)
                return await asyncio.to_thread(save_suite_to_project, suite, bound, force=body.force)
        except Exception as exc:
            _raise_for_optics_error(exc)

    @router.post(
        "/v1/builder/sessions/{session_id}/suite/reload",
        responses={
            400: {"description": "Cannot reload suite"},
            403: {"description": _DISK_SYNC_FORBIDDEN},
            404: {"description": _SESSION_NOT_FOUND},
        },
    )
    async def reload_builder_suite(session_id: str) -> dict[str, Any]:
        session = _require_session(get_session, session_id)
        bound = _require_disk_access(allow_disk)
        async with session.keyword_lock:
            reloaded = await asyncio.to_thread(load_suite_from_project, bound)
            return await _async_suite_payload(builder_workspace.replace(session_id, reloaded))

    return router
