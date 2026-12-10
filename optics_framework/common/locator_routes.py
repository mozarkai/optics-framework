"""``POST /v1/sessions/{id}/locators``: the locators of one element on a session's screen, measured.

The MCP server reads the same report through ``check`` for an ``observe`` ref.
"""
import asyncio
import hashlib
import os
import time
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from optics_framework.api import Verifier
from optics_framework.common import locator_checks
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.image_interface import ImageInterface, ImageMatchNotFound
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import use_secrets
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.session_manager import Session
from optics_framework.common.strategies import ImageDetectionStrategy, screen_of

DEFAULT_LOOKS: list[str | dict[str, Any]] = [locator_checks.REREAD, "scroll"]
_Dim = Annotated[int, Field(ge=1, le=7680)]


class LookSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    size: tuple[_Dim, _Dim] | None = Field(None, description="Width and height in CSS pixels, for a viewport look.")


class LocatorCheck(BaseModel):
    """One of ``at``, ``locator`` or ``element`` picks the element; no typed value and no file path is taken."""

    model_config = ConfigDict(extra="forbid")
    at: tuple[float, float] | None = Field(None, description="A point in window coordinates, as element bounds are.")
    locator: str | None = Field(None, description="A locator of the element.")
    element: str | None = Field(None, description="A session element name; its saved locators are measured in order.")
    looks: list[str | LookSpec] = Field(
        default_factory=lambda: list(DEFAULT_LOOKS),
        max_length=16,
        description="reread, scroll, viewport ({name, size}), color_scheme or reload (reload loses what the page held).",
    )
    # 4 looks of a 5,000-node page took 10.9-11.3 s in Chrome; 30 s leaves that page room on a slower machine.
    timeout_s: float = Field(30, gt=0, le=600, description=(
        "Checked before each read, so one read may end after it; what is left is not_checked."))
    secret: bool = Field(False, description=(
        "Treat the target as a secret field: withhold its label and drop text, OCR and image candidates."))

    @model_validator(mode="after")
    def _one_pick(self) -> "LocatorCheck":
        picked = [name for name in ("at", "locator", "element") if getattr(self, name) is not None]
        if len(picked) != 1:
            raise ValueError("Give exactly one of at, locator or element.")
        self.planned()
        return self

    def planned(self) -> list[locator_checks.Look]:
        return locator_checks.looks_from([look if isinstance(look, str) else look.model_dump() for look in self.looks])


def _refused(code: Code, message: str) -> OpticsError:
    return OpticsError(code, message=message)


def _saved(session: Session, name: str) -> list[str]:
    saved = [str(v) for v in session.elements.get_element(name) or []]
    if not saved:
        raise _refused(Code.E0403, f"The session has no element named '{name}'.")
    return saved


def _target(manager: Any, rows: list[dict], body: LocatorCheck, saved: list[str]) -> locator_checks.Target:
    point = body.at
    for locator in saved or ([body.locator] if body.locator else []):
        try:
            _, hit = locator_checks.read_locator(manager, locator)
        except OpticsError as e:
            raise_if_session_dead(e)
            continue
        if hit is not None:
            point = ((hit[0] + hit[2]) / 2, (hit[1] + hit[3]) / 2)
            break
    target = locator_checks.target_at(rows, point) if point is not None else None
    if target is None:
        raise _refused(Code.E0201, "No element on the screen is where that points.")
    if body.secret and not target.secret:
        target = locator_checks.Target(target.row, target.box, locator_checks.REDACTED, target.cls, True)
    return target


def _image_name(manager: Any, target: locator_checks.Target, sharing: list[Session]) -> str | None:
    """A template of the target, saved in the start call's own folder; the reply names it, never its path."""
    if target.secret or not locator_checks.matches_images(manager):
        return None
    png = locator_checks.crop_png(manager, target.box)
    if png is None:
        return None
    name = f"locator_{hashlib.sha256(png).hexdigest()[:16]}.png"
    folder = sharing[0]._session_dir
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "wb") as file:
        file.write(png)
    for session in sharing:
        session.inline_templates[name] = os.path.join(folder, name)
    return name


def check(session: Session, body: LocatorCheck, sharing: list[Session]) -> dict[str, Any]:
    """The report for ``body`` on ``session``'s screen; run it on the session's device, under its keyword lock."""
    deadline = time.perf_counter() + body.timeout_s
    use_secrets(session.elements.secrets)
    looks = body.planned()
    manager = session.optics.build(Verifier).strategy_manager
    saved = _saved(session, body.element) if body.element else []
    target = _target(manager, manager.get_interactive_elements(), body, saved)
    image = _image_name(manager, target, sharing)
    candidates = locator_checks.candidates_for(target, saved, ocr=locator_checks.reads_text(manager), image=image)
    report = locator_checks.measure(
        locator_checks.screen_of(manager, session.driver), target, candidates, looks, body.timeout_s, deadline=deadline,
    )
    return report.as_dict()


async def check_locked(session: Session, body: LocatorCheck, sharing: list[Session]) -> dict[str, Any]:
    async with session.keyword_lock:
        return await asyncio.to_thread(session.on_device, check, session, body, sharing)


def _find_image(engine: ImageInterface | InstanceFallback[ImageInterface], frame: Any, name: str, index: int):
    try:
        return engine.find_element(frame, name, index)
    except ImageMatchNotFound:
        return None
    except RuntimeError as error:
        raise_if_session_dead(error)
        raise OpticsError(
            Code.E0801, message="Image detection failed.",
            hint="Check the image detector configuration and make sure any remote image detection service is reachable.",
        ) from error


def _image_ambiguity(
    engine: ImageInterface | InstanceFallback[ImageInterface], frame: Any, name: str,
    first_bounds: tuple[tuple[int, int], tuple[int, int]],
) -> bool | None:
    detector = engine.active_instance if isinstance(engine, InstanceFallback) else engine
    if detector is None:
        return None
    try:
        second = _find_image(detector, frame, name, 1)
    except OpticsError as error:
        if error.code != Code.E0801:
            raise
        return None
    if not second or not second[0] or second[2] is None:
        return False
    # SIFT returns its best hit for either index, so repeated bounds leave uniqueness unknown.
    return True if second[2] != first_bounds else None


def _image_matches(session: Session, name: str) -> dict[str, Any]:
    manager = session.optics.build(Verifier).strategy_manager
    for strategy in manager.locator_strategies:
        if not isinstance(strategy, ImageDetectionStrategy) or strategy.image_detection is None:
            continue
        frame = screen_of(strategy.element_source)
        engine = strategy.image_detection
        first = _find_image(engine, frame, name, 0)
        if first is None or not first[0] or first[2] is None:
            continue
        bounds = [[int(x), int(y)] for x, y in first[2]]
        ambiguous = _image_ambiguity(engine, frame, name, first[2])
        return {"match": bounds, "ambiguous": ambiguous}
    if not locator_checks.matches_images(manager):
        raise _refused(Code.E0201, "Configure a screenshot source and an image detection engine first.")
    return {"match": None, "ambiguous": False}


def router(find: Callable[[str], Session], sharing: Callable[[Session], list[Session]]) -> APIRouter:
    """The route; ``find`` returns a session a step may run on, or raises the HTTP error for it."""
    routes = APIRouter()

    @routes.post("/v1/sessions/{session_id}/locators", responses={400: {}, 404: {}})
    async def check_locators(session_id: str, body: LocatorCheck) -> dict[str, Any]:
        """Every locator of one element, and what each finds on each look; see ``common/locator_checks.py``."""
        session = find(session_id)
        try:
            return await check_locked(session, body, sharing(session))
        except OpticsError as e:
            raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e

    @routes.post("/v1/sessions/{session_id}/image-locators/{name}", responses={400: {}, 404: {}, 500: {}})
    async def check_image(session_id: str, name: str) -> dict[str, Any]:
        """Check an uploaded template on one frame. ``ambiguous`` is null if uniqueness could not be checked."""
        session = find(session_id)
        async with session.keyword_lock:
            if name not in session.inline_templates:
                raise HTTPException(status_code=404, detail="No uploaded template with that name in this session.")
            try:
                return await asyncio.to_thread(session.on_device, _image_matches, session, name)
            except OpticsError as e:
                raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e

    return routes
