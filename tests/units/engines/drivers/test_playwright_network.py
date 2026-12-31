"""Set Network error boundaries in a Playwright session (happy-path offline/online lives in test_playwright_journey.py)."""
import asyncio
from types import SimpleNamespace

from pyee.asyncio import AsyncIOEventEmitter
import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

pytestmark = pytest.mark.white_box


class Context:
    """A browser context whose ``set_offline`` raises ``refusal``."""

    def __init__(self, refusal):
        self.refusal = refusal

    async def set_offline(self, offline):
        raise self.refusal


def session(context=None):
    driver = Playwright({"capabilities": {"browser": "chromium", "action_timeout_ms": 400}})
    driver._context = context
    return driver


@pytest.mark.parametrize(("context", "code"), [
    (None, Code.E0102),
    (Context(PlaywrightError("Target page, context or browser has been closed")), Code.E0106),
    (Context(PlaywrightError("Protocol error (Network.emulateNetworkConditions): refused")), Code.E0401),
], ids=["before launch", "browser closed", "refused"])
def test_a_change_the_browser_cannot_make_fails_with_its_reason(context, code):
    driver = session(context)

    with pytest.raises(OpticsError) as failed:
        driver.set_network("offline")

    assert failed.value.code == code


class Request(SimpleNamespace):
    """A request of ``frame``, answered with ``body``; the driver keeps it in weak collections, hence its hash."""

    __hash__ = object.__hash__
    method, redirected_to = "GET", None

    def is_navigation_request(self):
        return self.resource_type == "document"

    async def response(self):
        return Response(url=f"https://x/{self.name}", status=200, headers={"content-type": "application/json"}, request=self)


class Response(SimpleNamespace):
    async def all_headers(self):
        return self.headers

    async def body(self):
        return b'{"n": 1}'


@pytest.mark.parametrize("dropped", [False, True], ids=["no word of the answer", "the answer is dropped first"])
def test_only_the_answers_the_last_page_was_reading_lose_their_body_when_events_come_together(dropped):
    """The browser's events can come in one batch, before anything that a handler left for later has run."""
    driver = session()

    async def leave():
        page, frame = AsyncIOEventEmitter(), object()
        driver._watch(page)
        read, login, page_two, welcome = requests = [
            Request(name=name, frame=frame, resource_type="document" if name == "next" else "fetch")
            for name in ("read", "login", "next", "welcome")
        ]
        answers = {request.name: await request.response() for request in requests}
        page.emit("request", read)
        page.emit("response", answers["read"])
        page.emit("request", login)
        page.emit("response", answers["login"])
        page.emit("requestfinished", read)
        page.emit("request", page_two)
        page.emit("response", answers["next"])
        if dropped:
            page.emit("requestfailed", login)
        page.emit("framenavigated", frame)
        page.emit("request", welcome)
        page.emit("response", answers["welcome"])
        page.emit("requestfinished", welcome)
        return {name: (await driver._network.wait(page, f"/{name}", None, None, 2))["body"] for name in ("read", "login", "welcome")}

    assert asyncio.run(leave()) == {"read": {"n": 1}, "login": None, "welcome": {"n": 1}}


def test_an_answer_the_page_itself_cancels_is_not_claimed():
    driver = session()

    async def cancel():
        page = AsyncIOEventEmitter()
        driver._watch(page)
        read = Request(name="read", frame=object(), resource_type="fetch")
        page.emit("request", read)
        page.emit("response", await read.response())
        page.emit("requestfailed", read)
        return await driver._network.wait(page, "/read", None, None, 0.1)

    wait = cancel()
    with pytest.raises(OpticsError) as missing:
        asyncio.run(wait)
    assert missing.value.code == Code.E0401
