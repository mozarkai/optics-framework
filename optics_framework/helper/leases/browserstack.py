"""BrowserStack App Automate: each leased device is a session that BrowserStack allocates from the entry's selector.

The entry's own ``bstack:options`` hold what BrowserStack documents there: ``deviceName`` and ``osVersion`` (a regex,
"the first available device that matches"), ``userName`` and ``accessKey``. The plan's parallel sessions are counted
across the account, so ``free`` reads ``plan.json`` and leaves what other runs use. A session asked for past the plan
waits in BrowserStack's queue with no answer for up to 15 minutes, and the hub turns away a selector that matches no
device or a full queue with HTTP 200 and no session, so the pool asks only for a free device and checks the selector
against the device list before any session starts.
"""
import copy
import re
from typing import Any, Optional

from optics_framework.common.config_handler import DeviceEntry, LeaseConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.utils import promote_appium_options, session_to_attach
from optics_framework.helper.leases import Denied, NoMatch, WebDriverProvider, basic_auth

API = "https://api-cloud.browserstack.com/app-automate"
_OPTIONS = "bstack:options"
_DENIED = (401, 403)


class BrowserStack(WebDriverProvider):
    name = "browserstack"
    ramp_s = 2.0
    # App Automate's plan.json counts app sessions; a browser session counts against Automate's plan instead.
    drivers = ("appium",)

    def __init__(self, entry: DeviceEntry, lease: Optional[LeaseConfig]):
        super().__init__(entry, lease)
        self.caps = promote_appium_options(self.driver.capabilities)
        raw_options = self.caps.get(_OPTIONS)
        if raw_options is not None and not isinstance(raw_options, dict):
            raise OpticsError(Code.E0501, message=f"{_OPTIONS} must be a mapping, not {type(raw_options).__name__}.")
        self.options: dict[str, Any] = dict(raw_options or {})
        self.api = ((lease.api if lease else None) or API).rstrip("/")

    def auth(self) -> Optional[str]:
        user, key = self.options.get("userName"), self.options.get("accessKey")
        return basic_auth(str(user), str(key)) if user and key else None

    def account(self) -> object:
        return (self.name, self.api, self.options.get("userName"))

    def _selector(self) -> tuple[str, Any, Any]:
        platform = str(self.caps.get("platformName") or self.caps.get("appium:platformName") or "").lower()
        name = self.options.get("deviceName") or self.caps.get("appium:deviceName") or self.caps.get("deviceName")
        version = self.options.get("osVersion") or self.caps.get("appium:platformVersion") or self.caps.get("platformVersion")
        return platform, name, version

    def check(self) -> None:
        if session_to_attach(self.caps):
            raise NoMatch("A BrowserStack lease creates a new session. Remove the existing session ID from its capabilities.")
        if self.auth() is None:
            raise Denied(f"The {_OPTIONS} of the entry set no userName and accessKey, which BrowserStack needs.")
        status, devices = self.http("GET", f"{self.api}/devices.json")
        if status in _DENIED:
            raise Denied(f"BrowserStack turned the entry's userName and accessKey down (HTTP {status}).")
        if status != 200 or not isinstance(devices, list):
            # The list is only a check: without it, the hub says whether the selector matches when a device starts.
            internal_logger.warning("BrowserStack's device list did not come (HTTP %s); the selector is not checked.", status)
            return
        platform, name, version = self._selector()
        try:
            matches = any(_matches(device, platform, name, version) for device in devices)
        except re.error:
            return
        if not matches:
            raise NoMatch(f"BrowserStack lists no {platform or 'device'} that matches deviceName '{name or ''}'"
                          + (f" and osVersion '{version}'" if version else "") + ".")

    def free(self, active: int, pending: int) -> float:
        status, plan = self.http("GET", f"{self.api}/plan.json")
        if status in _DENIED:
            raise Denied(f"BrowserStack turned the entry's userName and accessKey down (HTTP {status}).")
        if status != 200 or not isinstance(plan, dict):
            self.unavailable = f"its plan.json answered HTTP {status}" if status else "its plan.json did not answer"
            return 0
        limits = [limit for key in ("parallel_sessions_max_allowed", "team_parallel_sessions_max_allowed")
                  if _count(limit := plan.get(key))]
        running, queued = plan.get("parallel_sessions_running"), plan.get("queued_sessions")
        missing = [what for what, ok in (("a session limit", limits), ("a count of running sessions", _count(running)),
                                         ("a count of queued sessions", _count(queued))) if not ok]
        if missing:
            # A plan read that cannot be used is not a full plan: the device was not refused for capacity.
            self.unavailable = f"its plan.json gave no {' or '.join(missing)}"
            return 0
        self.unavailable = None
        allowed = min(limits)
        if queued:
            # Someone's session waits in BrowserStack's queue: a free device is theirs first.
            return 0
        # The plan snapshot can already include pending sessions. Count them conservatively while they start.
        return max(0, allowed - max(running + pending, active))

    def grant(self, device: str, run: str) -> dict[str, Any]:
        caps = copy.deepcopy(self.caps)
        caps[_OPTIONS] = {"buildName": run, **self.options, "sessionName": device}
        return caps

    def describe(self, session_id: str) -> Optional[str]:
        status, body = self.http("GET", f"{self.api}/sessions/{session_id}.json")
        session = body.get("automation_session") if status == 200 and isinstance(body, dict) else None
        if not isinstance(session, dict):
            return None
        phone = " ".join(str(session[key]) for key in ("device", "os", "os_version") if session.get(key))
        return f"{phone}, BrowserStack session {session_id}" if phone else None


def _matches(device: Any, platform: str, name: Any, version: Any) -> bool:
    return (isinstance(device, dict)
            and (not platform or str(device.get("os", "")).lower() == platform)
            and (not name or re.search(str(name), str(device.get("device", "")), re.IGNORECASE) is not None)
            and (not version or re.search(str(version), str(device.get("os_version", ""))) is not None))


def _count(value: Any) -> bool:
    """A count plan.json gives: a whole number, not negative (JSON booleans are not counts)."""
    return type(value) is int and value >= 0


PROVIDER = BrowserStack
