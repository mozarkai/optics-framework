import pytest
from lxml import etree

pytest.importorskip("playwright")

from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402
from optics_framework.engines.elementsources import playwright_find_element  # noqa: E402
from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement  # noqa: E402


class MainFrame:
    """The top frame of a page with no iframes."""

    child_frames = ()


class ChangingPage:
    """A page that shows one set of CSS ids per poll; the source's sleep between polls brings the next set."""

    def __init__(self, *screens):
        self.screens, self.now, self.slept = list(screens), 0.0, []
        self.main_frame = MainFrame()
        self.frames = [self.main_frame]

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        self.screens.append(self.screens.pop(0))

    def locator(self, selector):
        page = self

        class Matches:
            async def count(self):
                return int(selector.lstrip("#") in page.screens[0])

            def nth(self, _index):
                return self

        return Matches()


@pytest.fixture
def source(monkeypatch):
    def on(page):
        monkeypatch.setattr(playwright_find_element, "time", page)
        driver = Playwright({})
        driver.page = page
        return PlaywrightFindElement(driver=driver)
    return on


def test_rule_all_needs_every_element_on_the_same_poll(source):
    page = ChangingPage({"a"}, {"b"})
    find = source(page)
    with pytest.raises(TimeoutError):
        find.assert_elements(["css=#a", "css=#b"], timeout=1, rule="all")
    assert page.slept == [0.3] * 4


def test_rule_all_passes_when_every_element_shows_together(source):
    page = ChangingPage({"a"}, {"a", "b"})
    status, _ = source(page).assert_elements(["css=#a", "css=#b"], timeout=1, rule="all")
    assert (status, page.slept) == (True, [0.3])


class Iframe:
    """The iframe element that shows ``Checkout`` at the top left of the page."""

    async def evaluate(self, _script):
        return {"index": 0, "count": 1, "x": 0, "y": 0, "sx": 1, "sy": 1, "attrs": {"id": "pay", "name": "", "src": "", "title": ""}}

    async def dispose(self):
        pass


class Checkout:
    child_frames = ()

    async def frame_element(self):
        return Iframe()

    async def content(self):
        return "<html><body><p>Card number</p></body></html>"


class PageWithFrame:
    def __init__(self):
        self.main_frame = MainFrame()
        self.main_frame.child_frames = [Checkout()]

    async def content(self):
        return '<html><body><h1>Order</h1><iframe id="pay"></iframe></body></html>'


def test_page_source_holds_the_document_of_each_iframe(source):
    html, _ = source(PageWithFrame()).get_page_source()

    assert etree.HTML(html).xpath("//iframe[@id='pay' and contains(., 'Card number')]")
