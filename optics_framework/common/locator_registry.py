"""Platform locator strategies a driver registers into the locate chain.

The built-in chain (XPath, then text, then OCR, then image) stays in
``StrategyFactory``. A driver publishes an extra locator by calling
:func:`register_locator_strategy` when it is imported. ``StrategyFactory``
merges those in by priority, and ``determine_element_type`` reports the
registered type so the generic strategies leave the string alone.

A driver does not edit ``StrategyManager`` or ``StrategyFactory._registry``.
It registers a locator and teaches its element source to run that string:

.. code-block:: python

    def _matches(element: str) -> bool:
        return isinstance(element, str) and element.strip().lower().startswith("native:")

    def _accepts(source: object) -> bool:
        return getattr(source, "RUNS_NATIVE", False) is True

    register_locator_strategy(
        name="example-native", element_type="Native", priority=0,
        matches=_matches, accepts=_accepts,
    )

``priority`` is the chain order. Lower runs first. The built-ins are XPath 1,
text and CSS 2, OCR 3, and image 4, so 0 is tried before them when the
locator's type is this one. ``matches`` recognizes the string. ``accepts`` is
true only for element sources that can execute it. The source's ``locate``
performs the lookup; the registered strategy delegates to it.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LocatorRegistration:
    """One platform locator a driver has published."""

    name: str
    element_type: str
    priority: int
    matches: Callable[[str], bool]
    accepts: Callable[[Any], bool]


_registrations: list[LocatorRegistration] = []


def register_locator_strategy(
    *,
    name: str,
    element_type: str,
    priority: int,
    matches: Callable[[str], bool],
    accepts: Callable[[Any], bool],
) -> None:
    """Publish ``name``, or replace the locator already published under that name.

    Replacing keeps a driver that is imported twice from appearing in the chain
    twice. The chain built for a session reads the registrations at that moment,
    so a locator registered after a ``StrategyManager`` exists joins the next one.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a locator strategy needs a name")
    if not isinstance(element_type, str) or not element_type.strip():
        raise ValueError("a locator strategy needs an element type")
    if not callable(matches) or not callable(accepts):
        raise TypeError("matches and accepts must be callable")
    registration = LocatorRegistration(name.strip(), element_type.strip(), priority, matches, accepts)
    for index, existing in enumerate(_registrations):
        if existing.name == registration.name:
            _registrations[index] = registration
            return
    _registrations.append(registration)


def unregister_locator_strategy(name: str) -> None:
    """Drop the locator published as ``name``. Unknown names are left as they are."""
    _registrations[:] = [item for item in _registrations if item.name != name]


def registered_locator_strategies() -> tuple[LocatorRegistration, ...]:
    """The locators drivers have published, in registration order."""
    return tuple(_registrations)


def registered_element_type(element: str) -> str | None:
    """The element type of the first published locator that recognizes ``element``."""
    for registration in _registrations:
        if registration.matches(element):
            return registration.element_type
    return None
