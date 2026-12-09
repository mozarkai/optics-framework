"""FastAPI-free locator durability checking service shared by HTTP, MCP, SDK, Robot, and ``optics live``."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from optics_framework.api import Verifier
from optics_framework.common import locator_checks
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import (
    SENSITIVE_PREFIX,
    is_secret_name,
    use_secrets,
)
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.session_manager import Session

DEFAULT_LOOKS: list[str | dict[str, Any]] = [locator_checks.REREAD, "scroll"]
_Dim = Annotated[int, Field(ge=1, le=7680)]


class LookSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    size: tuple[_Dim, _Dim] | None = Field(
        None, description="Width and height in CSS pixels, for a viewport look."
    )


class LocatorCheck(BaseModel):
    """One of ``at``, ``locator`` or ``element`` picks the element; no typed value and no file path is taken."""

    model_config = ConfigDict(extra="forbid")
    at: tuple[float, float] | None = Field(
        None, description="A point in window coordinates, as element bounds are."
    )
    locator: str | None = Field(None, description="A locator of the element.")
    element: str | None = Field(
        None,
        description="A session element name; its saved locators are measured in order.",
    )
    looks: list[str | LookSpec] = Field(
        default_factory=lambda: list(DEFAULT_LOOKS),
        max_length=16,
        description="reread, scroll, viewport ({name, size}), color_scheme or reload (reload loses what the page held).",
    )
    # 4 looks of a 5,000-node page took 10.9-11.3 s in Chrome; 30 s leaves that page room on a slower machine.
    timeout_s: float = Field(
        30,
        gt=0,
        le=600,
        description=(
            "Checked before each read, so one read may end after it; what is left is not_checked."
        ),
    )
    secret: bool = Field(
        False,
        description=(
            "Treat the target as a secret field: withhold its label and drop text, OCR and image candidates."
        ),
    )

    @model_validator(mode="after")
    def _one_pick(self) -> LocatorCheck:
        picked = [
            name
            for name in ("at", "locator", "element")
            if getattr(self, name) is not None
        ]
        if len(picked) != 1:
            raise ValueError("Give exactly one of at, locator or element.")
        self.planned()
        return self

    def planned(self) -> list[locator_checks.Look]:
        return locator_checks.looks_from(
            [
                look if isinstance(look, str) else look.model_dump()
                for look in self.looks
            ]
        )


def _parse_at(
    at: tuple[float, float] | list[float] | str,
) -> tuple[float, float] | list[float]:
    if not isinstance(at, str):
        return at
    parts = [part.strip() for part in at.split(",")]
    if len(parts) != 2:
        raise _refused(
            Code.E0403,
            f"Expected 'at' as two comma-separated coordinates 'x,y', got {at!r}.",
        )
    try:
        return (float(parts[0]), float(parts[1]))
    except ValueError as exc:
        raise _refused(
            Code.E0403,
            f"Coordinates in 'at' must be numbers, got {at!r}.",
        ) from exc


def build_request(
    *,
    at: tuple[float, float] | list[float] | str | None = None,
    locator: str | None = None,
    element: str | None = None,
    looks: list[str | dict[str, Any] | LookSpec] | str | None = None,
    timeout_s: float | str = 30.0,
    secret: bool = False,
) -> LocatorCheck:
    """Validate and normalize inputs from non-HTTP callers into a :class:`LocatorCheck`."""
    payload: dict[str, Any] = {
        "timeout_s": timeout_s,
        "secret": secret,
    }
    if at is not None:
        payload["at"] = _parse_at(at)
    if locator is not None:
        payload["locator"] = locator
    if element is not None:
        payload["element"] = element
    if looks is not None:
        payload["looks"] = (
            [item.strip() for item in looks.split(",") if item.strip()]
            if isinstance(looks, str)
            else list(looks)
        )
    try:
        return LocatorCheck.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise _refused(Code.E0403, first.get("msg", str(exc))) from exc


def sharing_sessions(session: Session) -> list[Session]:
    """Sessions that share templates and elements with ``session`` (the session group and its devices)."""
    group = getattr(session, "group", session)
    devices = getattr(group, "devices", None) or {}
    return [group, *devices.values()]


def _refused(code: Code, message: str) -> OpticsError:
    return OpticsError(code, message=message)


def _saved(session: Session, name: str) -> list[str]:
    saved = [str(v) for v in session.elements.get_element(name) or []]
    if not saved:
        raise _refused(Code.E0403, f"The session has no element named '{name}'.")
    return saved


def _is_secret_target(
    session: Session,
    element_name: str | None,
    saved: list[str],
    target: locator_checks.Target,
) -> bool:
    if is_secret_name(element_name):
        return True
    secrets = session.elements.secrets
    if target.label and target.label in secrets:
        return True
    return any(
        val in secrets or val.removeprefix(SENSITIVE_PREFIX) in secrets for val in saved
    )


def _target(
    manager: Any,
    rows: list[dict],
    body: LocatorCheck,
    saved: list[str],
    *,
    session: Session | None = None,
) -> locator_checks.Target:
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
    force_secret = body.secret or (
        session is not None and _is_secret_target(session, body.element, saved, target)
    )
    if force_secret and not target.secret:
        target = locator_checks.Target(
            target.row, target.box, locator_checks.REDACTED, target.cls, True
        )
    return target


def _image_name(
    manager: Any, target: locator_checks.Target, sharing: list[Session]
) -> str | None:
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


def check(
    session: Session,
    body: LocatorCheck,
    sharing: list[Session] | None = None,
) -> dict[str, Any]:
    """The report for ``body`` on ``session``'s screen; run it on the session's device, under its keyword lock."""
    if session.driver is None:
        raise _refused(
            Code.E0501,
            "Locator checks need an enabled driver in config.yaml's driver_sources.",
        )
    deadline = time.perf_counter() + body.timeout_s
    use_secrets(session.elements.secrets)
    looks = body.planned()
    manager = session.optics.build(Verifier).strategy_manager
    saved = _saved(session, body.element) if body.element else []
    target = _target(
        manager,
        manager.get_interactive_elements(),
        body,
        saved,
        session=session,
    )
    shared = sharing if sharing is not None else sharing_sessions(session)
    image = _image_name(manager, target, shared)
    candidates = locator_checks.candidates_for(
        target,
        saved,
        ocr=locator_checks.reads_text(manager),
        image=image,
    )
    report = locator_checks.measure(
        locator_checks.screen_of(manager, session.driver),
        target,
        candidates,
        looks,
        body.timeout_s,
        deadline=deadline,
    )
    return report.as_dict()


async def check_locked(
    session: Session,
    body: LocatorCheck,
    sharing: list[Session] | None = None,
) -> dict[str, Any]:
    """Run :func:`check` on ``session``'s device thread while holding its keyword lock."""
    async with session.keyword_lock:
        return await asyncio.to_thread(session.on_device, check, session, body, sharing)


def format_report(report: dict[str, Any]) -> str:
    """Render a locator check report dictionary as a concise, readable summary table."""
    target = report.get("target") or {}
    label = target.get("label") or "<unlabelled>"
    cls = target.get("cls") or ""
    header = f"Target: {label}" + (f" ({cls})" if cls else "")
    looks = report.get("looks") or []
    look_names = [
        look.get("name", str(look)) if isinstance(look, dict) else str(look)
        for look in looks
    ]
    lines = [header, f"Looks ({len(look_names)}): {', '.join(look_names)}", ""]

    candidates = report.get("candidates") or []
    order = report.get("order") or list(range(len(candidates)))
    if not candidates:
        lines.append("  No candidate locators found.")
        return "\n".join(lines)

    for rank, idx in enumerate(order, start=1):
        cand = candidates[idx]
        survived = cand.get("survived", 0)
        total = len(look_names)
        kind = cand.get("kind", "")
        locator = cand.get("locator", "")
        counts = [
            "?" if r.get("count") is None else str(r.get("count"))
            for r in (cand.get("results") or [])
        ]
        found = [str(r.get("found", "")) for r in (cand.get("results") or [])]
        lines.append(f"  {rank}. [{survived}/{total}] ({kind}) {locator}")
        lines.append(f"       found={','.join(found)}  counts={','.join(counts)}")
    return "\n".join(lines)
