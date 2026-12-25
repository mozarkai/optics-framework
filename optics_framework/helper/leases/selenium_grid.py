"""Selenium Grid 4 lease provider: browser sessions on the nodes of a Grid.

The Grid queues a session that no slot is free for, and a device that waits in that queue fails at the Grid's session
request timeout. So the pool reads the Grid's ``/status`` and lets a device start only when a node that is up has room
for it and a free slot fits it, as the Grid's ``DefaultSlotMatcher`` matches a slot's stereotype to a new session.
"""
import re
from typing import Any, Optional
from urllib.parse import unquote, urlsplit, urlunsplit

from optics_framework.common.config_handler import DeviceEntry, LeaseConfig
from optics_framework.common.logging_config import internal_logger
from optics_framework.helper.leases import Denied, NoMatch, WebDriverProvider, basic_auth

_DENIED = (401, 403)
_MANDATORY = ("platformname", "browsername", "browserversion")
# Extension capabilities the Grid leaves to the node or the browser, and those of an app it relays to Appium.
_EXTENSIONS = ("goog:", "moz:", "ms:", "safari:", "se:")
_RELAYED_APP = ("appium:app", "appium:appPackage", "appium:bundleId")
_NUMBER = re.compile(r"\d+", re.ASCII)

# Selenium's Platform, in its order: the name it prints, the names it also reads, and the family it is of.
_PLATFORMS: dict[str, tuple[str, tuple[str, ...], Optional[str]]] = {
    "WINDOWS": ("windows", ("windows",), None),
    "XP": ("Windows XP", ("Windows Server 2003", "xp", "windows", "winnt", "windows_nt", "windows nt"), "WINDOWS"),
    "VISTA": ("Windows Vista", ("windows vista", "Windows Server 2008"), "WINDOWS"),
    "WIN7": ("Windows 7", ("windows 7", "win7"), "WINDOWS"),
    "WIN8": ("Windows 8", ("Windows Server 2012", "windows 8", "win8"), "WINDOWS"),
    "WIN8_1": ("Windows 8.1", ("windows 8.1", "win8.1"), "WINDOWS"),
    "WIN10": ("Windows 10", ("windows 10", "win10"), "WINDOWS"),
    "WIN11": ("Windows 11", ("windows 11", "win11"), "WINDOWS"),
    "MAC": ("mac", ("mac", "darwin", "macOS", "mac os x", "os x"), None),
    "SNOW_LEOPARD": ("OS X 10.6", ("snow leopard", "os x 10.6", "macos 10.6"), "MAC"),
    "MOUNTAIN_LION": ("OS X 10.8", ("mountain lion", "os x 10.8", "macos 10.8"), "MAC"),
    "MAVERICKS": ("OS X 10.9", ("mavericks", "os x 10.9", "macos 10.9"), "MAC"),
    "YOSEMITE": ("OS X 10.10", ("yosemite", "os x 10.10", "macos 10.10"), "MAC"),
    "EL_CAPITAN": ("OS X 10.11", ("el capitan", "os x 10.11", "macos 10.11"), "MAC"),
    "SIERRA": ("macOS 10.12", ("sierra", "os x 10.12", "macos 10.12"), "MAC"),
    "HIGH_SIERRA": ("macOS 10.13", ("high sierra", "os x 10.13", "macos 10.13"), "MAC"),
    "MOJAVE": ("macOS 10.14", ("mojave", "os x 10.14", "macos 10.14"), "MAC"),
    "CATALINA": ("macOS 10.15", ("catalina", "os x 10.15", "macos 10.15"), "MAC"),
    "BIG_SUR": ("macOS 11.0", ("big sur", "os x 11.0", "macos 11.0"), "MAC"),
    "MONTEREY": ("macOS 12.0", ("monterey", "os x 12.0", "macos 12.0"), "MAC"),
    "VENTURA": ("macOS 13.0", ("ventura", "os x 13.0", "macos 13.0"), "MAC"),
    "SONOMA": ("macOS 14.0", ("sonoma", "os x 14.0", "macos 14.0"), "MAC"),
    "SEQUOIA": ("macOS 15.0", ("sequoia", "os x 15.0", "macos 15.0"), "MAC"),
    "UNIX": ("UNIX", ("solaris", "bsd"), None),
    "LINUX": ("linux", ("linux",), "UNIX"),
    "ANDROID": ("ANDROID", ("android", "dalvik"), None),
    "IOS": ("IOS", ("iOS",), None),
    "ANY": ("any", ("",), None),
}


class SeleniumGrid(WebDriverProvider):
    name = "selenium_grid"
    drivers = ("selenium",)
    # A slot fits some capabilities and not others, so each entry's count of free slots is its own.
    capacity_per_entry = True

    def __init__(self, entry: DeviceEntry, lease: Optional[LeaseConfig]):
        super().__init__(entry, lease)
        # Credentials in the url go in a header, so the hub, which logs and messages name, carries none.
        url = urlsplit(self.hub)
        self._auth = basic_auth(unquote(url.username), unquote(url.password or "")) if url.username else None
        self.hub = urlunsplit(url._replace(netloc=url.netloc.rpartition("@")[2]))
        self.caps: dict[str, Any] = _requested(dict(self.driver.capabilities))
        # Where the Grid lists its nodes: its hub, unless lease.api names another url.
        self.api = ((lease.api if lease else None) or self.hub).rstrip("/")

    def auth(self) -> Optional[str]:
        return self._auth

    def _nodes(self) -> tuple[Optional[list[dict]], Optional[str]]:
        """The Grid's nodes, or None and why they could not be read."""
        status, body = self.http("GET", f"{self.api}/status")
        if status in _DENIED:
            raise Denied(f"The Selenium Grid at {self.hub} turned down " + (
                "the user and password of the driver's url" if self._auth else
                "a request without credentials: put them in the driver's url, as user:password@ before its host")
                + f" (HTTP {status}).")
        value = body.get("value") if isinstance(body, dict) else None
        nodes = value.get("nodes") if isinstance(value, dict) else None
        if isinstance(nodes, list):
            return [node for node in nodes if isinstance(node, dict)], None
        if status == 0:
            return None, "its /status did not answer"
        return None, f"its /status answered HTTP {status}" if status != 200 else "its /status listed no nodes, as Grid 4 does"

    def _fits(self, slot: dict) -> bool:
        stereotype = slot.get("stereotype")
        return isinstance(stereotype, dict) and _matches(stereotype, self.caps)

    def check(self) -> None:
        nodes, why = self._nodes()
        if nodes is None:
            # Without the list, the Grid says whether a slot fits when a device asks for its session.
            internal_logger.warning("The Selenium Grid at %s did not list its nodes (%s); its slots are not checked.", self.hub, why)
            return
        stereotypes = [slot["stereotype"] for node in nodes for slot in _slots(node) if isinstance(slot.get("stereotype"), dict)]
        # A Grid with no node yet, as one that adds nodes on demand, may still serve the entry.
        if nodes and not any(_matches(stereotype, self.caps) for stereotype in stereotypes):
            asked = ", ".join(f"{key} '{self.caps[key]}'" for key in ("browserName", "browserVersion", "platformName")
                              if self.caps.get(key) is not None)
            offered = ", ".join(dict.fromkeys(" ".join(str(stereotype[key]) for key in ("browserName", "browserVersion", "platformName")
                                                       if stereotype.get(key) is not None) for stereotype in stereotypes))
            raise NoMatch(f"The Selenium Grid at {self.hub} has no slot that fits {asked or 'the capabilities'}."
                          + (f" Its slots offer {offered}." if offered else ""))

    def free(self, _active: int, pending: int) -> float:
        nodes, self.unavailable = self._nodes()
        if nodes is None:
            return 0
        # Devices let start that have no session yet take slots the Grid still lists as free.
        return max(0, sum(self._room(node) for node in nodes) - pending)

    def _room(self, node: dict) -> int:
        """How many more sessions that fit the entry the node takes now: free slots that fit, up to its maxSessions."""
        if node.get("availability") != "UP":
            return 0
        slots = _slots(node)
        idle = sum(1 for slot in slots if not slot.get("session") and self._fits(slot))
        most = node.get("maxSessions")
        if type(most) is not int:
            return idle
        return max(0, min(idle, most - sum(1 for slot in slots if slot.get("session"))))


def _requested(capabilities: dict) -> dict:
    """The capabilities the selenium driver's session request carries: its browser's option defaults, such as
    Firefox's acceptInsecureCerts, under the entry's own. A browser it has no options for, or a run without the
    selenium extra, asks for the entry's capabilities as they are, and its session fails at the start."""
    try:
        from optics_framework.engines.drivers.selenium import SeleniumDriver
        return SeleniumDriver.session_capabilities(capabilities)
    except (ImportError, ValueError):
        return capabilities


def _slots(node: dict) -> list[dict]:
    slots = node.get("slots")
    return [slot for slot in slots if isinstance(slot, dict)] if isinstance(slots, list) else []


def _text(value: Any) -> str:
    """A capability as Java's String.valueOf writes it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _equal(offered: Any, asked: Any) -> bool:
    """Java's Objects.equals over JSON values: a whole number is not a decimal or a boolean."""
    return type(offered) is type(asked) and offered == asked


def _same(offered: Any, asked: Any) -> bool:
    """A capability as the Grid compares it: text in any case, anything else equal or not asked."""
    if isinstance(asked, str):
        return _text(offered).lower() == asked.lower()
    return asked is None or _equal(offered, asked)


def _on(value: Any) -> bool:
    return _text(value).lower() == "true"


def _matches(stereotype: dict, caps: dict) -> bool:
    """Whether a slot of this stereotype takes a new session with ``caps``, as the Grid's DefaultSlotMatcher says."""
    if not caps:
        return False
    plain = all(_same(value, caps.get(name)) for name, value in stereotype.items()
                if ":" not in name and name.lower() not in _MANDATORY)
    extensions = all(_same(value, caps[name]) for name, value in stereotype.items()
                     if ":" in name and "options" not in name.lower() and name in caps
                     and not any(prefix in name for prefix in _EXTENSIONS))
    downloads = not _on(caps.get("se:downloadsEnabled")) or _on(stereotype.get("se:downloadsEnabled"))
    bidi = not _on(caps.get("webSocketUrl")) or stereotype.get("se:bidiEnabled") is None or _on(stereotype.get("se:bidiEnabled"))
    platform_version = all(_equal(stereotype.get(name), value) for name, value in caps.items() if "platformVersion" in name)
    return plain and extensions and downloads and bidi and platform_version and _browser_fits(stereotype, caps)


def _browser_fits(stereotype: dict, caps: dict) -> bool:
    relayed = any(_text(caps.get(name)) for name in _RELAYED_APP)
    name, version = _text(caps.get("browserName")), _text(caps.get("browserVersion"))
    named = not name or _text(stereotype.get("browserName")) == name or relayed
    versioned = version in ("", "stable") or _same_version(_text(stereotype.get("browserVersion")), version) or relayed
    asked = _platform(caps.get("platformName"))
    offered = _platform(stereotype.get("platformName"))
    return named and versioned and (asked is None or offered == asked or (offered is not None and _is(offered, asked)))


def _same_version(offered: str, asked: str) -> bool:
    """Whether the Grid's SemanticVersionComparator finds the versions equal: parts the slot leaves out read as 0, and
    parts the request leaves out as the slot's."""
    if not offered:
        return False
    ours, theirs = _parts(offered), _parts(asked)
    for index in range(max(len(ours), len(theirs))):
        part = ours[index] if index < len(ours) else "0"
        other = theirs[index] if index < len(theirs) else part
        number = _NUMBER.fullmatch(part) is not None
        if number != (_NUMBER.fullmatch(other) is not None):
            return False
        if int(part) != int(other) if number else part.lower() != other.lower():
            return False
    return True


def _parts(version: str) -> list[str]:
    """``version`` split at its dots as Java splits it: trailing empty parts dropped."""
    parts = version.split(".")
    while parts and not parts[-1]:
        parts.pop()
    return parts


def _platform(value: Any) -> Optional[str]:
    """The Platform the Grid reads ``value`` as: by the name it prints, then by the names it also reads; None if none."""
    if value is None:
        return None
    name = _text(value).lower()
    return (next((platform for platform, (printed, _, _) in _PLATFORMS.items() if printed.lower() == name), None)
            or next((platform for platform, (_, aliases, _) in _PLATFORMS.items()
                     if name in (alias.lower() for alias in aliases)), None))


def _is(platform: str, other: str) -> bool:
    """Platform.is: a platform is itself, any platform is ANY, and a platform is of its family's family."""
    if platform == "ANY":
        return other == "ANY"
    family = _PLATFORMS[platform][2]
    return platform == other or other == "ANY" or (family is not None and _is(family, other))


PROVIDER = SeleniumGrid
