"""A TV's page source is its DOM made XML: every reader parses it, and every XPath built from it finds its node."""
import json

import pytest
from lxml import etree

from optics_framework.engines.drivers.appium_UI_helper import UIHelper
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
    helper = UIHelper.__new__(UIHelper)
    helper.get_page_source = lambda: (page_source(run_script(browser_page)), "ts")
    elements = helper.get_interactive_elements()

    assert {"Home", "Search", "Movie 1", "Movie 11", "Play", "Search titles"} <= {element["text"] for element in elements}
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


def test_the_focused_node_is_marked(browser_page):
    assert [node.get("id") for node in snapshot(browser_page).iterfind(".//*[@focused='true']")] == ["tile-3"]


def test_names_and_characters_xml_cannot_hold_are_dropped(browser_page):
    browser_page.evaluate("document.querySelectorAll('h2')[1].setAttribute('data-raw', 'a\\u0001b')")
    play = snapshot(browser_page).find(".//section/div[2]")
    assert play.text == "Play"
    assert set(play.attrib) == {"bounds"}
    assert snapshot(browser_page).find(".//section[2]/h2").get("data-raw") == "ab"


def test_a_tv_session_snapshots_the_dom_and_a_phone_reads_its_hierarchy(monkeypatch):
    tv_node = ["html", {}, "", None, False, [["body", {}, "Home", [0, 0, 1920, 1080], True, []]]]
    tv = started_driver(monkeypatch, AppiumServer({"page script": lambda *_: json.dumps(tv_node)}),
                        {"platformName": "TizenTV", "appium:automationName": "TizenTV"})
    assert tv.page_source() == '<html><body bounds="[0,0][1920,1080]" focused="true">Home</body></html>'

    phone = started_driver(monkeypatch, AppiumServer(page="<hierarchy/>"),
                           {"platformName": "Android", "appium:automationName": "UiAutomator2"})
    assert phone.page_source() == "<hierarchy/>"
