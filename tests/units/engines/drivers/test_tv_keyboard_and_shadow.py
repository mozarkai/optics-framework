"""Tests for TvWebApp Shift/Caps keyboard toggling and shadow DOM / iframe traversal."""

from types import SimpleNamespace

import pytest
from lxml import etree

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.appium_tv import TvWebApp, _FOCUS_JS, _KEY_JS
from optics_framework.engines.drivers.tv_page_source import page_source
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource

pytestmark = pytest.mark.white_box


def test_tv_webapp_toggles_shift_for_mixed_case_keyboard():
    state = {"upper": False, "typed": [], "presses": []}
    key_shift = {"element-6066-11e4-a52e-4f735466cecf": "shift"}
    lower_keys = {c: {"element-6066-11e4-a52e-4f735466cecf": c} for c in "abc"}
    upper_keys = {c: {"element-6066-11e4-a52e-4f735466cecf": c} for c in "ABC"}
    field = {"element-6066-11e4-a52e-4f735466cecf": "field"}

    def script(js, *args):
        if "FIELDS" in js:
            return field
        if "e.tagName === 'INPUT'" in js:
            return "".join(state["typed"])
        if "markers" in js:
            target = args[0]
            return {
                "focused": [0, 0, 10, 10],
                "how": "data-focused",
                "markers": [],
                "text": "",
                "on_target": target == state.get("focused"),
                "target": [0, 0, 10, 10],
                "centre": [50, 50, 1, 1],
            }
        if "names = arguments[1]" in js:
            want, names = args[0], args[1]
            pool = upper_keys if state["upper"] else lower_keys
            if want.get("regex") and "shift" in want["regex"]:
                return [key_shift, True]
            for name in names:
                key = pool.get(name) if want.get("exact") else (pool.get(name) or pool.get(name.upper()) or pool.get(name.lower()))
                if key is not None:
                    return [key, True]
            return [None, True]
        return None

    def press(key):
        state["presses"].append(key)
        if key == "ENTER":
            if state.get("focused") == key_shift:
                state["upper"] = not state["upper"]
            elif state.get("focused") is not None:
                state["typed"].append(state["focused"]["element-6066-11e4-a52e-4f735466cecf"])

    tv = TvWebApp(script, press, EventSDK(ConfigHandler(Config())))

    orig_focus = tv.focus

    def focus(target, hide_labels=False):
        state["focused"] = target
        return orig_focus(target, hide_labels=hide_labels)

    tv.focus = focus
    tv.enter_text_element(field, "AbC")

    assert "".join(state["typed"]) == "AbC"


def test_tv_webapp_raises_e0201_when_character_missing_after_layers():
    field = SimpleNamespace(tag_name="div")
    presses: list[str] = []

    def script(js, *args):
        if "FIELDS" in js:
            return field
        if "e.tagName === 'INPUT'" in js:
            return ""
        if "markers" in js:
            return {
                "focused": [0, 0, 10, 10],
                "how": "data-focused",
                "markers": [],
                "text": "",
                "on_target": False,
                "target": [0, 0, 10, 10],
                "centre": [50, 50, 1, 1],
            }
        if "names = arguments[1]" in js:
            return [None, True]
        return None

    tv = TvWebApp(script, presses.append, EventSDK(ConfigHandler(Config())))
    with pytest.raises(OpticsError) as exc:
        tv.enter_text_element(field, "~")
    assert exc.value.code == Code.E0201
    assert presses == []


def test_appium_page_source_resolves_snapshot_shadow_and_iframe_paths():
    calls: list[tuple[str, tuple]] = []
    shadow_btn = object()

    class _RawDriver:
        def find_element(self, by, value):
            calls.append(("find_element", (by, value)))
            return "native-or-dom-element"

        def execute_script(self, js, *args):
            calls.append(("execute_script", args))
            return shadow_btn

    wrapper = SimpleNamespace(
        driver=_RawDriver(),
        is_web_ui=lambda: True,
        ui_helper=SimpleNamespace(find_xpath=lambda xp, strict=False: (xp, "ts")),
    )
    source = AppiumPageSource(driver=wrapper)

    assert source._locate_by_xpath(wrapper.driver, "/html/body/tv-shell/template/div/button", "XPath") is shadow_btn
    assert calls[-1] == ("execute_script", ("/html/body/tv-shell/template/div/button",))

    assert source._locate_by_xpath(wrapper.driver, "//button[@id='ok']", "XPath") == "native-or-dom-element"
    assert calls[-1][0] == "find_element"


def test_tv_shadow_dom_and_iframe_traversal_in_browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Exception as err:
            pytest.skip(f"Chromium not available: {err}")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.set_content(
                """<!doctype html><html><body style="margin:0">
                <tv-shell id="host"></tv-shell>
                <iframe id="frame" style="position:absolute;left:100px;top:200px;width:400px;height:200px;border:0"
                  srcdoc="<html><body style='margin:0'><button id='in-frame' data-focused='true' style='width:80px;height:30px'>Play</button></body></html>"></iframe>
                <script>
                  const host = document.getElementById('host');
                  const shadow = host.attachShadow({mode: 'open'});
                  shadow.innerHTML = `<div class="kbd">
                    <span>a</span><span>b</span><span>c</span><span>d</span><span>e</span><span>f</span>
                    <button aria-label="Shift">⇧</button>
                  </div>`;
                </script>
                </body></html>"""
            )
            page.wait_for_load_state("load")

            xml = page_source(lambda js: page.evaluate("(s) => new Function(s)()", js))
            root = etree.fromstring(xml.encode("utf-8"))
            play = root.find(".//iframe//button[@id='in-frame']")
            assert play is not None
            assert play.text == "Play"
            assert play.get("focused") == "true"
            assert play.get("bounds") == "[100,200][180,230]"
            assert root.find(".//tv-shell/template[@shadowrootmode='open']/div/button[@aria-label='Shift']") is not None

            focus_state = page.evaluate("([js, args]) => new Function(js).apply(null, args)", [_FOCUS_JS, [None, []]])
            assert focus_state["how"] == "data-focused"
            assert focus_state["text"] == "Play"
            assert focus_state["focused"] == [100, 200, 80, 30]

            key_found = page.evaluate(
                "([js, args]) => new Function(js).apply(null, args)",
                [_KEY_JS, [{"regex": "^(shift|⇧)$", "classes": True, "exact": False}, [], None]],
            )
            assert key_found[1] is True
            assert key_found[0] is not None
        finally:
            browser.close()
