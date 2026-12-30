"""A TV's page source is its DOM made XML: every reader parses it, and every XPath built from it finds its node."""
import json

import pytest
from lxml import etree

from optics_framework.engines.drivers.appium_UI_helper import DOM_TEXT, UIHelper
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from optics_framework.engines.drivers.tv_page_source import page_source
from tests.units.fake_appium import AppiumServer, started_driver

sync_api = pytest.importorskip("playwright.sync_api")

pytestmark = pytest.mark.black_box

# The head of the prod Samsung page whose page source failed: `&&` in an inline script.
PROD_HEAD = """<html lang="eng" class="tv"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<script type="text/javascript">
    !function(){
      var g=window;
      typeof g.__CORALOGIX_PRE_INIT_DROPPED_COUNT__!=='number'&&(g.__CORALOGIX_PRE_INIT_DROPPED_COUNT__=0);
    }();
</script></head>"""

TV_PAGE = PROD_HEAD + """<body style="margin:0">
<nav><div class="tab" tabindex="0">Home</div><div class="tab" tabindex="0">Search</div></nav>
<section style="display:none"><h2 id="menu">Hidden menu</h2></section>
<section>
  <h2>Tom & Jerry</h2>
  <div class="rail">""" + "".join(
    f'<div id="tile-{n}" class="tile" tabindex="0" aria-label="Movie {n}"><img src="/p.jpg?w=320&amp;h=180">'
    f'<span>Movie {n}</span></div>' for n in range(1, 12)) + """</div>
  <input placeholder="Search titles">
  <div :data-v="1" @click="go">Play</div>
  <button id="watch">Watch <span>now</span>!</button>
  <button id="split"><span>Watch </span><span>later</span></button>
  <img id="poster" alt="Poster" width="40" height="40" src="data:,">
  <div style="visibility:hidden"><p id="ghost">Ghost</p><p id="back" style="visibility:visible">Back</p></div>
  <div id="edge" tabindex="0" style="position:absolute;left:-20px;top:900px;width:100px;height:40px">Edge</div>
  <p hidden>Again</p><p id="again-1">Again</p><p id="again-2">Again</p>
  <div style="display:none" aria-label="Settings"></div><button id="settings" aria-label="Settings">*</button>
  <button id="play" name="act">Play now</button><button id="stop" name="act">Stop</button>
  <svg aria-label="Close" width="10" height="10"></svg><b id="close-1" aria-label="Close">x</b><b id="close-2" aria-label="Close">y</b>
  <p>1/2</p><button id="two">2</button>
  <div id="far" style="position:absolute;left:3000px;top:0;width:100px;height:40px">Far away</div>
  <div id="stale" focused="true" bounds="[1,1][2,2]">Stale</div>
</section>
</body></html>"""


@pytest.fixture(scope="module")
def browser_page():
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as error:
            pytest.skip(f"Chromium is not installed for Playwright: {error}")
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        page.set_content(TV_PAGE)
        page.focus("#tile-3")
        yield page
        browser.close()


def live(page, xpath) -> list:
    """The ids (else tags) of what ``xpath`` finds in the page itself."""
    return page.evaluate(
        """(xpath) => {
             const hits = document.evaluate(xpath, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
             return Array.from({length: hits.snapshotLength}, (_, i) => hits.snapshotItem(i).id || hits.snapshotItem(i).tagName);
           }""", xpath)


class TvDriver:
    """A TV session's driver as the UI helper uses it: its page source is the snapshot of the page."""

    def __init__(self, page):
        self.page = page

    def page_source(self) -> str:
        return page_source(run_script(self.page))

    def is_web_ui(self) -> bool:
        return True

    def is_web_page(self) -> bool:
        return True


def tv_helper(page) -> UIHelper:
    return UIHelper(TvDriver(page))


def run_script(page):
    return lambda script: page.evaluate("(script) => new Function(script)()", script)


def snapshot(page) -> etree._Element:
    return etree.fromstring(page_source(run_script(page)).encode("utf-8"))


def test_chromedrivers_html_is_not_xml_but_the_snapshot_is(browser_page):
    html = browser_page.content().encode("utf-8")
    with pytest.raises(etree.XMLSyntaxError):
        etree.fromstring(html)
    root = snapshot(browser_page)
    assert root.find(".//script") is None
    assert root.find("head") is None
    assert root.find(".//section[2]/h2").text == "Tom & Jerry"


def test_every_element_xpath_finds_its_own_node_in_the_dom(browser_page):
    elements = tv_helper(browser_page).get_interactive_elements()

    assert {"Home", "Search", "Movie 1", "Movie 11", "Play", "Search titles", "Watch now!", "Edge"} <= {
        element["text"] for element in elements}
    for element in elements:
        found = browser_page.evaluate(
            """(xpath) => {
                 const hits = document.evaluate(xpath, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
                 const r = hits.snapshotLength === 1 && hits.snapshotItem(0).getBoundingClientRect();
                 return {count: hits.snapshotLength, box: r && [r.left, r.top, r.right, r.bottom].map(Math.round)};
               }""", element["xpath"])
        bounds = element["bounds"]
        assert found == {"count": 1, "box": [bounds["x1"], bounds["y1"], bounds["x2"], bounds["y2"]]}, element


def test_a_hidden_node_stays_for_xpath_to_count_but_shows_nothing(browser_page):
    hidden = snapshot(browser_page).find("body/section/h2[@id='menu']")
    assert hidden is not None
    assert hidden.text is None
    assert hidden.get("bounds") is None


def focused_ids(page) -> list:
    return [node.get("id") for node in snapshot(page).iterfind(".//*[@focused='true']")]


def test_the_focused_node_is_marked_and_the_pages_own_focus_attribute_is_not(browser_page):
    assert focused_ids(browser_page) == ["tile-3"]


def test_a_remotes_data_focused_cursor_is_the_focused_node(browser_page):
    browser_page.evaluate("document.getElementById('tile-5').setAttribute('data-focused', 'true')")
    try:
        assert focused_ids(browser_page) == ["tile-5"]
    finally:
        browser_page.evaluate("document.getElementById('tile-5').removeAttribute('data-focused')")


def test_nothing_is_marked_focused_when_only_the_body_has_focus(browser_page):
    browser_page.evaluate("document.activeElement.blur()")
    try:
        assert focused_ids(browser_page) == []
    finally:
        browser_page.focus("#tile-3")


def test_names_and_values_xml_cannot_hold_are_left_out_not_altered(browser_page):
    browser_page.evaluate("document.querySelectorAll('h2')[1].setAttribute('data-raw', 'a\\u0001b')")
    play = snapshot(browser_page).find(".//section/div[2]")
    assert play.text == "Play"
    assert set(play.attrib) == {"bounds"}
    assert snapshot(browser_page).find(".//section[2]/h2").get("data-raw") is None


def test_text_around_a_child_keeps_its_place(browser_page):
    xpath = "//button[normalize-space(.)='Watch now!']"
    assert len(snapshot(browser_page).xpath(xpath)) == 1
    assert live(browser_page, xpath) == ["watch"]


def test_an_invisible_node_shows_nothing_but_a_child_made_visible_again_does(browser_page):
    root = snapshot(browser_page)
    ghost, back = root.find(".//p[@id='ghost']"), root.find(".//p[@id='back']")
    assert (ghost.text, ghost.get("bounds")) == (None, None)
    assert back.text == "Back"
    assert back.get("bounds")


def located(page, words: str) -> list:
    """What a text locator for ``words`` finds in the app."""
    helper = tv_helper(page)
    match = helper.get_locator_and_strategy(words, strict=True)
    return live(page, helper.get_view_locator(match["strategy"], match["locator"]))


def test_a_text_locator_names_a_node_the_app_has(browser_page):
    assert tv_helper(browser_page).get_locator_and_strategy("Home", strict=True)["strategy"] == DOM_TEXT
    assert located(browser_page, "Home") == ["DIV"]
    assert located(browser_page, "Search titles") == ["INPUT"]


@pytest.mark.parametrize(("words", "node"), [
    ("Watch now!", "watch"),  # its words as the element list shows them
    ("Settings", "settings"),  # not the closed menu named the same
    ("Stop", "stop"),  # not the first button sharing its name
    ("2", "two"),  # not the pager reading 1/2
    ("Watch later", "split"),  # a label split across spans
])
def test_a_text_locator_finds_the_node_the_element_list_shows(browser_page, words, node):
    assert located(browser_page, words) == [node]


def test_the_nth_label_match_counts_only_what_the_snapshot_holds(browser_page):
    helper = tv_helper(browser_page)
    second = helper.get_locator_and_strategy_using_index("Close", 1, strict=True)
    assert live(browser_page, helper.nth_view_locator(second["strategy"], second["locator"], second["occurrence"])) == ["close-2"]


def test_the_nth_text_match_skips_a_hidden_copy_the_app_still_counts(browser_page):
    helper = tv_helper(browser_page)
    second = helper.get_locator_and_strategy_using_index("Again", 1, strict=True)
    assert (second["strategy"], second["occurrence"]) == (DOM_TEXT, 2)
    assert live(browser_page, helper.nth_view_locator(second["strategy"], second["locator"], second["occurrence"])) == ["again-2"]


@pytest.mark.parametrize(("words", "present"), [
    ("Home", True), ("Search titles", True), ("Far away", False),
])
def test_presence_reads_a_tv_nodes_text_and_labels_but_not_what_is_off_screen(browser_page, words, present):
    source = AppiumPageSource.__new__(AppiumPageSource)
    source.root = snapshot(browser_page)
    source.tree = etree.ElementTree(source.root)
    assert source.ui_text_search([words], strict=True) is present


def test_the_compact_list_names_a_tv_pages_controls(browser_page):
    entries = {entry["text"]: entry for entry in tv_helper(browser_page).get_interactive_elements(compact=True)}
    assert entries["Watch now!"]["act"] == ["tap"]
    assert entries["Search titles"]["act"] == ["input"]
    assert entries["Movie 3"]["act"] == ["tap"]
    assert entries["Edge"]["bounds"] == {"x1": -20, "y1": 900, "x2": 80, "y2": 940}
    assert "Ghost" not in entries


def test_a_tv_session_snapshots_the_dom_and_a_phone_reads_its_hierarchy(monkeypatch):
    tv_node = ["html", {}, None, False, [["body", {}, [0, 0, 1920, 1080], True, ["Home"]]]]
    tv = started_driver(monkeypatch, AppiumServer({"page script": lambda *_: json.dumps(tv_node)}),
                        {"platformName": "TizenTV", "appium:automationName": "TizenTV"})
    assert tv.page_source() == '<html><body bounds="[0,0][1920,1080]" focused="true">Home</body></html>'

    phone = started_driver(monkeypatch, AppiumServer(page="<hierarchy/>"),
                           {"platformName": "Android", "appium:automationName": "UiAutomator2"})
    assert phone.page_source() == "<hierarchy/>"


def listed(page, *filters: str) -> set:
    return {element["text"] for element in tv_helper(page).get_interactive_elements(filter_config=list(filters))}


def test_the_element_list_names_a_tv_node_by_its_words_before_its_name_attribute(browser_page):
    assert {"Play now", "Stop", "Watch later"} <= listed(browser_page)
    assert "act" not in listed(browser_page)


@pytest.mark.parametrize(("kind", "shown", "left_out"), [
    ("images", "Poster", "Watch now!"),
    ("text", "Tom & Jerry", "Watch now!"),
    ("interactive", "Watch now!", "Tom & Jerry"),
])
def test_the_element_filters_read_a_tv_pages_html(browser_page, kind, shown, left_out):
    entries = listed(browser_page, kind)
    assert shown in entries
    assert left_out not in entries



def test_ancestor_overflow_clips_tv_element_bounds_and_text(browser_page):
    page = browser_page.context.new_page()
    try:
        page.set_content("""
            <html><body>
              <div id="clip" style="position:relative;width:100px;height:50px;overflow:hidden">
                <button id="inside" style="position:absolute;left:80px;top:5px;width:40px;height:20px">Inside edge</button>
                <button id="outside" style="position:absolute;left:150px;top:5px;width:40px;height:20px">Outside clip</button>
              </div>
            </body></html>
        """)
        root = snapshot(page)
        inside = root.xpath(".//*[@id='inside']")[0]
        outside = root.xpath(".//*[@id='outside']")[0]

        assert inside.get("bounds") == "[80,5][100,25]"
        assert "".join(inside.itertext()) == "Inside edge"
        assert outside.get("bounds") is None
        assert "".join(outside.itertext()) == ""
    finally:
        page.close()
