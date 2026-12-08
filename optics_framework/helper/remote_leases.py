"""Process-local admission and release for operator-configured Appium profiles."""
import os
import re
import threading
from functools import lru_cache
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from yaml import YAMLError

from optics_framework.common.config_handler import DeviceEntry, load_project_yaml, resolve_config_file
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import register_config_secret
from optics_framework.common.utils import SESSION_ID_CAPS
from optics_framework.helper.leases import Busy, provider_for
from optics_framework.helper.leases.browserstack import BrowserStack

ENV_PROFILES = "OPTICS_REMOTE_LEASE_PROFILES"
_profiles_lock = threading.Lock()


class _Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: str
    callers: set[str] = Field(min_length=1)
    device: DeviceEntry


class _Profiles(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accounts: dict[str, Annotated[int, Field(strict=True, ge=1)]]
    profiles: dict[str, _Profile]


class _Account:
    def __init__(self, slots: int):
        self.slots = slots
        self.poll = threading.Lock()
        self.lock = threading.Lock()
        self.leases: set[Reservation] = set()

    def reserve(self, provider: BrowserStack) -> "Reservation":
        if not self.poll.acquire(blocking=False):
            raise Busy("Device admission is already in progress for this provider account.", hint="Retry shortly.")
        try:
            with self.lock:
                previous = list(self.leases)
            # Retry one outstanding deletion per admission. Its identity survives a failed DELETE.
            for lease in previous:
                if lease.retry():
                    break
            with self.lock:
                active = len(self.leases)
                pending = sum(lease.pending for lease in self.leases)
                closing = [lease for lease in self.leases if lease.closing]
            if active >= self.slots:
                self._refuse_capacity(closing, "This provider account's Optics device budget is full.")
            provider.check()
            free = provider.free(active, pending)
            if provider.unavailable:
                raise OpticsError(Code.E0102, "BrowserStack did not provide a usable plan observation.")
            if free < 1:
                self._refuse_capacity(closing, "BrowserStack has no device capacity available.")
            lease = Reservation(self, provider)
            with self.lock:
                self.leases.add(lease)
            return lease
        finally:
            self.poll.release()


    @staticmethod
    def _refuse_capacity(closing: list["Reservation"], message: str) -> None:
        if any(lease.unidentified for lease in closing):
            raise OpticsError(Code.E0103, "The provider create outcome is unknown. Reconcile the session before restarting Optics.")
        if closing:
            raise OpticsError(Code.E0103, "Provider cleanup is awaiting confirmation.")
        raise Busy(message, hint="Retry after another session ends.")


class Reservation:
    def __init__(self, account: _Account, provider: BrowserStack):
        self.account = account
        self.provider = provider
        self.backend_id: str | None = None
        self.closing = False
        self._opening = True
        self._attempted = False
        self._refused = False
        self._deleting = threading.Lock()

    @property
    def pending(self) -> bool:
        return self._opening or self.backend_id is None

    @property
    def unidentified(self) -> bool:
        with self.account.lock:
            return not self._opening and self.backend_id is None and self._attempted and not self._refused

    def creating(self) -> None:
        with self.account.lock:
            if self.closing or self._attempted:
                raise OpticsError(Code.E0106, "Start a new Optics lease to open another provider session.")
            self._attempted = True

    def opened(self, backend_id: str) -> None:
        with self.account.lock:
            self.backend_id = backend_id

    def refused(self) -> None:
        with self.account.lock:
            self._refused = True

    def finish_open(self) -> None:
        with self.account.lock:
            self._opening = False
            closing = self.closing
        if closing:
            self.retry()

    def close(self) -> bool:
        with self.account.lock:
            ready = not self.closing and not self._opening
            self.closing = True
        if ready:
            self.retry()
        return self.outstanding()

    def retry(self) -> bool:
        if not self._deleting.acquire(blocking=False):
            return False
        try:
            with self.account.lock:
                if not self.closing or self._opening or self not in self.account.leases:
                    return False
                backend_id = self.backend_id
                uncertain = self._attempted and not self._refused
            # An unanswered create can still allocate a device. Keep its slot quarantined without an ID.
            if (backend_id and self.provider.release(backend_id)) or (backend_id is None and not uncertain):
                with self.account.lock:
                    self.account.leases.remove(self)
            return bool(backend_id)
        finally:
            self._deleting.release()

    def outstanding(self) -> bool:
        with self.account.lock:
            return self in self.account.leases


class RemoteProfile:
    def __init__(self, profile: _Profile, account: _Account):
        device = profile.device
        provider = provider_for(device) if device.lease and device.lease.provider == "browserstack" else None
        if not isinstance(provider, BrowserStack) or device.lease.count != 1:
            raise ValueError("Expected one BrowserStack Appium device")
        if not provider.auth() or any(key in provider.caps for key in SESSION_ID_CAPS):
            raise ValueError("Expected credentials and a new provider session")
        if any(parts.username or parts.password or parts.query or parts.fragment
               for parts in map(urlsplit, (provider.hub, provider.api))):
            raise ValueError("Expected provider URLs without embedded credentials, query or fragment")
        register_config_secret("authorization", provider.auth())
        register_config_secret("accessKey", str(provider.options["accessKey"]))
        for name in ("deviceName", "osVersion"):
            if name in provider.options:
                re.compile(str(provider.options[name]))
        self.device, self.provider, self.account, self.callers = device, provider, account, profile.callers

    def entry(self, identifier: str, run: str, values: dict[str, str]) -> dict[str, Any]:
        entry = self.device.model_dump(exclude={"lease"}, exclude_none=True)
        driver = self.provider.driver.model_copy(update={"capabilities": self.provider.grant(identifier, run)})
        entry["driver_sources"] = [{"appium": driver}]
        entry["values"].update(values)
        return entry

    def reserve(self) -> Reservation:
        return self.account.reserve(self.provider)


@lru_cache(maxsize=1)
def _load(path: str) -> dict[str, RemoteProfile]:
    if not path:
        return {}
    try:
        document = load_project_yaml(path)
        config = _Profiles.model_validate(resolve_config_file(document))
        accounts = {name: _Account(slots) for name, slots in config.accounts.items()}
        profiles = {name: RemoteProfile(profile, accounts[profile.account]) for name, profile in config.profiles.items()}
        by_identity = {}
        for profile in profiles.values():
            if by_identity.setdefault(profile.provider.account(), profile.account) is not profile.account:
                raise ValueError("Profiles with the same provider identity need the same account budget")
        return profiles
    except (OpticsError, OSError, ValueError, KeyError, TypeError, AttributeError, YAMLError, re.error):
        raise OpticsError(Code.E0501, f"Invalid operator device lease configuration in {ENV_PROFILES}.") from None


def profile_for(name: str, caller: str | None) -> RemoteProfile | None:
    if caller is None:
        return None
    with _profiles_lock:
        profile = _load(os.getenv(ENV_PROFILES, "")).get(name)
    return profile if profile and caller in profile.callers else None


def retry_pending_releases() -> None:
    with _profiles_lock:
        try:
            profiles = _load(os.getenv(ENV_PROFILES, "")) if _load.cache_info().currsize else {}
        except OpticsError:
            return
    for account in {profile.account for profile in profiles.values()}:
        with account.lock:
            leases = list(account.leases)
        for lease in leases:
            lease.retry()
