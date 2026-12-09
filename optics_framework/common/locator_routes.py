"""``POST /v1/sessions/{id}/locators``: thin FastAPI adapter over ``common/locator_service.py``."""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException

from optics_framework.common.error import OpticsError
from optics_framework.common.locator_service import (
    DEFAULT_LOOKS,
    LocatorCheck,
    LookSpec,
    check,
    check_locked,
)
from optics_framework.common.session_manager import Session

__all__ = [
    "DEFAULT_LOOKS",
    "LookSpec",
    "LocatorCheck",
    "check",
    "check_locked",
    "router",
]


def router(
    find: Callable[[str], Session], sharing: Callable[[Session], list[Session]]
) -> APIRouter:
    """The route; ``find`` returns a session a step may run on, or raises the HTTP error for it."""
    routes = APIRouter()

    @routes.post("/v1/sessions/{session_id}/locators", responses={400: {}, 404: {}})
    async def check_locators(session_id: str, body: LocatorCheck) -> dict[str, Any]:
        """Every locator of one element, and what each finds on each look; see ``common/locator_checks.py``."""
        session = find(session_id)
        try:
            return await check_locked(session, body, sharing(session))
        except OpticsError as e:
            raise HTTPException(
                status_code=e.status_code, detail=e.to_payload(include_status=True)
            ) from e

    return routes
