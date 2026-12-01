"""Lookups a platform runs itself, written ``<name>=<query>`` (``uiautomator=new UiSelector().text("OK")``).

An element source offers one by naming it in ``ElementSourceInterface.NATIVE_LOOKUPS``. Defining the
source's class registers the name here, so ``utils.determine_element_type`` reads the locator as
``"Native"`` and ``NativeLookupStrategy`` hands it to that source. The core never lists the names.
"""
import re
from collections.abc import Iterable

# Prefixes the core reads itself; a source cannot take them over.
_CORE = frozenset({"css", "xpath", "text", "text_only", "id"})
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_names: set[str] = set()


def register(names: Iterable[str]) -> None:
    """Make each of ``names`` a lookup prefix; a name is lower-case letters, digits and ``_``."""
    for name in names:
        if not _NAME.fullmatch(name) or name in _CORE:
            raise ValueError(f"{name!r} cannot name a native lookup: use lower-case letters, digits and _, not {sorted(_CORE)}.")
        _names.add(name)


def registered() -> frozenset[str]:
    return frozenset(_names)


def split(element: str) -> tuple[str, str] | None:
    """``(name, query)`` when ``element`` starts with a registered lookup's ``name=``, else None."""
    head, sep, query = element.strip().partition("=")
    name = head.lower()
    return (name, query.strip()) if sep and name in _names else None
