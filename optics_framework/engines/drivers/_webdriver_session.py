"""Ownership and lifecycle checks shared by the two portable WebDriver drivers."""

from collections.abc import Callable
from contextlib import nullcontext

from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_liveness import BackendSessionGone
from optics_framework.common.test_context import driver_lease


def open_webdriver(client_type, *args, **kwargs):
    if driver_lease.get() is None:
        return client_type(*args, **kwargs)

    class LeasedWebDriver(client_type):
        def execute(self, *args, **kwargs):
            lease = driver_lease.get()
            with lease.dispatch() if lease else nullcontext():
                return super().execute(*args, **kwargs)

    return LeasedWebDriver(*args, **kwargs)


class WebDriverSession:
    def _probe_backend(self, probe: Callable, message: str) -> None:
        try:
            probe()
        except Exception as exc:
            self.detach()
            if isinstance(exc, OpticsError) and exc.code == Code.E0107:
                raise
            error = BackendSessionGone if isinstance(exc, InvalidSessionIdException) else OpticsError
            raise error(Code.E0102, message=message, cause=exc) from exc

    def terminate_verified(self) -> None:
        # The caller retains the checkpoint on transport failures and detaches this client.
        try:
            self.driver.quit()
        except InvalidSessionIdException:
            pass
