"""Background mode of a Playwright browser: its pages open behind other windows, and the front goes back when it takes it."""
import asyncio
from collections.abc import Awaitable, Callable

from playwright.async_api import Browser, BrowserContext, CDPSession, Page
from playwright.async_api import Error as PlaywrightError

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers import mac_front


class Behind:
    """One session with ``background: true``: where its pages open, and which process must not keep the front."""

    def __init__(self, local: bool, front: int | None):
        self._local = local
        self._front = front
        self._context_id: str | None = None
        self._session: CDPSession | None = None
        self.pid: int | None = None

    @classmethod
    async def start(cls, local: bool) -> "Behind":
        """``local`` is a browser that Optics starts on this computer, so the front can go back to the app that has it now."""
        return cls(local, await asyncio.to_thread(mac_front.front_pid) if local else None)

    def note(self) -> str:
        return mac_front.background_note(self.pid is not None, "Optics opens its pages behind them")

    async def new_context(self, browser: Browser, make: Callable[[], Awaitable[BrowserContext]]) -> BrowserContext:
        """Make a context and keep its CDP id, so its pages open in it."""
        session = await self._browser_session(browser)
        before = set((await session.send("Target.getBrowserContexts"))["browserContextIds"])
        context = await make()
        added = set((await session.send("Target.getBrowserContexts"))["browserContextIds"]) - before
        if len(added) != 1:
            await context.close()
            raise OpticsError(
                Code.E0102,
                message="Another client of the browser made a context at the same time, so Optics cannot tell which "
                "context is this session's and open its pages behind. Start the session again.",
            )
        (self._context_id,) = added
        return context

    async def new_page(self, context: BrowserContext) -> Page:
        """A page in a new window that opens behind the window in front."""
        if context.browser is None:
            return await context.new_page()
        params = {"url": "about:blank", "background": True, "newWindow": True}
        if self._context_id:
            params["browserContextId"] = self._context_id
        session = await self._browser_session(context.browser)
        # Another client of a shared browser can open a page in this context at the same time.
        pages: asyncio.Queue[Page] = asyncio.Queue()
        context.on("page", pages.put_nowait)
        try:
            target = (await session.send("Target.createTarget", params))["targetId"]
            while True:
                page = await pages.get()
                try:
                    if await self._target_id(context, page) == target:
                        return page
                except PlaywrightError:
                    if not page.is_closed():
                        raise
        finally:
            context.remove_listener("page", pages.put_nowait)

    async def started(self, context: BrowserContext, pid: int | None = None) -> None:
        """Learn the process of the browser, then give the front back if its start took it."""
        if not self._local:
            return
        if pid is None and context.browser is None:
            raise OpticsError(
                Code.E0501,
                message="This Playwright gives a saved profile no browser, so background: true cannot keep it behind. "
                "Update Playwright, or leave out user_data_dir.",
            )
        if pid is None:
            processes = (await (await self._browser_session(context.browser)).send("SystemInfo.getProcessInfo"))["processInfo"]
            pid = next((p["id"] for p in processes if p["type"] == "browser"), None)
        self.pid = pid
        self.watch(mac_front.START_WATCH_S, self._front)

    def watch(self, seconds: float, to: int | None = None) -> None:
        mac_front.give_front_back(self.pid, seconds, to, owner=self)

    @staticmethod
    async def _target_id(context: BrowserContext, page: Page) -> str:
        session = await context.new_cdp_session(page)
        try:
            return (await session.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
        finally:
            await session.detach()

    async def _browser_session(self, browser: Browser) -> CDPSession:
        if self._session is None:
            self._session = await browser.new_browser_cdp_session()
        return self._session
