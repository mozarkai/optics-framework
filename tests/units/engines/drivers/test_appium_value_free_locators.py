"""Behavior of value-free Appium locators across extraction, replay, recording, and locator checks."""
import csv
import io
import time
from types import SimpleNamespace
import pytest
from lxml import etree

from optics_framework.api.verifier import Verifier
from optics_framework.common.agent_core import Action, Recorder, prepare
from optics_framework.common.locator_checks import Kind, candidates_for, target_at
from optics_framework.common.screen_snapshot import RefTable, ladder
from optics_framework.engines.drivers.appium_UI_helper import UIHelper
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from tests.units.fake_appium import AppiumServer, appium_driver


def _helper(page_source: str) -> UIHelper:
    helper = UIHelper.__new__(UIHelper)
    helper.driver = None
    helper.tree, _ = helper._parsed(page_source)
    helper.root = helper.tree.getroot()
    helper.prev_hash = None
    helper.get_page_source = lambda: (page_source, "ts")
    return helper


def _row_by_text(rows: list[dict], text: str) -> dict:
    return next(row for row in rows if row["text"] == text)


SPEED_IOS = (
    "<XCUIElementTypeApplication>"
    '<XCUIElementTypeOther x="0" y="0" width="390" height="800">'
    '<XCUIElementTypeOther x="0" y="100" width="390" height="80">'
    '<XCUIElementTypeStaticText name="Download Speed" label="Download Speed" x="10" y="100" width="180" height="30"/>'
    '<XCUIElementTypeOther x="200" y="100" width="180" height="30">'
    '<XCUIElementTypeStaticText name="345.76 Mbps" label="345.76 Mbps" x="200" y="100" width="180" height="30"/>'
    "</XCUIElementTypeOther>"
    "</XCUIElementTypeOther>"
    "</XCUIElementTypeOther>"
    "</XCUIElementTypeApplication>"
)


def test_resource_id_wins_over_shown_content_desc_and_keeps_id_matching_text():
    page = (
        '<hierarchy rotation="0">'
        '<android.widget.TextView resource-id="org.app:id/dl" content-desc="94.3" text="94.3" bounds="[0,0][100,40]"/>'
        '<android.widget.TextView resource-id="Submit" text="Submit" bounds="[0,50][100,90]"/>'
        "</hierarchy>"
    )
    rows = _helper(page).get_interactive_elements()
    assert _row_by_text(rows, "94.3")["xpath"] == '//android.widget.TextView[@resource-id="org.app:id/dl"]'
    assert "locators" not in _row_by_text(rows, "94.3")
    assert _row_by_text(rows, "Submit")["xpath"] == '//android.widget.TextView[@resource-id="Submit"]'


def test_desktop_rows_keep_name_and_emit_no_value_free_locators():
    page = (
        '<application name="Clock">'
        '<window name="Clock" x="0" y="0" width="400" height="300">'
        '<static_text name="10:12 AM" value="10:12 AM" x="10" y="10" width="100" height="20"/>'
        "</window></application>"
    )
    row = _row_by_text(_helper(page).get_interactive_elements(), "10:12 AM")
    assert row["xpath"] == '//static_text[@name="10:12 AM"]'
    assert "locators" not in row


def test_scoped_id_requires_a_named_container_and_survives_reading_change():
    named_cards = (
        '<hierarchy rotation="0">'
        '<android.widget.LinearLayout resource-id="org.speed:id/download_card" bounds="[0,0][300,100]">'
        '<android.widget.TextView resource-id="org.speed:id/speed_value" text="94.3" bounds="[0,0][100,40]"/>'
        "</android.widget.LinearLayout>"
        '<android.widget.LinearLayout resource-id="org.speed:id/upload_card" bounds="[0,100][300,200]">'
        '<android.widget.TextView resource-id="org.speed:id/speed_value" text="41.2" bounds="[0,100][100,140]"/>'
        "</android.widget.LinearLayout>"
        "</hierarchy>"
    )
    row = _row_by_text(_helper(named_cards).get_interactive_elements(), "94.3")
    assert row["locators"][0] == (
        '//android.widget.LinearLayout[@resource-id="org.speed:id/download_card"]'
        '//android.widget.TextView[@resource-id="org.speed:id/speed_value"]'
    )
    assert row["locators"][1] == row["xpath"]

    # A shared id under a nameless bare tag (ScrollView) must NOT be promoted ahead of xpath.
    nameless = (
        '<hierarchy rotation="0">'
        '<android.widget.ScrollView bounds="[0,0][300,100]">'
        '<android.widget.TextView resource-id="org.speed:id/speed_value" text="94.3" bounds="[0,0][100,40]"/>'
        "</android.widget.ScrollView>"
        '<android.widget.FrameLayout bounds="[0,100][300,200]">'
        '<android.widget.TextView resource-id="org.speed:id/speed_value" text="41.2" bounds="[0,100][100,140]"/>'
        "</android.widget.FrameLayout>"
        "</hierarchy>"
    )
    nameless_row = _row_by_text(_helper(nameless).get_interactive_elements(), "94.3")
    assert nameless_row["locators"][0] == nameless_row["xpath"]


SPEED_IOS_WITH_BANNER = (
    "<XCUIElementTypeApplication>"
    '<XCUIElementTypeOther x="0" y="0" width="390" height="800">'
    '<XCUIElementTypeStaticText name="Banner" label="Banner" x="0" y="0" width="390" height="40"/>'
    '<XCUIElementTypeOther x="0" y="100" width="390" height="80">'
    '<XCUIElementTypeStaticText name="Download Speed" label="Download Speed" x="10" y="100" width="180" height="30"/>'
    '<XCUIElementTypeOther x="200" y="100" width="180" height="30">'
    '<XCUIElementTypeStaticText name="412.10 Mbps" label="412.10 Mbps" x="200" y="100" width="180" height="30"/>'
    "</XCUIElementTypeOther>"
    "</XCUIElementTypeOther>"
    "</XCUIElementTypeOther>"
    "</XCUIElementTypeApplication>"
)


def _described_speed_cards(download: str, upload: str) -> str:
    return "".join((
        '<hierarchy rotation="0">',
        *(
            f'<android.widget.LinearLayout content-desc="{name} speed {speed} megabits per second" bounds="[0,{top}][300,{top + 100}]">'
            f'<android.widget.TextView text="{name}" bounds="[0,{top}][100,{top + 40}]"/>'
            f'<android.widget.TextView resource-id="org.speed:id/speed_value" text="{speed} Mbps" bounds="[0,{top + 50}][100,{top + 90}]"/>'
            "</android.widget.LinearLayout>"
            for name, speed, top in (("Download", download, 0), ("Upload", upload, 100))
        ),
        "</hierarchy>",
    ))


@pytest.mark.parametrize(("page", "reading", "changed", "new_reading"), [
    pytest.param(SPEED_IOS, "345.76 Mbps", SPEED_IOS_WITH_BANNER, "412.10 Mbps", id="a new value and an inserted view"),
    pytest.param(
        _described_speed_cards("94.3", "41.2"), "94.3 Mbps", _described_speed_cards("88.1", "39.7"), "88.1 Mbps",
        id="a container whose description spells the value out",
    ),
])
def test_unnumbered_reading_locator_is_promoted_and_survives_a_changed_screen(page, reading, changed, new_reading):
    row = _row_by_text(_helper(page).get_interactive_elements(), reading)
    first = row["locators"][0]
    assert first != row["xpath"]
    assert row["locators"][1] == row["xpath"]

    found = etree.fromstring(changed.encode()).xpath(first)
    assert [element.get("text") or element.get("name") for element in found] == [new_reading]


def test_reading_shape_handles_ios_narrow_space_padded_text_and_value_attr():
    page = (
        "<XCUIElementTypeApplication>"
        '<XCUIElementTypeOther x="0" y="0" width="390" height="400">'
        '<XCUIElementTypeOther x="0" y="0" width="390" height="80">'
        '<XCUIElementTypeStaticText name="Alarm" label="Alarm" x="10" y="0" width="100" height="30"/>'
        '<XCUIElementTypeStaticText name="10:12\u202fAM" label="10:12\u202fAM" x="120" y="0" width="100" height="30"/>'
        "</XCUIElementTypeOther>"
        '<XCUIElementTypeOther x="0" y="100" width="390" height="80">'
        '<XCUIElementTypeStaticText name=" Latency " label=" Latency " x="10" y="100" width="100" height="30"/>'
        '<XCUIElementTypeStaticText name=" 14 ms " label=" 14 ms " x="120" y="100" width="100" height="30"/>'
        "</XCUIElementTypeOther>"
        '<XCUIElementTypeOther x="0" y="200" width="390" height="80">'
        '<XCUIElementTypeStaticText name="Jitter" label="Jitter" x="10" y="200" width="100" height="30"/>'
        '<XCUIElementTypeStaticText label="Current" value="3.2 ms" x="120" y="200" width="100" height="30"/>'
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeApplication>"
    )
    rows = _helper(page).get_interactive_elements()
    alarm = _row_by_text(rows, "10:12\u202fAM")
    assert alarm["locators"][0] != alarm["xpath"]
    latency = _row_by_text(rows, "14 ms")
    assert latency["locators"][0] != latency["xpath"]
    # Jitter's reading has label="Current" and value="3.2 ms" -> xpath quotes @label or @value
    # When label is unique it uses @label; make label shared so xpath quotes @value="3.2 ms"
    shared_label_page = (
        "<XCUIElementTypeApplication>"
        '<XCUIElementTypeOther x="0" y="0" width="390" height="200">'
        '<XCUIElementTypeOther x="0" y="0" width="390" height="80">'
        '<XCUIElementTypeStaticText name="Jitter" label="Jitter" x="10" y="0" width="100" height="30"/>'
        '<XCUIElementTypeStaticText label="Current" value="3.2 ms" x="120" y="0" width="100" height="30"/>'
        "</XCUIElementTypeOther>"
        '<XCUIElementTypeStaticText label="Current" value="Other" x="10" y="100" width="100" height="30"/>'
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeApplication>"
    )
    jitter_rows = _helper(shared_label_page).get_interactive_elements()
    jitter = next(r for r in jitter_rows if r["extra"].get("value") == "3.2 ms")
    assert jitter["locators"][0] != jitter["xpath"]


@pytest.mark.parametrize("page", [
    (
        "<XCUIElementTypeApplication>"
        '<XCUIElementTypeOther x="0" y="0" width="300" height="200">'
        '<XCUIElementTypeStaticText name="Speed" label="Speed" x="0" y="0" width="100" height="20"/>'
        '<XCUIElementTypeOther x="0" y="20" width="100" height="20">'
        '<XCUIElementTypeStaticText name="1 Mbps" label="1 Mbps" x="0" y="20" width="100" height="20"/>'
        "</XCUIElementTypeOther>"
        '<XCUIElementTypeOther x="0" y="40" width="100" height="20">'
        '<XCUIElementTypeStaticText name="2 Mbps" label="2 Mbps" x="0" y="40" width="100" height="20"/>'
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeApplication>"
    ),
    (
        "<XCUIElementTypeApplication>"
        '<XCUIElementTypeOther x="0" y="0" width="300" height="200">'
        '<XCUIElementTypeStaticText name="Speed" label="Speed" x="0" y="0" width="100" height="20"/>'
        '<XCUIElementTypeStaticText name="1 Mbps" label="1 Mbps" x="0" y="20" width="100" height="20"/>'
        '<XCUIElementTypeStaticText name="2 Mbps" label="2 Mbps" x="0" y="40" width="100" height="20"/>'
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeApplication>"
    ),
], ids=["wrapped-siblings", "direct-siblings"])
def test_numbered_reading_paths_stay_in_fallback_tier_after_xpath(page):
    rows = _helper(page).get_interactive_elements()
    tree = etree.fromstring(page.encode())
    for text in ("1 Mbps", "2 Mbps"):
        row = _row_by_text(rows, text)
        assert row["locators"][0] == row["xpath"]
        assert len(row["locators"]) == 2
        fallback = row["locators"][1]
        assert "Speed" in fallback
        matches = tree.xpath(fallback)
        assert len(matches) == 1
        assert matches[0].attrib["name"] == text


def test_find_xpath_never_matches_caption_or_container_when_compound_locator_misses(monkeypatch):
    reading_locator = _row_by_text(_helper(SPEED_IOS).get_interactive_elements(), "345.76 Mbps")["locators"][0]

    missing_reading = (
        "<XCUIElementTypeApplication>"
        '<XCUIElementTypeOther x="0" y="0" width="390" height="800">'
        '<XCUIElementTypeStaticText name="Download Speed" label="Download Speed" x="10" y="100" width="180" height="30"/>'
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeApplication>"
    )
    assert _helper(missing_reading).find_xpath(reading_locator, strict=False) == (None, None)

    renamed_label = (
        "<XCUIElementTypeApplication>"
        '<XCUIElementTypeOther x="0" y="0" width="390" height="800">'
        '<XCUIElementTypeOther x="0" y="100" width="390" height="80">'
        '<XCUIElementTypeStaticText name="Upload Speed" label="Upload Speed" x="10" y="100" width="180" height="30"/>'
        '<XCUIElementTypeOther x="200" y="100" width="180" height="30">'
        '<XCUIElementTypeStaticText name="55.2 Mbps" label="55.2 Mbps" x="200" y="100" width="180" height="30"/>'
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeApplication>"
    )
    assert _helper(renamed_label).find_xpath(reading_locator, strict=False) == (None, None)

    missing_scoped_child = (
        '<hierarchy rotation="0">'
        '<android.widget.LinearLayout resource-id="org.speed:id/download_card" bounds="[0,0][300,100]">'
        '<android.widget.TextView text="Download" bounds="[0,0][100,40]"/>'
        "</android.widget.LinearLayout>"
        "</hierarchy>"
    )
    scoped = (
        '//android.widget.LinearLayout[@resource-id="org.speed:id/download_card"]'
        '//android.widget.TextView[@resource-id="org.speed:id/speed_value"]'
    )
    assert _helper(missing_scoped_child).find_xpath(scoped, strict=False) == (None, None)

    # Through AppiumPageSource with default strict_element_match=False
    ios_caps = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
    driver = appium_driver(monkeypatch, AppiumServer(page=missing_reading), ios_caps, strict_element_match=False)
    driver.start_session()
    assert AppiumPageSource(driver=driver).check_elements([reading_locator]) == [False]


def test_compact_rows_and_recording_ladder_carry_value_free_locators():
    compact = _helper(SPEED_IOS).get_interactive_elements(None, compact=True)
    reading = _row_by_text(compact, "345.76 Mbps")
    assert len(reading["locators"]) == 2
    assert reading["locators"][0] != reading["loc"]

    projected = Verifier._to_compact_shape(compact)
    projected_reading = next(el for el in projected if el["label"] == "345.76 Mbps")
    assert projected_reading["locators"] == reading["locators"]

    refs = RefTable()
    snap = refs.snapshot(compact)
    row = next(r for r in snap.all_rows if r.label == "345.76 Mbps")
    rungs = ladder(row, snap)
    assert rungs.act[0] == reading["locators"][0]
    assert rungs.save[0] == reading["locators"][0]
    assert rungs.replay == reading["locators"][0]

    def get_text(element):
        return element

    keywords = {"get_text": get_text}
    recorder = Recorder(keywords)
    recorder.add(1, prepare(Action("keyword", keyword="get_text", target=row.ref), refs, keywords))
    _, elements_csv = recorder.csv()
    rows_csv = list(csv.reader(io.StringIO(elements_csv)))
    assert rows_csv[1][1] == reading["locators"][0]


def test_saved_rungs_never_promotes_positional_fallback_ahead_of_indexed_xpath():
    # Two identical buttons without a reading shape -> [indexed_xpath, positional_fallback]
    page = (
        '<hierarchy rotation="0">'
        '<android.widget.LinearLayout bounds="[0,0][300,100]">'
        '<android.widget.Button text="Details" clickable="true" bounds="[0,0][100,40]"/>'
        "</android.widget.LinearLayout>"
        '<android.widget.LinearLayout bounds="[0,100][300,200]">'
        '<android.widget.Button text="Details" clickable="true" bounds="[0,100][100,140]"/>'
        "</android.widget.LinearLayout>"
        "</hierarchy>"
    )
    compact = _helper(page).get_interactive_elements(None, compact=True)
    refs = RefTable()
    snap = refs.snapshot(compact)
    first_btn = next(r for r in snap.all_rows if r.label == "Details")
    rungs = ladder(first_btn, snap)
    assert rungs.save[0] == first_btn.loc


LINEAR = "android.widget.LinearLayout"
FRAME = "android.widget.FrameLayout"


def _rows(*rows: tuple[str, tuple[str, ...], str], card_ids: bool = False) -> str:
    cards = "".join(
        f'<{tag}{f" resource-id={chr(34)}org.app:id/{title.lower()}{chr(34)}" if card_ids else ""}'
        f' bounds="[0,{i * 100}][300,{i * 100 + 100}]">'
        f'<android.widget.TextView text="{title}" bounds="[0,{i * 100}][200,{i * 100 + 40}]"/>'
        + "".join(
            f'<android.widget.Button text="{button}" clickable="true" bounds="[200,{i * 100}][300,{i * 100 + 40}]"/>'
            for button in buttons
        )
        + f"</{tag}>"
        for i, (title, buttons, tag) in enumerate(rows)
    )
    return f'<hierarchy rotation="0"><android.widget.ListView bounds="[0,0][300,900]">{cards}</android.widget.ListView></hierarchy>'


def _picked(page: str, xpath: str) -> list[tuple[str, str]]:
    return [(b.get("text"), b.getparent()[0].get("text")) for b in etree.fromstring(page.encode()).xpath(xpath)]


@pytest.mark.parametrize(("card_ids", "tags"), [(False, (LINEAR, LINEAR)), (True, (LINEAR, LINEAR)), (False, (FRAME, LINEAR))])
def test_a_list_row_picked_by_place_is_found_by_its_row_after_rows_change(card_ids, tags):
    pizza, dominos = ("Pizza Hut", ("Add",), tags[0]), ("Dominos", ("Add",), tags[1])
    rows = _helper(_rows(pizza, dominos, card_ids=card_ids)).get_interactive_elements()
    add = next(r for r in rows if r["text"] == "Add" and r["bounds"]["y1"] == 0)
    first = add["locators"][0]
    assert first != add["xpath"]
    assert add["locators"][1] == add["xpath"]

    inserted = _rows(("Subway", ("Add",), tags[0]), pizza, dominos, card_ids=card_ids)
    assert _picked(inserted, first) == [("Add", "Pizza Hut")]
    assert _picked(inserted, add["xpath"]) == [("Add", "Subway")]

    cancel_added = _rows(("Pizza Hut", ("Cancel", "Add"), tags[0]), dominos, card_ids=card_ids)
    assert _picked(cancel_added, first) == [("Add", "Pizza Hut")]

    assert _picked(_rows(dominos, card_ids=card_ids), first) == []


def test_locator_checks_does_not_classify_unnumbered_ancestor_hop_as_positional():
    row = _row_by_text(_helper(SPEED_IOS).get_interactive_elements(), "345.76 Mbps")
    target = target_at([row], (250, 115))
    assert target is not None
    found = {c.locator: c.kind for c in candidates_for(target)}
    assert found[row["locators"][0]] is not Kind.POSITION


def test_many_sibling_labels_and_readings_stay_fast():
    count = 50
    labels = "".join(
        f'<XCUIElementTypeStaticText name="Label{chr(65 + i % 26)}{chr(97 + i // 26)}" '
        f'label="Label{chr(65 + i % 26)}{chr(97 + i // 26)}" x="0" y="{i * 10}" width="100" height="10"/>'
        for i in range(count)
    )
    readings = "".join(
        f'<XCUIElementTypeStaticText name="{i + 1} Mbps" label="{i + 1} Mbps" '
        f'x="100" y="{i * 10}" width="100" height="10"/>'
        for i in range(count)
    )
    page = (
        "<XCUIElementTypeApplication>"
        f'<XCUIElementTypeOther x="0" y="0" width="300" height="1000">{labels}{readings}</XCUIElementTypeOther>'
        "</XCUIElementTypeApplication>"
    )
    started = time.perf_counter()
    rows = _helper(page).get_interactive_elements()
    elapsed = time.perf_counter() - started
    assert elapsed < 0.25, f"took {elapsed:.3f}s for {count} labels + {count} readings"
    sample = _row_by_text(rows, "1 Mbps")
    assert sample["locators"][0] == sample["xpath"]
    assert etree.fromstring(page.encode()).xpath(sample["locators"][1])[0].attrib["name"] == "1 Mbps"


@pytest.mark.parametrize(("xml_text", "expected_text"), [
    pytest.param("Step 1 of 3", "Step 1 of 3", id="multi-word-sentence"),
    pytest.param("10:12&#10;AM", "10:12\nAM", id="multiline"),
    pytest.param("42 milliseconds", "42 milliseconds", id="long-unit"),
])
def test_non_reading_digit_text_does_not_promote_reading_shape(xml_text, expected_text):
    page = (
        "<XCUIElementTypeApplication>"
        '<XCUIElementTypeOther x="0" y="0" width="390" height="80">'
        '<XCUIElementTypeStaticText name="Status" label="Status" x="10" y="0" width="100" height="30"/>'
        f'<XCUIElementTypeStaticText name="{xml_text}" label="{xml_text}" x="120" y="0" width="200" height="30"/>'
        "</XCUIElementTypeOther>"
        "</XCUIElementTypeApplication>"
    )
    row = _row_by_text(_helper(page).get_interactive_elements(), expected_text)
    assert row["locators"][0] == row["xpath"]


def test_find_xpath_matches_exact_compound_and_falls_back_for_plain_xpath():
    reading_locator = _row_by_text(_helper(SPEED_IOS).get_interactive_elements(), "345.76 Mbps")["locators"][0]
    assert _helper(SPEED_IOS).find_xpath(reading_locator, strict=False) == (reading_locator, "ts")

    # Plain XPath still uses relative/fuzzy fallback when strict=False and stops when strict=True.
    plain_helper = _helper(SPEED_IOS)
    found, ts = plain_helper.find_xpath('/XCUIElementTypeMissing/XCUIElementTypeStaticText[@name="Download Speed"]', strict=False)
    assert found is not None
    assert ts == "ts"
    assert plain_helper.find_xpath('//XCUIElementTypeStaticText[@name="No Such"]', strict=True) == (None, None)

    # A broken matcher raises cleanly into None instead of crashing find_xpath.
    broken = _helper(SPEED_IOS)
    broken.find_exact = lambda _x: (_ for _ in ()).throw(RuntimeError("boom"))
    assert broken.find_xpath(reading_locator, strict=False) == (None, None)


def test_verifier_escapes_and_projects_locators_end_to_end():
    class StubManager:
        def __init__(self, rows):
            self._rows = rows

        def get_interactive_elements(self, _filter_config, compact=False):
            return [dict(r) for r in self._rows]

    verifier = Verifier.__new__(Verifier)
    verifier.element_source = SimpleNamespace(active_instance=None)
    verifier.capture_output_dir = None

    full_rows = [
        {
            "text": "Line1\nLine2",
            "xpath": '//android.widget.TextView[@text="Line1\nLine2"]',
            "locators": ['//android.widget.TextView[@text="a\nb"]', '//android.widget.TextView[@text="c"]'],
            "bounds": {"x1": 0, "y1": 0, "x2": 100, "y2": 40},
            "extra": {},
        },
        {
            "text": "Plain",
            "xpath": '//android.widget.TextView[@text="Plain"]',
            "bounds": {"x1": 0, "y1": 40, "x2": 100, "y2": 80},
            "extra": {},
        },
    ]
    verifier.strategy_manager = StubManager(full_rows)
    escaped = verifier.get_interactive_elements()
    assert escaped[0]["locators"][0] == r'//android.widget.TextView[@text="a\nb"]'
    assert escaped[0]["text"] == r"Line1\nLine2"
    assert "locators" not in escaped[1]

    compact_rows = [
        {
            "text": "345.76 Mbps",
            "bounds": {"x1": 10, "y1": 20, "x2": 110, "y2": 50},
            "act": [],
            "loc": '//XCUIElementTypeStaticText[@name="345.76 Mbps"]',
            "locators": ['//anchor//reading', '//XCUIElementTypeStaticText[@name="345.76 Mbps"]'],
            "offscreen": True,
            "extra": {"class": "XCUIElementTypeStaticText", "resource-id": "org.app:id/speed"},
        },
        {
            "text": "Download Speed",
            "bounds": {"x1": 10, "y1": 0, "x2": 110, "y2": 20},
            "act": [],
            "extra": {"class": "XCUIElementTypeStaticText"},
        },
    ]
    verifier.strategy_manager = StubManager(compact_rows)
    projected = verifier.get_interactive_elements(compact=True)
    assert projected[0]["locators"] == compact_rows[0]["locators"]
    assert projected[0]["offscreen"] is True
    assert projected[0]["rid"] == "org.app:id/speed"
    assert "locators" not in projected[1]
    assert "loc" not in projected[1]


def test_saved_rungs_promotes_unique_rid_when_primary_locator_is_unstable():
    refs = RefTable()
    snap = refs.snapshot([
        {
            "label": "Go",
            "cls": "button",
            "bounds": [0, 0, 100, 40],
            "act": ["tap"],
            "loc": "xpath=(//button)[1]",
            "rid": "go-btn",
            "rid_attr": "id",
        }
    ])
    row = snap.all_rows[0]
    rungs = ladder(row, snap)
    assert rungs.save[0] == "css=#go-btn"
