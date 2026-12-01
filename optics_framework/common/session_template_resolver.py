from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from optics_framework.common.session_manager import Session


class SessionTemplateResolver:
    """Resolves template names to filesystem paths using request overrides, session uploads, and project templates."""

    def __init__(self, session: Session):
        self._session = session

    def get_template_path(self, name: str) -> Optional[str]:
        overrides = getattr(self._session, "request_template_overrides", None) or {}
        if (path := overrides.get(name)) is not None:
            return path
        inline = getattr(self._session, "inline_templates", None) or {}
        if (path := inline.get(name)) is not None:
            return path
        if self._session.templates is not None:
            return self._session.templates.get_template_path(name)
        return None
