"""Where the devices of a pool run come from: an entry of the devices block names one device, or leases its devices
from a provider, such as a device cloud, that grants each one a session on its WebDriver hub.

A provider is a module of this package named as ``lease.provider`` says, with a ``PROVIDER`` class. The pool asks it,
from its own process, whether the entry can be served at all (``check``), how many devices may start now (``free``),
the capabilities of each device it starts (``grant``), and to end a session a device's process left open (``release``).
A provider's refusal is an ``OpticsError`` with its own code, so the pool tells a full plan from a selector that
matches nothing, or credentials the provider turned down.
"""
import base64
import importlib
import math
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import requests

from optics_framework.common.config_handler import DependencyConfig, DeviceEntry, LeaseConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

_HTTP_TIMEOUT_S = 20.0


class Busy(OpticsError):
    """The provider has no device free now; one may come free."""

    def __init__(self, message: str, *, hint: Optional[str] = None):
        super().__init__(Code.E0107, message=message, hint=hint)


class NoMatch(OpticsError):
    """The provider has no device that the entry asks for, so no wait helps."""

    def __init__(self, message: str):
        super().__init__(Code.E0108, message=message)


class Denied(OpticsError):
    """The provider turned the credentials down."""

    def __init__(self, message: str):
        super().__init__(Code.E0102, message=message)


class Provider:
    """The devices of one entry. The base serves an entry that names its device: one, always free, as it is."""

    name = "static"
    # Devices of a provider that keeps its own count of sessions start one at a time, this far apart, so each start
    # shows in that count before the next is asked for.
    ramp_s = 0.0

    def __init__(self, entry: DeviceEntry, lease: Optional[LeaseConfig]):
        self.entry, self.lease = entry, lease
        # Why the last count of free devices could not be read, as a plan API that failed; None once one is read.
        self.unavailable: Optional[str] = None

    def account(self) -> object:
        """What the provider counts its devices against: entries of one account share its plan and start in turn."""
        return self

    def check(self) -> None:
        """Refuse an entry no wait can serve; a provider that cannot tell lets the devices start."""

    def free(self, _active: int, _pending: int) -> float:
        """How many more devices may start. Of the active workers, pending workers have yet to report a session."""
        return math.inf

    def grant(self, _device: str, _run: str) -> Optional[dict[str, Any]]:
        """The capabilities ``device`` connects with in the run ``run``; None keeps the entry's own."""
        return None

    def release(self, _session_id: str) -> bool:
        """Confirm the session has ended."""
        return True

    def describe(self, _session_id: str) -> Optional[str]:
        """What the provider gave for a session, such as the model and system of the phone."""
        return None


class WebDriverProvider(Provider):
    """A provider whose lease is a session on its WebDriver hub: ending the session releases the device."""

    def __init__(self, entry: DeviceEntry, lease: Optional[LeaseConfig]):
        super().__init__(entry, lease)
        driver = entry.leased_driver()
        if driver is None or driver.url is None:
            raise OpticsError(Code.E0104, message="A leased device needs an enabled appium driver with the url of the provider's hub.")
        self.driver: DependencyConfig = driver
        self.hub: str = driver.url.rstrip("/")

    def auth(self) -> Optional[str]:
        """The Authorization header the provider's hub and API take."""
        return None

    def account(self) -> object:
        return (self.name, self.hub, self.auth())

    def release(self, session_id: str) -> bool:
        url = f"{self.hub}/session/{quote(session_id, safe='')}"
        status, body = self.http("DELETE", url)
        if status == 0 or status >= 500:
            status, body = self.http("DELETE", url)
        value = body.get("value") if isinstance(body, dict) else None
        if isinstance(value, dict) and value.get("error") == "invalid session id":
            return True
        if isinstance(body, dict):
            wire_status = body.get("status")
            if wire_status == 6 or (status == 404 and wire_status == 13 and body.get("sessionId") == ""):
                return True
            if 200 <= status < 300 and wire_status in (0, None) and "value" in body:
                return not (isinstance(value, dict) and value.get("error"))
        if status == 204:
            return True
        internal_logger.warning("Could not confirm WebDriver lease release (HTTP %s).", status)
        return False

    def http(self, method: str, url: str, body: Optional[dict] = None) -> tuple[int, Any]:
        """``method`` on ``url``: the status and the parsed JSON body, or the text when it is not JSON. A provider
        that cannot be reached is status 0."""
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise OpticsError(Code.E0501, message=f"Provider URL must be http:// or https://, got '{url}'.")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if (auth := self.auth()) is not None:
            headers["Authorization"] = auth
        try:
            reply = requests.request(method, url, json=body, headers=headers, timeout=_HTTP_TIMEOUT_S, allow_redirects=False)
        except requests.RequestException:
            internal_logger.warning("Provider request did not answer (%s).", method)
            return 0, None
        try:
            return reply.status_code, reply.json()
        except ValueError:
            return reply.status_code, reply.text


def basic_auth(user: str, key: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{key}".encode()).decode()


def provider_for(entry: DeviceEntry) -> Provider:
    """The provider of an entry: its lease's, or the base for an entry that names its device."""
    if entry.lease is None:
        return Provider(entry, None)
    try:
        module = importlib.import_module(f"{__name__}.{entry.lease.provider}")
    except ModuleNotFoundError as error:
        if error.name != f"{__name__}.{entry.lease.provider}":
            raise
        raise OpticsError(Code.E0503, message=f"lease.provider '{entry.lease.provider}' is not a provider Optics has.") from error
    return module.PROVIDER(entry, entry.lease)
