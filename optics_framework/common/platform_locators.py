"""Locators a platform knows best, such as predicate strings and class chains on Android and iOS.

Each lookup is a prefix (``predicate=``) and, for each platform that answers it, the query its client sends
there (``-android predicate string`` on Android, ``-ios predicate string`` on iOS). ``determine_element_type``
calls such a locator ``"Native"`` and ``PlatformLocatorStrategy`` tries it, so a driver adds a lookup with
``register`` when it is imported, without changes to the core.

A locator for another platform is not an error: the element source reports it as not found, so an element
that lists ``uiautomator=...`` and then ``predicate=...`` runs on both an Android and an iOS build.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional

NATIVE = "Native"
ANDROID = "android"
IOS = "ios"


@dataclass(frozen=True)
class PlatformLocator:
    """``prefix`` in a locator, the query each platform sends for it, and the locator that replaces it, if any."""

    prefix: str
    lookups: tuple[tuple[str, str], ...]
    replacement: Optional[str] = None

    @property
    def platforms(self) -> frozenset[str]:
        return frozenset(platform for platform, _ in self.lookups)

    def by_on(self, platform: Optional[str]) -> Optional[str]:
        """The query ``platform`` sends for this locator, or None when it does not answer it."""
        return dict(self.lookups).get(platform.lower()) if platform else None

    @property
    def deprecation(self) -> Optional[str]:
        return f"'{self.prefix}' is deprecated; use '{self.replacement}' instead." if self.replacement else None


_REGISTRY: dict[str, PlatformLocator] = {}


def register(prefix: str, lookups: Mapping[str, str], replacement: Optional[str] = None) -> PlatformLocator:
    """Offer ``prefix`` as a locator that each platform in ``lookups`` answers with its own query.

    Registering a prefix again with the same lookups changes nothing; with other lookups it is refused.
    """
    key = prefix.strip().lower()
    if not key.endswith("="):
        raise ValueError(f"A platform locator prefix ends with '=', like 'predicate=', not {prefix!r}.")
    if not lookups:
        raise ValueError(f"{key!r} names no platform that answers it.")
    locator = PlatformLocator(key, tuple(sorted((p.lower(), by) for p, by in lookups.items())), replacement)
    known = _REGISTRY.get(key)
    if known is not None and known != locator:
        raise ValueError(f"{key!r} is already registered for {sorted(known.platforms)}.")
    _REGISTRY[key] = locator
    return locator


def find(element: str) -> Optional[tuple[PlatformLocator, str]]:
    """The registered lookup ``element`` names and its query, or None when it names none."""
    stripped = element.strip()
    lowered = stripped.lower()
    for prefix, locator in _REGISTRY.items():
        if lowered.startswith(prefix):
            return locator, stripped[len(prefix):].strip()
    return None


def is_native(element: str) -> bool:
    return find(element) is not None


# Appium's lookups, by their strategy names on the wire: plain strings, so reading them needs no appium extra.
register("predicate=", {ANDROID: "-android predicate string", IOS: "-ios predicate string"})
register("classchain=", {ANDROID: "-android class chain", IOS: "-ios class chain"})
register("uiautomator=", {ANDROID: "-android uiautomator"}, replacement="predicate=")
