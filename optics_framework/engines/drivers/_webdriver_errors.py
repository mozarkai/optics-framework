"""The failed replies of a WebDriver hub, read the same way by the Appium and Selenium drivers."""
import json
from contextlib import suppress
from typing import Any

from selenium.common.exceptions import InvalidSessionIdException, WebDriverException
from selenium.webdriver.remote.errorhandler import ErrorHandler

_JSON_WIRE_NO_SUCH_DRIVER = 6
_JSON_WIRE_UNKNOWN_ERROR = 13


def raise_for_failed_reply(response: dict[str, Any]) -> None:
    """Raises for every failed HTTP reply, as Selenium's Java client does, whatever its body.

    Selenium's handler reads a reply's JSON Wire status; one that names no particular error and says the session is
    gone becomes ``InvalidSessionIdException``: BrowserStack's hub answers each command on a session it dropped with
    HTTP 404 and such a body."""
    status = response.get("status")
    # A failed reply carries its HTTP status; a 2xx reply is the parsed body, whose JSON Wire status is under 400.
    if not isinstance(status, int) or status < 400:
        return
    # A body that Selenium's handler cannot read is still a failed reply: it is raised below by its HTTP status.
    with suppress(KeyError, AttributeError, TypeError):
        try:
            ErrorHandler().check_response(response)
        except WebDriverException as error:
            if type(error) is WebDriverException and _names_no_session(response):
                raise InvalidSessionIdException(msg=error.msg, stacktrace=error.stacktrace) from error
            raise
    # Selenium 4.10 cannot read a JSON Wire body whose ``value`` is empty, so the session check is made here too.
    error_class = InvalidSessionIdException if _names_no_session(response) else WebDriverException
    raise error_class(msg=f"The server answered HTTP {status}: {str(response.get('value'))[:300]}")


def _names_no_session(response: dict[str, Any]) -> bool:
    """A JSON Wire reply is for the session it names, so NoSuchDriver (6) or an unnamed error without sessionId has no session."""
    try:
        body = json.loads(response.get("value") or "")
    except (TypeError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    code = body.get("status")
    if code == _JSON_WIRE_NO_SUCH_DRIVER:
        return True
    return code in (None, _JSON_WIRE_UNKNOWN_ERROR) and "sessionId" in body and not body["sessionId"]


class HttpStatusErrorHandler(ErrorHandler):
    """Selenium's handler, which raises a plain ``WebDriverException`` for a JSON Wire reply on a session the hub
    dropped and ``KeyError`` for a failed reply whose JSON body has one key other than ``value``."""

    def check_response(self, response: dict[str, Any]) -> None:
        raise_for_failed_reply(response)
        super().check_response(response)
