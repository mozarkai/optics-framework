import pytest
from lxml import etree

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError

from optics_framework.engines.drivers import playwright_locator
from optics_framework.engines.drivers.playwright import Playwright
from optics_framework.engines.elementsources import playwright_page_source as pw


class MainFrame:
    """The top frame of a page with no iframes."""

    child_frames = ()


class Page:
    """A page that serves ``html`` and answers each script it runs with ``answer(script, xpaths)``."""

    def __init__(self, html, answer):
        self.html, self.answer, self.scripts = html, answer, []
        self.main_frame = MainFrame()

    async def evaluate(self, script, xpaths=None):
        if script == pw.PAGE_HTML_JS:
            return self.html
        self.scripts.append(script)
        return self.answer(script, xpaths)


def _source(html, answer):
    driver = Playwright({"capabilities": {"settle_timeout_ms": 0}})
    driver.page = Page(html, answer)
    return pw.PlaywrightPageSource(driver=driver), driver.page


def _uniform_rects(script, xpaths):
    if script != pw.BOUNDS_JS:
        return [None] * len(xpaths)
    return [{"x": i, "y": i, "width": 20, "height": 20} for i, _ in enumerate(xpaths)]


class IframeElement:
    """The iframe element that shows a frame; ``gone`` once the iframe is removed after the frame was listed."""

    def __init__(self, gone):
        self.gone = gone

    async def evaluate(self, _script):
        if self.gone:
            raise PlaywrightError("Element is not attached to the DOM")
        return "css=iframe"

    async def dispose(self):
        pass


class ChildFrame:
    """A frame with one button; reading its content fails when ``unreadable``."""

    def __init__(self, children=(), iframe_gone=False, unreadable=False):
        self.child_frames, self.iframe_gone, self.unreadable = children, iframe_gone, unreadable

    async def frame_element(self):
        return IframeElement(self.iframe_gone)

    async def content(self):
        if self.unreadable:
            raise PlaywrightError("Frame was detached")
        return '<html><body><button id="inside">Inside</button></body></html>'

    async def evaluate(self, script, xpaths):
        return _uniform_rects(script, xpaths)


def _shown(frame, parent, index=0, count=1, src=""):
    return playwright_locator.ShownFrame(frame, parent, index, count, {"id": "", "name": "", "src": src, "title": ""})


_A_B = '<iframe src="a.html"></iframe><iframe src="b.html"></iframe>'


# The frame's iframe is a.html; the live read gives its index and the iframe count when the frame was read.
@pytest.mark.parametrize(("iframes", "live_index", "live_count", "holder"), [
    (_A_B, 0, 2, 0),
    ('<iframe src="a.html"></iframe><iframe src="a.html"></iframe>', 1, 3, None),
    ('<template><iframe src="a.html"></iframe></template><iframe src="a.html"></iframe>', 0, 1, 1),
], ids=["unchanged", "shifted_onto_an_identical_iframe", "after_an_iframe_in_a_template"])
def test_page_source_nests_a_frame_only_in_the_iframe_it_came_from(iframes, live_index, live_count, holder):
    page = Page("", _uniform_rects)
    inside = etree.HTML('<html><body><button id="inside">Inside</button></body></html>')
    frames = [(_shown(object(), page.main_frame, live_index, live_count, "a.html"), inside)]

    html = pw.html_with_frames(page, etree.HTML(f"<html><body>{iframes}</body></html>"), frames)

    # The holder is told by its position, since identical iframes share attributes.
    iframes = etree.HTML(html).xpath("//iframe")
    holders = [i for i, node in enumerate(iframes) if node.xpath("following-sibling::*[1][self::optics-frame]//button")]
    assert holders == ([holder] if holder is not None else [])


@pytest.mark.parametrize("frames", [
    lambda: [ChildFrame(iframe_gone=True)],
    lambda: [ChildFrame(children=[ChildFrame()], unreadable=True)],
], ids=["iframe_removed_after_the_read", "parent_frame_left_out"])
def test_rows_of_a_frame_without_a_frame_prefix_are_left_out(monkeypatch, frames):
    src, page = _source('<html><body><button id="top">Top</button><iframe></iframe></body></html>', _uniform_rects)
    page.main_frame.child_frames = frames()

    async def shown_frames(page):
        parents = [(page.main_frame, child) for child in page.main_frame.child_frames]
        return [_shown(child, parent) for parent, child in parents + [(c, g) for _, c in parents for g in c.child_frames]]

    monkeypatch.setattr(playwright_locator, "shown_frames", shown_frames)

    texts = [entry["text"] for entry in src.get_interactive_elements(None)]

    assert "Top" in texts
    assert "Inside" not in texts


def test_reads_inside_one_snapshot_share_one_settle_and_fetch(monkeypatch):
    from optics_framework.common import poll_wait

    src, _page = _source("<html><body><p>Hi</p></body></html>", _uniform_rects)
    settles = []
    real_settle = src.driver.wait_for_page_settled

    def counting_settle():
        settles.append(1)
        return real_settle()

    monkeypatch.setattr(src.driver, "wait_for_page_settled", counting_settle)

    with poll_wait.page_snapshot():
        first, _ = src.get_page_source()
        second, _ = src.get_page_source()
    third, _ = src.get_page_source()

    assert second == first == third
    assert len(settles) == 2  # one fetch for the whole snapshot look, one outside it


def test_a_nested_snapshot_does_not_replace_the_outer_one(monkeypatch):
    from optics_framework.common import poll_wait

    src, page = _source("<html><body><p>Outer</p></body></html>", _uniform_rects)
    with poll_wait.page_snapshot():
        outer, _ = src.get_page_source()
        page.html = "<html><body><p>Inner</p></body></html>"
        with poll_wait.page_snapshot():
            inner, _ = src.get_page_source()
        again, _ = src.get_page_source()

    assert "Outer" in outer
    assert "Inner" in inner
    assert again == outer
