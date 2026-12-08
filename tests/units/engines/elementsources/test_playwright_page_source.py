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
    (_A_B, 1, 3, None),
    ('<iframe src="a.html"></iframe><iframe src="a.html"></iframe>', 1, 3, None),
    ('<template><iframe src="a.html"></iframe></template><iframe src="a.html"></iframe>', 0, 1, 1),
], ids=["unchanged", "shifted", "shifted_onto_an_identical_iframe", "after_an_iframe_in_a_template"])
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


class Located:
    """A located element whose one-round-trip rect script answers ``rect``.

    ``box`` is what the slower ``bounding_box()`` fallback gives when ``rect`` is None,
    the answer the script gives from inside an iframe.
    """

    def __init__(self, rect, box=None):
        self.rect, self.box = rect, box
        self.first = self

    async def evaluate_all(self, _script):
        return self.rect

    async def bounding_box(self):
        return self.box


class Detached:
    """A located element whose frame went away between ``find`` and the geometry read."""

    def __init__(self):
        self.first = self

    async def evaluate_all(self, _script):
        raise PlaywrightError("Frame was detached")

    async def bounding_box(self):
        raise PlaywrightError("Frame was detached")


def _found(monkeypatch, handles):
    """Make ``playwright_locator.find`` hand back ``handles`` in turn; a None entry raises."""
    served = iter(handles)

    def find(_driver, element, **_kwargs):
        handle = next(served)
        if handle is None:
            raise RuntimeError(f"not on the page: {element}")
        return handle

    monkeypatch.setattr(playwright_locator, "find", find)


def _plain_source():
    return _source("<html><body></body></html>", lambda _script, _xpaths: None)[0]


# x1,y1 are the rect's origin truncated; x2,y2 the untruncated origin plus the size, then truncated.
@pytest.mark.parametrize(("rect", "box", "expected"), [
    ([12.5, 30.0, 100.0, 24.0], None, ((12, 30), (112, 54))),
    # 12.75 + 10.5 is 23.25 and 30.75 + 24.5 is 55.25: truncating the origin first would lose that pixel.
    ([12.75, 30.75, 10.5, 24.5], None, ((12, 30), (23, 55))),
    ([0, 0, 1, 1], None, ((0, 0), (1, 1))),
    (None, {"x": 5.9, "y": 7.2, "width": 10.0, "height": 20.0}, ((5, 7), (15, 27))),
    ([], None, None),
    (None, None, None),
])
def test_the_page_source_reads_the_bounds_of_a_located_element(rect, box, expected):
    source = _plain_source()
    assert source.get_bbox_for_element(Located(rect, box)) == expected


def test_an_element_that_was_never_located_has_no_bounds():
    assert _plain_source().get_bbox_for_element(None) is None


def test_the_page_source_reads_one_box_per_element_and_none_for_what_it_cannot_find(monkeypatch):
    source = _plain_source()
    _found(monkeypatch, [Located([4.0, 8.0, 20.0, 10.0]), None, Located([1.0, 2.0, 3.0, 4.0])])
    assert source.get_element_bboxes(["css=#a", "css=#gone", "css=#b"]) == [
        ((4, 8), (24, 18)), None, ((1, 2), (4, 6))
    ]


def test_an_element_whose_geometry_cannot_be_read_costs_only_its_own_box(monkeypatch):
    """A detached frame raises a Playwright error the per-element guard must hold, or every box is lost."""
    source = _plain_source()
    _found(monkeypatch, [Located([4.0, 8.0, 20.0, 10.0]), Detached(), Located([1.0, 2.0, 3.0, 4.0])])

    assert source.get_element_bboxes(["css=#a", "css=#torn", "css=#b"]) == [
        ((4, 8), (24, 18)), None, ((1, 2), (4, 6))
    ]


def test_an_assertion_frame_carries_the_box_the_page_source_read(monkeypatch):
    """boxed_frame draws for this source, so the saved evidence image marks the element."""
    import numpy as np
    from optics_framework.common.strategies import boxed_frame

    source = _plain_source()
    _found(monkeypatch, [Located([4.0, 6.0, 10.0, 12.0])])
    frame = np.zeros((40, 40, 3), dtype=np.uint8)
    boxed = boxed_frame(frame, source, lambda: source.get_element_bboxes(["css=#a"]))
    assert boxed is not None
    # A 3px outline from (4,6) to (14,18): green on the edge, untouched in the middle.
    assert tuple(boxed[6, 4]) == (0, 255, 0)
    assert tuple(boxed[12, 9]) == (0, 0, 0)
    assert not frame.any(), "the frame handed in is left alone"
