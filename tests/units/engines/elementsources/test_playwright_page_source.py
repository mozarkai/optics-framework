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

    async def evaluate(self, script, xpaths=None):
        if script == pw.PAGE_HTML_JS:
            return self.html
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


@pytest.mark.parametrize("space", ["\u00a0", "\u2003"], ids=["nbsp", "em_space"])
def test_class_xpath_does_not_split_on_unicode_spaces(space):
    html = f'<html><body><a class="OK" href="/1"></a><a class="{space}OK" href="/2"></a></body></html>'
    tree = etree.HTML(html)
    first, second = tree.xpath("//a")

    xpath = pw.WebDomInspector().get_xpath(second)

    assert tree.xpath(xpath) == [second]
    assert first not in tree.xpath(xpath)
