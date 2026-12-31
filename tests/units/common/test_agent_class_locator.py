"""An agent's check must treat a native class string as the locator it is.

``utils.determine_element_type`` answers "Class" for ``android.*`` and ``xcui*``, so
``AgentSession.check`` has to refuse one in ``absent`` and give one in ``present`` a real
presence look, as it does for the CSS, XPath and image kinds.
"""
import asyncio

import pytest

from optics_framework.common.agent_core import AgentSession, Fail

pytestmark = pytest.mark.white_box

_ROW = {
    "text": "Continue",
    "act": ["tap"],
    "bounds": [0, 0, 10, 10],
    "extra": {"class": "button"},
    "loc": '//*[@text="Continue"]',
}

ANDROID_CLASS = "android.widget.Button"
IOS_CLASS = "XCUIElementTypeButton"


def _session(ran):
    async def read(png=None):
        return [dict(_ROW)]

    async def run(keyword, params):
        ran.append((keyword, dict(params)))
        # assert_presence with fail=False answers a miss as a value, not a raise.
        return False, None

    return AgentSession(read, run, {}, None)


@pytest.mark.parametrize(
    "locator",
    [ANDROID_CLASS, IOS_CLASS, "css=.btn", "//div[@id='cart']", "shot.png"],
    ids=["android class", "ios class", "css", "xpath", "image"],
)
def test_a_locator_in_absent_is_refused_instead_of_read_as_screen_text(locator):
    """A locator is never a visible label, so absent would always be met and the check pass blindly."""
    ran: list[tuple[str, dict]] = []
    session = _session(ran)

    checking = session.check(present=[], absent=[locator], timeout_s=0.1)

    with pytest.raises(Fail) as refused:
        asyncio.run(checking)
    assert refused.value.kind == "invalid_params"
    assert locator in str(refused.value)


@pytest.mark.parametrize(
    "locator",
    [ANDROID_CLASS, IOS_CLASS, "css=.btn", "//div[@id='cart']"],
    ids=["android class", "ios class", "css", "xpath"],
)
def test_a_locator_in_present_gets_a_presence_look(locator):
    ran: list[tuple[str, dict]] = []
    session = _session(ran)

    asyncio.run(session.check(present=[locator], timeout_s=0.1))

    looks = [params["elements"] for keyword, params in ran if keyword == "assert_presence"]
    assert looks == [locator]


def test_a_text_prefixed_absent_is_matched_against_the_label_it_names():
    """present strips text=; absent did not, so absent=["text=Foo"] passed with Foo on screen."""
    ran: list[tuple[str, dict]] = []
    session = _session(ran)

    step = asyncio.run(session.check(present=[], absent=["text=Continue"], timeout_s=0.1))

    assert step.ok is False


def test_plain_screen_text_in_present_is_still_matched_as_text():
    """The fix must not turn ordinary words into locators; "Continue" is on the fake screen."""
    ran: list[tuple[str, dict]] = []
    session = _session(ran)

    step = asyncio.run(session.check(present=["Continue"], timeout_s=0.1))

    assert [keyword for keyword, _ in ran if keyword == "assert_presence"] == []
    assert step.ok


@pytest.mark.parametrize("empty", ["text=", "text= "], ids=["bare prefix", "prefix and a space"])
def test_an_absent_that_is_only_the_text_prefix_is_refused(empty):
    """Stripping text= leaves "", which verify drops, so the check would pass having checked nothing."""
    ran: list[tuple[str, dict]] = []
    session = _session(ran)

    checking = session.check(present=[], absent=[empty], timeout_s=0.1)

    with pytest.raises(Fail) as refused:
        asyncio.run(checking)
    assert refused.value.kind == "invalid_params"
