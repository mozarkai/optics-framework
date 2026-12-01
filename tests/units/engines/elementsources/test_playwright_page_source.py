import pytest
from lxml import etree

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError

from optics_framework.common.error import Code, OpticsError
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

    async def content(self):
        return self.html

    async def evaluate(self, script, xpaths):
        self.scripts.append(script)
        return self.answer(script, xpaths)


def _source(html, answer):
    driver = Playwright({"capabilities": {"settle_timeout_ms": 0}})
    driver.page = Page(html, answer)
    return pw.PlaywrightPageSource(driver=driver), driver.page


def _grid_html(n):
    items = "".join(f'<button id="item-{i}">Item {i}</button>' for i in range(n))
    return f"<html><body>{items}</body></html>"


def _candidate_count(html):
    """Every node .//* sees, including lxml's implicit <head/>."""
    tree = etree.HTML(html)
    return len(tree.xpath(".//*")) if tree is not None else 0


def _uniform_rects(script, xpaths):
    if script != pw.BOUNDS_JS:
        return [None] * len(xpaths)
    return [{"x": i, "y": i, "width": 20, "height": 20} for i, _ in enumerate(xpaths)]


def _page_navigated(script, xpaths):
    raise RuntimeError("page navigated mid-evaluate")


class TestOutputShapeAndFiltering:
    def test_filter_config_still_applies_after_bounds_check(self):
        html = (
            "<html><body>"
            '<button id="btn-a">Alpha</button>'
            '<span id="span-a">Not a button</span>'
            "</body></html>"
        )
        src, _ = _source(html, _uniform_rects)
        elements = src.get_interactive_elements(["buttons"])
        assert [el["text"] for el in elements] == ["Alpha"]

    def test_all_filter_returns_every_bounded_element(self):
        html = _grid_html(5)
        src, _ = _source(html, _uniform_rects)
        elements = src.get_interactive_elements(["all"])

        assert len(elements) == _candidate_count(html)


class TestBatchFailureDegradesGracefully:
    def test_compact_batch_failure_is_unavailable_not_empty(self):
        # The NL agent falls back to page source on "unavailable", so a failed batch
        # must raise rather than return [] and look like a genuinely empty screen.
        src, page = _source(_grid_html(3), _page_navigated)
        with pytest.raises(OpticsError) as excinfo:
            src.get_interactive_elements(None, compact=True)
        assert excinfo.value.code == Code.E0202
        assert len(page.scripts) == 1

    def test_mismatched_length_response_is_treated_as_all_absent(self):
        src, _ = _source(_grid_html(3), lambda script, xpaths: [{"x": 0, "y": 0, "width": 5, "height": 5}])
        elements = src.get_interactive_elements(None)
        assert elements == []


def _box(index=0, count=1, src=""):
    """A frame-box read: where the iframe sits among its document's iframes, unscaled at the top left."""
    return {"index": index, "count": count, "x": 0, "y": 0, "sx": 1, "sy": 1,
            "attrs": {"id": "", "name": "", "src": src, "title": ""}}


class IframeElement:
    """The iframe element that shows a frame; ``gone`` once the iframe is removed after its box was read."""

    def __init__(self, box, gone):
        self.box, self.gone = box, gone

    async def evaluate(self, script):
        if script == playwright_locator._FRAME_BOX_JS:
            return self.box
        if self.gone:
            raise PlaywrightError("Element is not attached to the DOM")
        return "css=iframe"

    async def dispose(self):
        pass


class ChildFrame:
    """A frame with one button; reading its content fails when ``unreadable``."""

    def __init__(self, children=(), iframe_gone=False, unreadable=False, box=None):
        self.child_frames, self.iframe_gone, self.unreadable = children, iframe_gone, unreadable
        self.box = box or _box()

    async def frame_element(self):
        return IframeElement(self.box, self.iframe_gone)

    async def content(self):
        if self.unreadable:
            raise PlaywrightError("Frame was detached")
        return '<html><body><button id="inside">Inside</button></body></html>'

    async def evaluate(self, script, xpaths):
        return _uniform_rects(script, xpaths)


_A_B = '<iframe src="a.html"></iframe><iframe src="b.html"></iframe>'


# The frame's iframe is a.html; the live read gives its index and the iframe count when the frame was read.
@pytest.mark.parametrize(("iframes", "live_index", "live_count", "holder"), [
    (_A_B, 0, 2, 0),
    (_A_B, 1, 3, None),
    ('<iframe src="a.html"></iframe><iframe src="a.html"></iframe>', 1, 3, None),
    ('<template><iframe src="a.html"></iframe></template><iframe src="a.html"></iframe>', 0, 1, 1),
], ids=["unchanged", "shifted", "shifted_onto_an_identical_iframe", "after_an_iframe_in_a_template"])
def test_page_source_nests_a_frame_only_in_the_iframe_it_came_from(iframes, live_index, live_count, holder):
    src, page = _source(f"<html><body>{iframes}</body></html>", _uniform_rects)
    page.main_frame.child_frames = [ChildFrame(box=_box(live_index, live_count, "a.html"))]

    html, _ = src.get_page_source()

    # Iframe content parses back as text; the holder is told by its position, since identical iframes share attributes.
    holders = [i for i, node in enumerate(etree.HTML(html).xpath("//iframe")) if "Inside" in node.xpath("string()")]
    assert holders == ([holder] if holder is not None else [])


@pytest.mark.parametrize("frames", [
    lambda: [ChildFrame(iframe_gone=True)],
    lambda: [ChildFrame(children=[ChildFrame()], unreadable=True)],
], ids=["iframe_removed_after_the_read", "parent_frame_left_out"])
def test_rows_of_a_frame_without_a_frame_prefix_are_left_out(frames):
    src, page = _source('<html><body><button id="top">Top</button><iframe></iframe></body></html>', _uniform_rects)
    page.main_frame.child_frames = frames()

    texts = [entry["text"] for entry in src.get_interactive_elements(None)]

    assert "Top" in texts
    assert "Inside" not in texts
