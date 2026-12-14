"""What a Playwright command reports when the browser dies, in each shape the transport's error takes.

The case's status follows ``is_dead_session_error``: a message any loaded driver recognises as a lost
session makes the case an ERROR, so the pool marks its device lost and errs the remaining cases; an
in-page failure (an aborted navigation, a timeout) keeps the case a FAIL.
"""

import pytest
from playwright.sync_api import Error as PlaywrightError

from optics_framework.common.session_liveness import is_dead_session_error
from optics_framework.engines.drivers.playwright import Playwright

DEAD_MESSAGES = {
    "browser closed": "Browser has been closed",
    "target closed": "Target closed",
    "target crashed": "Target crashed.",
    # The transport's read pipe dies when the browser's process is killed under a command in flight
    # (playwright's _impl/transport.py); no target names itself in that error.
    "connection closed": "Connection closed",
}
ALIVE_MESSAGES = {
    "aborted navigation": "net::ERR_ABORTED at https://example.invalid/",
    "action timeout": "Timeout 30000ms exceeded.",
    "strict mode": "strict mode violation: locator resolved to 2 elements",
}


@pytest.mark.white_box
@pytest.mark.parametrize("message", list(DEAD_MESSAGES.values()), ids=list(DEAD_MESSAGES))
def test_a_message_that_names_no_alive_target_is_a_dead_session(message):
    exc = PlaywrightError(message)
    assert Playwright.is_dead_session_error(exc)
    # The generic predicate (every loaded driver) must agree: the case ends up an ERROR, not a FAIL.
    assert is_dead_session_error(exc)


@pytest.mark.white_box
@pytest.mark.parametrize("message", list(ALIVE_MESSAGES.values()), ids=list(ALIVE_MESSAGES))
def test_an_in_page_failure_is_not_a_dead_session(message):
    assert not Playwright.is_dead_session_error(PlaywrightError(message))
