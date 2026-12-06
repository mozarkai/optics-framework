"""The test builder page that ``optics serve`` serves, and the project edit it saves through.

The page keeps the project on the machine of the person using it: their browser opens the folder and writes the
files. The server only turns the text it is sent into new text, so a caller never makes it read or write a path.
"""
import asyncio
import json
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from optics_framework.common.agent_core import ELEMENT_SLOTS, HIDDEN_PARAMS, VALUE_PARAMS
from optics_framework.common.error import OpticsError
from optics_framework.helper.project_edit import (
    AddElement, AddSteps, AddTestStep, Change, Project, Step, config_devices, config_sources, edit_project, session_csv,
)

PAGE = Path(__file__).with_name("builder_page")
# The page runs only its own files and talks only to the server that sent it.
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

router = APIRouter()


class StepBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keyword: str
    params: dict[str, str] = {}
    secrets: dict[str, str] = {}  # param -> the environment variable a run reads its value from; never the value


class AddStepsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    add: Literal["steps"]
    module: str
    steps: list[StepBody] = Field(min_length=1)
    file: str | None = None


class AddElementBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    add: Literal["element"]
    name: str
    locators: list[str] = Field(min_length=1)
    file: str | None = None


class AddTestStepBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    add: Literal["test_step"]
    test_case: str
    module: str
    device: str = ""
    file: str | None = None


ChangeBody = Annotated[AddStepsBody | AddElementBody | AddTestStepBody, Field(discriminator="add")]


MAX_PROJECT_FILES = 500
MAX_PROJECT_CHANGES = 200
MAX_PROJECT_BYTES = 5 * 1024 * 1024


class ProjectEdits(BaseModel):
    """A project's CSV and YAML files by their path in the project folder, and what to add to them."""
    model_config = ConfigDict(extra="forbid")
    files: dict[str, str] = Field(max_length=MAX_PROJECT_FILES)
    changes: list[ChangeBody] = Field(default_factory=list, max_length=MAX_PROJECT_CHANGES)


async def _read_bounded_body(request: Request, limit: int) -> bytes:
    """Read the raw request body up to ``limit`` bytes, refusing oversized payloads before JSON parsing."""
    header = request.headers.get("content-length")
    if header is not None and header.isdecimal() and int(header) > limit:
        raise HTTPException(status_code=413, detail=f"Request body exceeds the {limit // (1024 * 1024)} MB limit.")
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(status_code=413, detail=f"Request body exceeds the {limit // (1024 * 1024)} MB limit.")
    return bytes(buf)


def _change(body: AddStepsBody | AddElementBody | AddTestStepBody) -> Change:
    if isinstance(body, AddStepsBody):
        return AddSteps(body.module, [Step(step.keyword, step.params, step.secrets) for step in body.steps], body.file)
    if isinstance(body, AddElementBody):
        return AddElement(body.name, body.locators, body.file)
    return AddTestStep(body.test_case, body.module, body.device, body.file)


def _project_reply(project: Project) -> dict:
    modules_csv, elements_csv = session_csv(project)
    return {
        "test_cases": {name: [{"module": str(step), "device": getattr(step, "device", "")} for step in steps]
                       for name, steps in project.test_cases.items()},
        "modules": {name: [{"keyword": keyword, "params": params} for keyword, params in steps]
                    for name, steps in project.modules.items()},
        "elements": project.elements,
        "files": {name: sorted(kinds) for name, kinds in project.kinds.items()},
        "defined_in": project.defined_in,
        "modules_csv": modules_csv,
        "elements_csv": elements_csv,
    }


@router.post(
    "/v1/project/edits",
    responses={
        400: {"description": "A change the files cannot take without losing or altering what they hold (E0501)"},
        413: {"description": "Request body exceeds the 5 MB limit"},
        422: {"description": "Invalid JSON or schema validation error"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ProjectEdits.model_json_schema()}},
        }
    },
)
async def project_edits(request: Request):
    """
    Add steps, elements and test case steps to the project files sent, and return only the files that change.
    Nothing already in a file is moved, rewritten or removed; the result is read back as ``optics execute`` reads a
    project and refused unless it holds exactly the old project plus the additions. With no changes, it returns the
    project as the runner reads it, and its modules and elements as ``PUT /v1/sessions/{id}/modules`` takes them.
    """
    raw = await _read_bounded_body(request, MAX_PROJECT_BYTES)
    try:
        body = ProjectEdits.model_validate(json.loads(raw))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=422, detail=f"Invalid JSON body: {e}") from e
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors()) from e
    try:
        changed, project = await asyncio.to_thread(edit_project, body.files, [_change(change) for change in body.changes])
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    return {"files": changed, "project": _project_reply(project), "sources": config_sources(body.files),
            "devices": config_devices(body.files) or []}


@router.get("/v1/builder/params")
async def builder_params():
    """How the page fills a keyword's form, from the tables the agent session uses: the params that take an
    element, the param each typing keyword types into (a secret field's value goes there), and the params left out."""
    return {"element": list(ELEMENT_SLOTS), "typed_value": VALUE_PARAMS, "hidden": list(HIDDEN_PARAMS)}


@router.get("/builder", include_in_schema=False)
async def builder_page() -> Response:
    return _page_file("index.html")


@router.get("/builder/{name}", include_in_schema=False, responses={404: {"description": "No file of the page has this name"}})
async def builder_file(name: str) -> Response:
    if name not in PAGE_FILES:
        raise HTTPException(status_code=404, detail="Not Found")
    return _page_file(name)


# The path of each file comes from this table, never from the name in a request.
PAGE_FILES = {
    "index.html": (PAGE / "index.html", "text/html; charset=utf-8"),
    "builder.css": (PAGE / "builder.css", "text/css; charset=utf-8"),
    "builder.js": (PAGE / "builder.js", "text/javascript; charset=utf-8"),
}


def _page_file(name: str) -> Response:
    path, media_type = PAGE_FILES[name]
    return Response(
        path.read_bytes(),
        media_type=media_type,
        headers={"Content-Security-Policy": PAGE_POLICY, "X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"},
    )
