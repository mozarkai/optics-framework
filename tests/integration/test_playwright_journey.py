"""Web journeys against a local fixture site in headless Playwright browsers."""

import asyncio
import contextlib
import functools
import csv
import http.client
import http.server
import io
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.common.decision_model import POPUP_HANDLING, Decider, Decision  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.optics_builder import OpticsBuilder  # noqa: E402
from optics_framework.helper.execute import run_project  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402
from tests.integration import network_checks  # noqa: E402
from tests.integration.network_shop import COOKIE, SECRET_KEY, SECRET_NUMBER, SECRET_VALUE, TICKET  # noqa: E402
from tests.units.fakes import ScriptedDecisionModel  # noqa: E402

pytestmark = pytest.mark.black_box


@pytest.fixture(autouse=True)
def _local_full_mcp(monkeypatch):
    from optics_framework.common import expose_api
    monkeypatch.setattr(expose_api, "server_reads_allowed", True)
    monkeypatch.setenv("OPTICS_MCP_TOOLSET", "full")


FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
STORE_URL = (FIXTURE / "index.html").as_uri()
JOURNEY_ENGINES = os.environ.get("OPTICS_TEST_PLAYWRIGHT_ENGINES", "chromium").split(",")
USER_AGENT_TOKENS = {"chromium": "Chrome/", "firefox": "Firefox/", "webkit": "Version/"}
TOUCH_PROFILES = [
    (engine, device)
    for engine, device in (("chromium", "Pixel 7"), ("webkit", "iPhone 15"))
    if engine in JOURNEY_ENGINES
]

CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
        element_timeout_ms: 3000
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
  - playwright_screenshot:
      enabled: true
"""


def _browser_config(engine, device=None):
    settings = f"        headless: true\n        browser: {engine}"
    if device is not None:
        settings += f"\n        device: {device}"
    return CONFIG.replace("        headless: true", settings)


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


@pytest.fixture(scope="module")
def full_chromium():
    """Skip where only the headless shell is installed: it names itself HeadlessChrome in its client hints."""
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True, channel="chromium")
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"the full Chromium build is not installed for Playwright: {e}")


def _project(tmp_path, steps, config=CONFIG, launch_url=STORE_URL):
    modules = [
        "module_name,module_step,param_1,param_2",
        f"Open Store,Launch App,{launch_url}",
        *(f"Journey,{step}" for step in steps),
        "Close Store,Close And Terminate App",
    ]
    files = {
        "config.yaml": config,
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": "\n".join(modules) + "\n",
        "test_data/elements.csv": ELEMENTS,
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(tmp_path)


TEST_CASES = """\
test_case,test_step
Suite Setup,Open Store
Shop,Journey
Suite Teardown,Close Store
"""

ELEMENTS = """\
Element_Name,Element_ID,Element_ID_2
email_field,Email,
password_field,"[data-testid=""password""]",
sign_in,#stale-sign-in-id,Sign in
welcome,#welcome,
orders_link,"role=link[name=""Orders""]",
orders_heading,text=Your orders,
"""


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_suite_replays_a_sign_in_journey(tmp_path, engine):
    browser_token = USER_AGENT_TOKENS[engine]
    project = _project(tmp_path, [
        f"Assert Presence,css=html[data-user-agent*='{browser_token}'],3",
        "Enter Text,${email_field},ava@example.com",
        "Enter Text,${password_field},@:secret",
        "Press Element,${sign_in}",
        "Assert Presence,${welcome}",
        "Validate Element,Welcome",
        "Press Element,${orders_link}",
        "Assert Presence,${orders_heading}",
        "Go Back",
        "Assert Presence,Sign in",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


def _strict_config(engine, strict):
    return _browser_config(engine) + f"strict_element_match: {str(strict).lower()}\n"


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_strict_element_match_tells_a_near_miss_from_the_label(tmp_path, engine):
    exact = _project(tmp_path / "exact", ["Assert Presence,text=Sign in,2"], config=_strict_config(engine, True))
    near = _project(tmp_path / "near", ["Assert Presence,text=Sign,2"], config=_strict_config(engine, True))
    loose = _project(tmp_path / "loose", ["Assert Presence,text=Sign,2"], config=_strict_config(engine, False))

    assert run_project(exact, use_printer=False) is True
    assert run_project(near, use_printer=False) is False
    assert run_project(loose, use_printer=False) is True


@pytest.mark.parametrize(("enabled", "failed", "devices"), [
    pytest.param(True, True, (), id="failure"),
    pytest.param(True, False, (), id="success"),
    pytest.param(False, True, (), id="disabled"),
    pytest.param(True, True, ("First", "Second"), id="multi-device-failure"),
])
def test_sdk_context_retains_traces_only_for_opted_in_failures(tmp_path, enabled, failed, devices):
    from contextlib import nullcontext

    from optics_framework.optics import Optics

    driver = {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {
        "headless": True, "trace_on_failure": enabled,
    }}}]}
    config = {"elements_sources": [], "execution_output_path": str(tmp_path)}
    if devices:
        config["devices"] = {device: driver for device in devices}
    else:
        config.update(driver)

    outcome = pytest.raises(RuntimeError, match="journey failed") if failed else nullcontext()
    with outcome, Optics(config) as optics:
        for device in devices or (None,):
            target = optics.device(device) if device else optics
            target.launch_app("about:blank")
        if failed:
            raise RuntimeError("journey failed")

    traces = set(tmp_path.glob("playwright-traces-*/trace.zip"))
    assert len(traces) == ((len(devices) or 1) if enabled and failed else 0)
    for trace in traces:
        with ZipFile(trace) as archive:
            assert archive.testzip() is None
    assert set(optics.run_artifact_paths) == traces
    assert optics.session_id is None


def test_a_browser_that_never_answers_close_still_ends_the_run(tmp_path, monkeypatch):
    async def never_answers(*args, **kwargs):
        await asyncio.Event().wait()

    real_new_page = playwright_api.BrowserContext.new_page

    async def stalled_cleanup_page(self, *args, **kwargs):
        # Stall clipboard clearing on teardown so both it and browser.close() consume half of
        # action_timeout_ms each, proving terminate() still leaves DRIVER_EXIT_S for pw.stop().
        if self.pages:
            await asyncio.Event().wait()
        return await real_new_page(self, *args, **kwargs)

    monkeypatch.setattr(playwright_api.Browser, "close", never_answers)
    monkeypatch.setattr(playwright_api.BrowserContext, "new_page", stalled_cleanup_page)
    config = CONFIG.replace("element_timeout_ms: 3000", "element_timeout_ms: 3000\n        action_timeout_ms: 2000")
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'clipboard.html').as_uri()}",
        "Press Element,Copy code",
        "Get Clipboard Text,store_as=copied",
    ], config=config)
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
@pytest.mark.parametrize(("detect", "query"), [
    pytest.param({"text_contains": ["Checkout notice Cookie preferences"]}, "", id="text"),
    pytest.param({"resource_id": "consent"}, "?collapse", id="zero-size-id"),
    pytest.param({"xpath": "boolean(//*[@id='consent'])"}, "", id="boolean-xpath"),
    pytest.param({"xpath": "//button[@id='dismiss']"}, "?collapse", id="clipped-child-xpath"),
    pytest.param(
        {"xpath": "contains(string(//body), 'Cookie preferences') and not(contains(string(//body), 'Archived notice'))"},
        "", id="boxless-text-xpath",
    ),
    pytest.param({"text_contains": ["Cookie preferences"]}, "?collapse", id="clipped-text"),
    pytest.param({"xpath": "//h1/text()[contains(., 'Checkout notice')]"}, "", id="tail-text-xpath"),
    pytest.param({"xpath": "//h1/span/text()[contains(., 'Cookie preferences')]"}, "", id="boxless-text-node-xpath"),
    pytest.param({"text_contains": ["Cookie preferences"]}, "?fade=ancestor", id="transparent-ancestor"),
    pytest.param({"text_contains": ["Cookie preferences"]}, "?fixed", id="fixed-dialog"),
    pytest.param({"xpath": "//html[@lang='en']//dialog[@id='consent']"}, "", id="document-xpath"),
])
def test_checkout_resumes_after_dismissing_a_popup(tmp_path, engine, detect, query):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'checkout-popup.html').as_uri()}{query}",
        "Assert Presence,#pay,1",
        "Press Element,#pay",
        "Assert Presence,#paid,1",
    ], config=_browser_config(engine))
    (tmp_path / "popup_rules.json").write_text(json.dumps([{
        "name": "Cookie consent",
        "detect": detect,
        "action": {"type": "tap", "target": "css=#consent #dismiss"},
    }]), encoding="utf-8")

    assert run_project(project, use_printer=False) is True


@pytest.fixture
def popup_driver(engine):
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {"browser": engine, "headless": True}})
    try:
        driver.launch_app()
        yield driver
    finally:
        driver.terminate()


def _read_popup_screen(driver):
    from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement

    source, _ = PlaywrightFindElement(driver).get_page_source()
    return driver.popup_screen(source)


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_popup_screen_matches_visible_popover_text_and_id(engine, popup_driver):
    from optics_framework.common.models import PopupDetect

    popup_driver.execute_script("html => { document.body.innerHTML = html; }", """
        <div style="opacity:0;overflow:hidden;height:0">
            <div id="consent" popover role="dialog"><h2>Cookie settings</h2></div>
        </div>
    """)
    for script, visible in (
        ("() => document.querySelector('#consent').showPopover()", True),
        ("() => { document.querySelector('#consent').style.opacity = '0'; }", False),
        ("() => { const popover = document.querySelector('#consent'); popover.style.opacity = ''; popover.hidePopover(); }", False),
    ):
        popup_driver.execute_script(script)
        screen = _read_popup_screen(popup_driver)
        assert screen.has_dialog() is visible
        assert bool(screen.matches(PopupDetect(resource_id="consent"))) is visible
        assert bool(screen.matches(PopupDetect(text_contains=["Cookie settings"]))) is visible


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_popup_screen_reports_the_last_visible_dialog_and_its_labels(engine, popup_driver):
    popup_driver.execute_script("html => { document.body.innerHTML = html; }", """
        <p id="section">Checkout</p>
        <div role="dialog"><h2>Background dialog</h2></div>
        <div id="front" aria-modal="true" aria-labelledby="section hidden title">
            <div style="position:fixed;top:200px">
                <h2 hidden id="hidden">Hidden heading</h2><h2 id="title">Cookie settings</h2>
            </div>
        </div>
        <div role="dialog" style="opacity:0"><h2>Transparent dialog</h2></div>
    """)
    screen = _read_popup_screen(popup_driver)
    assert screen.popup_title() == "Checkout Cookie settings"
    assert screen.popup_text() == "Cookie settings"

    popup_driver.execute_script("() => document.querySelector('#front').removeAttribute('aria-labelledby')")
    assert _read_popup_screen(popup_driver).popup_title() == "Cookie settings"


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
@pytest.mark.parametrize(("dialog", "ways_out"), [
    ('role="dialog"', ["Buy now", "Accept <b>all</b>", "Cookies"]),
    ("", ["Buy", "Buy now", "Accept <b>all</b>", "Cart", "Cookies"]),
], ids=["a declared dialog", "a plain overlay"])
def test_popup_screen_lists_what_could_close_it(engine, popup_driver, dialog, ways_out):
    popup_driver.execute_script("html => { document.body.innerHTML = html; }", f"""
        <h1>Cart</h1><button>Buy</button><button hidden>Hidden</button>
        <div {dialog}><h2>Cookies</h2><p>We and our 1,204 partners store and read cookies on this device.</p>
            <p>Ends soon. <a href="#">Buy now</a></p><p>Later<button hidden></button></p>
            <button>Accept <b>all</b></button><button aria-label="Close"><svg width="9" height="9"></svg></button></div>
    """)
    found = [way.label for way in _read_popup_screen(popup_driver).ways_out()]
    assert found[-1] == "key Escape"
    assert "tap Close (icon)" in found
    offered = [label.removeprefix("tap ") for label in found[:-1] if not label.endswith("(icon)")]
    assert offered[:len(ways_out)] == [re.sub("<[^>]+>", "", label) for label in ways_out]
    assert "Later" in offered
    assert "Ends soon. Buy now" not in offered


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
@pytest.mark.parametrize("control", [
    "<button>Close</button>", "<div>Close</div>", "<div>Close<span> offer</span></div>",
    '<button aria-label="Close"><svg width="9" height="9"></svg></button>',
    '<svg role="button" aria-label="Close" width="20" height="20"><rect width="20" height="20"/></svg>',
], ids=["a button", "a text", "a text beside another", "an icon", "an svg"])
def test_a_decision_model_closes_the_dialog_and_not_the_page_behind_it(tmp_path, monkeypatch, engine, control):
    class Closes(ScriptedDecisionModel):
        def decide(self, situation, options):
            return Decision((next(option.id for option in options if option.text.startswith("tap Close")),), "it closes the offer", "fake")

    monkeypatch.setattr(OpticsBuilder, "get_decider", lambda self: Decider({POPUP_HANDLING: Closes()}))
    (tmp_path / "offer.html").write_text(f"""<!doctype html><body>
        <noscript><button>Close</button><div>Close</div></noscript>
        <main onclick="this.remove()"><h1>Cart</h1>{control}</main>
        <div role="dialog"><h2>Offer</h2>{control}</div>
        <script>
            document.querySelector('[role=dialog] > :last-child').onclick = (event) => {{
                event.currentTarget.parentElement.remove();
                document.querySelector('main').insertAdjacentHTML('beforeend', '<button id="pay" onclick="this.id=`paid`">Pay</button>');
            }};
        </script>""", encoding="utf-8")
    project = _project(tmp_path, [
        f"Launch App,{(tmp_path / 'offer.html').as_uri()}",
        "Press Element,#pay",
    ], config=_browser_config(engine))

    assert run_project(project, use_printer=False) is True


def test_an_unrecognised_checkout_popup_reports_its_title(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'checkout-popup.html').as_uri()}",
        "Assert Presence,#pay,1",
    ])
    (tmp_path / "popup_rules.json").write_text(json.dumps([{
        "name": "Updates",
        "detect": {"resource_id": "updates"},
        "action": {"type": "none"},
        "then": "fail_step",
    }]), encoding="utf-8")

    assert run_project(project, use_printer=False) is False
    report = (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    assert "A popup with no rule is on screen" in report
    assert "Cookie preferences" in report


@pytest.mark.parametrize(("enabled", "passes", "teardown", "runner"), [
    pytest.param(False, False, True, "test_runner", id="off-test_runner"),
    pytest.param(True, True, True, "test_runner", id="pass-test_runner"),
    pytest.param(True, True, True, "pytest", id="pass-pytest"),
    pytest.param(True, False, True, "test_runner", id="fail-with-teardown-test_runner"),
    pytest.param(True, False, True, "pytest", id="fail-with-teardown-pytest"),
    pytest.param(True, False, False, "test_runner", id="fail-with-open-browser-test_runner"),
])
def test_browser_traces_are_retained_only_on_opted_in_failure(tmp_path, enabled, passes, teardown, runner):
    config = CONFIG.replace("        headless: true", "        headless: true\n        trace_on_failure: true") if enabled else CONFIG
    target = "Sign in" if passes else "#not-on-the-page"
    project = _project(tmp_path, [f"Assert Presence,{target},1"], config=config)
    if not teardown:
        (tmp_path / "test_cases" / "test_cases.csv").write_text(
            TEST_CASES.replace("Suite Teardown,Close Store\n", ""), encoding="utf-8",
        )

    if runner == "pytest" and not passes:
        from optics_framework.common.error import OpticsError

        with pytest.raises(OpticsError, match="Pytest execution failed"):
            run_project(project, runner=runner, use_printer=False)
    else:
        assert run_project(project, runner=runner, use_printer=False) is passes
    traces = list((tmp_path / "execution_output").glob("playwright-traces-*/trace.zip"))
    if enabled and not passes:
        (trace,) = traces
        with ZipFile(trace) as archive:
            assert archive.testzip() is None
            browser_events = [
                json.loads(line) for line in archive.read("trace.trace").decode("utf-8").splitlines()
            ]
        assert any(event.get("method") == "goto" and event.get("params", {}).get("url") == STORE_URL
                   for event in browser_events)
        assert any(event["type"] == "frame-snapshot" for event in browser_events)
    else:
        assert not traces


def test_trace_export_timeout_still_closes_the_browser(tmp_path, monkeypatch):
    from optics_framework.engines.drivers.playwright import Playwright

    browser_launch = playwright_api.BrowserType.launch
    context_tracing = playwright_api.BrowserContext.tracing.fget
    browsers = []
    stalled_exports = []

    async def record_browser(browser_type, **options):
        browser = await browser_launch(browser_type, **options)
        browsers.append(browser)
        return browser

    async def stall_export(**_options):
        stalled_exports.append(True)
        await asyncio.Future()

    def tracing_with_stalled_export(context):
        tracing = context_tracing(context)
        monkeypatch.setattr(tracing, "stop", stall_export)
        return tracing

    monkeypatch.setattr(playwright_api.BrowserType, "launch", record_browser)
    monkeypatch.setattr(playwright_api.BrowserContext, "tracing", property(tracing_with_stalled_export))
    monkeypatch.setattr(Playwright, "TRACE_EXPORT_TIMEOUT_S", 0.05, raising=False)
    config = CONFIG.replace(
        "        headless: true",
        "        headless: true\n        trace_on_failure: true",
    )
    project = _project(tmp_path, ["Assert Presence,Sign in,1"], config=config)

    assert run_project(project, use_printer=False) is True
    (browser,) = browsers
    assert stalled_exports == [True]
    assert not browser.is_connected()
    assert not list((tmp_path / "execution_output").glob("playwright-traces-*"))


# Neither page sets a meta viewport, so the phone profile zooms them out and taps by hand.
@pytest.mark.parametrize(("engine", "device", "page", "button", "webkit_reason"), [
    pytest.param("chromium", None, "covered.html", "Pay", "No tested point can receive a tap.", id="covered-chromium-None"),
    pytest.param("chromium", "Pixel 7", "covered.html", "Pay", "No tested point can receive a tap.", id="covered-chromium-Pixel 7"),
    *(
        [
            pytest.param("webkit", "iPhone 15", "orders.html", "Reorder", "The element is disabled.", id="disabled-webkit-iPhone 15"),
            pytest.param("webkit", "iPhone 15", "covered.html", "Pay", "No tested point can receive a tap.", id="covered-webkit-iPhone 15"),
        ]
        if "webkit" in JOURNEY_ENGINES
        else []
    ),
])
def test_pressing_a_button_that_cannot_take_the_press_fails(tmp_path, engine, device, page, button, webkit_reason):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / page).as_uri()}",
        f"Assert Presence,{button},3",
        f"Press Element,{button}",
    ], config=_browser_config(engine, device))
    assert run_project(project, use_printer=False) is False
    failures = json.loads((tmp_path / "execution_output" / "failed_steps_elements.json").read_text())
    assert [failure["step"] for failure in failures] == [f"Press Element ({button})"]
    if engine == "webkit":
        report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
        failed_press = report.find(".//kw[@name='Press Element'][@status='FAIL']")
        assert failed_press is not None
        assert webkit_reason in failed_press.attrib["message"]


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_the_report_shows_how_long_each_step_looked_with_each_strategy(tmp_path, cli, runner):
    project = _project(tmp_path, ["Press Element,${sign_in}", "Assert Presence,${welcome}", "Press Element,#not-on-the-page"])

    assert cli("execute", project, "--runner", runner, "--output", "none").returncode == 1
    report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
    found, asserted, missing = [kw for kw in report.iter("kw") if kw.get("name") in ("Press Element", "Assert Presence")]
    for kw in (found, asserted, missing):
        lookups = {lookup.get("strategy"): float(lookup.get("time")) for lookup in kw.findall("lookup")}
        assert "Text" in lookups
        # The pytest runner gives a step no elapsed. Elapsed has 2 decimals and each lookup 3, so allow for rounding.
        if kw.get("elapsed") is not None:
            assert sum(lookups.values()) <= float(kw.get("elapsed")) + 0.005 + 0.0005 * len(lookups)
    # #not-on-the-page never shows, so its lookup waits out element_timeout_ms.
    assert float(missing.find("lookup[@strategy='Text']").get("time")) >= 3.0
    assert (asserted.get("status"), missing.get("status")) == ("PASS", "FAIL")


def test_a_later_locator_with_an_undefined_variable_fails_only_on_its_own_try(tmp_path):
    reached = _project(tmp_path / "reached", ["Press Element,${row_button}", "Assert Presence,${welcome}"])
    unreached = _project(tmp_path / "unreached", ["Press Element,${row_button}"])
    for project, values in ((reached, "Sign in,css=#row-${missing}"), (unreached, "#gone,css=#row-${missing}")):
        with open(pathlib.Path(project) / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
            elements.write(f"row_button,{values}\n")

    assert run_project(reached, use_printer=False) is True
    assert run_project(unreached, use_printer=False) is False
    report = ElementTree.parse(pathlib.Path(unreached) / "execution_output" / "junit_output.xml")
    press = next(kw for kw in report.iter("kw") if kw.get("name") == "Press Element")
    assert (press.get("status"), press.get("code")) == ("FAIL", "E0403")


_PAID = "() => document.body.append(Object.assign(document.createElement('p'), {textContent: 'Paid'}))"


@pytest.mark.parametrize(("html", "values", "steps", "missed"), [
    pytest.param(
        # #pay shows a second after the disabled button.
        "<button disabled>Pay later</button><script>setTimeout(() => { const pay = document.createElement('button');"
        f" pay.id = 'pay'; pay.textContent = 'Pay now'; pay.onclick = {_PAID}; document.body.append(pay); }}, 1000);"
        "</script>",
        "css=#pay,css=#gone,Pay later", ["Press Element,${later}", "Assert Presence,Paid"], [], id="press",
    ),
    pytest.param(
        "<input disabled placeholder='Old email'><p id='typed'></p><script>setTimeout(() => {"
        " const field = document.createElement('input'); field.id = 'email';"
        " field.oninput = () => { document.getElementById('typed').textContent = 'Typed ' + field.value; };"
        " document.body.append(field); }, 1000);</script>",
        "css=#email,css=input[disabled]", ["Enter Text,${later},hello", "Assert Presence,Typed hello"], [], id="enter text",
    ),
    pytest.param(
        # #gone never shows, so the disabled button, enabled 2 s in, is pressed on its own try.
        f"<button id='later' disabled onclick=\"({_PAID})()\">Pay later</button><script>"
        "setTimeout(() => { document.getElementById('later').disabled = false; }, 2000);</script>",
        "css=#gone,Pay later", ["Press Element,${later}", "Assert Presence,Paid"], ["css=#gone"], id="its own try",
    ),
])
def test_a_later_locator_that_cannot_take_the_action_does_not_end_the_wait(tmp_path, html, values, steps, missed):
    # The waiting source is the only one, so no later lookup finds the element on its own.
    page = tmp_path / "page.html"
    page.write_text(html, encoding="utf-8")
    config = CONFIG.replace("  - playwright_page_source:" + chr(10) + "      enabled: true" + chr(10), "")
    project = _project(tmp_path, steps, config=config, launch_url=page.as_uri())
    with open(tmp_path / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
        elements.write(f"later,{values}" + chr(10))

    assert run_project(project, use_printer=False) is True
    # The first value passes late, on the ladder's second pass: a value listed after it is not one it was rescued from.
    report = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml")
    assert [miss.get("locator") for miss in report.iter("missed")] == missed


def test_a_repeated_press_that_failed_after_clicking_is_not_pressed_again(tmp_path):
    # The first click covers the button for 4 s, so the second click times out after the page counted one. No other
    # strategy may press the button again: the step fails with one click counted.
    page = tmp_path / "submit.html"
    page.write_text(
        "<button id='submit'>Submit</button><p id='count'>Clicked 0</p><script>let n = 0;"
        " document.getElementById('submit').onclick = () => { n += 1;"
        " document.getElementById('count').textContent = 'Clicked ' + n; if (n === 1) {"
        " const cover = Object.assign(document.createElement('div'), {style: 'position:fixed;inset:0'});"
        " document.body.append(cover); setTimeout(() => cover.remove(), 4000); } };</script>",
        encoding="utf-8",
    )
    project = _project(tmp_path, ["Press Element,css=#submit,2"], launch_url=page.as_uri())

    assert run_project(project, use_printer=False) is False
    (source,) = (tmp_path / "execution_output").glob("*failure_Shop.html")
    assert ">Clicked 1<" in source.read_text(encoding="utf-8")


def test_a_value_past_the_ladders_last_try_is_not_acted_on(tmp_path):
    # 3 fields times 10 words is 30 combinations; the ladder tries 20, so it never reaches the third field, the only
    # one on the page. A wait that a later value cuts short must not type into it either.
    page = tmp_path / "name.html"
    page.write_text(
        "<input id='name'><p id='typed'>Typed nothing</p><script>const field = document.getElementById('name');"
        " field.oninput = () => { document.getElementById('typed').textContent = 'Typed ' + field.value; };</script>",
        encoding="utf-8",
    )
    config = CONFIG.replace("element_timeout_ms: 3000", "element_timeout_ms: 200")
    project = _project(tmp_path, ["Enter Text,${field},${word}"], config=config, launch_url=page.as_uri())
    with open(tmp_path / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
        elements.write("field,#gone-1,#gone-2,css=#name" + chr(10) + "word,a,b,c,d,e,f,g,h,i,j" + chr(10))

    assert run_project(project, use_printer=False) is False
    (source,) = (tmp_path / "execution_output").glob("*failure_Shop.html")
    assert ">Typed nothing<" in source.read_text(encoding="utf-8")


def test_a_wait_for_another_match_index_does_not_cut_the_next_wait_short(tmp_path):
    # The ladder tries #a at index 1, then at index 0, before #b. Only one #a ever shows, 5 s after the page loads: the
    # index-1 try must not leave the index-0 try without its wait for #a.
    page = tmp_path / "late.html"
    page.write_text(
        "<p id='done'>Not pressed</p><script>setTimeout(() => { const a = document.createElement('button');"
        " a.id = 'a'; a.textContent = 'A'; a.onclick = () => { document.getElementById('done').textContent = 'Pressed'; };"
        " document.body.append(a); }, 5000);</script>",
        encoding="utf-8",
    )
    project = _project(tmp_path, ["Press Element,${late},1,0,0,${at}", "Assert Presence,Pressed"], launch_url=page.as_uri())
    with open(tmp_path / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
        elements.write("late,css=#a,css=#b" + chr(10) + "at,1,0" + chr(10))

    assert run_project(project, use_printer=False) is True


def test_a_later_value_is_not_pressed_before_the_elements_other_index(tmp_path):
    # One #a and two .b buttons, tried at index 1 and then 0. The ladder presses #a at index 0 before it tries .b, so
    # no wait for the second #a may end on the second .b and press it.
    page = tmp_path / "buttons.html"
    page.write_text(
        "<p id='pressed'>None</p><script>const shown = document.getElementById('pressed');"
        " for (const [id, cls, name] of [['a', '', 'A'], ['', 'b', 'B1'], ['', 'b', 'B2']]) {"
        " const button = Object.assign(document.createElement('button'), {textContent: name});"
        " if (id) button.id = id; if (cls) button.className = cls;"
        " button.onclick = () => { shown.textContent = 'Pressed ' + name; }; document.body.append(button); }</script>",
        encoding="utf-8",
    )
    project = _project(tmp_path, ["Press Element,${button},1,0,0,${at}", "Assert Presence,Pressed A"], launch_url=page.as_uri())
    with open(tmp_path / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
        elements.write("button,css=#a,css=.b" + chr(10) + "at,1,0" + chr(10))

    assert run_project(project, use_printer=False) is True


def test_a_later_locator_outside_the_aoi_does_not_end_the_wait(tmp_path):
    # The heading is on the page from the start, above the area; the welcome link shows inside it a second after
    # Sign in. A later value is checked on the whole screen, so the heading must not end the link's wait.
    project = _project(tmp_path, [
        "Enter Text,${password_field},secret",
        "Press Element,Sign in",
        "Press Element,${welcome_link},aoi_y=25,aoi_height=75",
        "Assert Presence,${orders_heading}",
    ])
    with open(tmp_path / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
        elements.write("welcome_link,css=#welcome a,css=h1\n")

    assert run_project(project, use_printer=False) is True


def test_a_dropdown_option_that_is_also_one_of_its_locators_is_not_pressed_through_them(tmp_path):
    # The option shows 4 s after the menu opens, past the 3 s check, so the keyword presses it with a wait of its own.
    # The option's text is also one of the dropdown's locators, but its press is not one of the step's lookups of the
    # dropdown: it must not take the dropdown's other locators, so the visible backup button is never pressed.
    page = tmp_path / "menu.html"
    page.write_text(
        "<p id='done'>Nothing chosen</p><button id='backup-toggle'>Backup</button>"
        "<button id='menu-toggle'>Menu</button><script>const done = document.getElementById('done');"
        " document.getElementById('backup-toggle').onclick = () => { done.textContent = 'Pressed backup'; };"
        " document.getElementById('menu-toggle').onclick = () => setTimeout(() => {"
        " const choice = Object.assign(document.createElement('button'), {textContent: 'Choice'});"
        " choice.onclick = () => { done.textContent = 'Chose Choice'; }; document.body.append(choice); }, 4000);</script>",
        encoding="utf-8",
    )
    config = CONFIG.replace("  - playwright_page_source:" + chr(10) + "      enabled: true" + chr(10), "")
    config = config.replace("  - playwright_screenshot:" + chr(10) + "      enabled: true" + chr(10), "")
    project = _project(tmp_path, ["Select Dropdown Option,${menu},text=Choice", "Assert Presence,Chose Choice"],
                       config=config, launch_url=page.as_uri())
    with open(tmp_path / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
        elements.write("menu,css=#menu-toggle,text=Choice,css=#backup-toggle" + chr(10))

    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_a_step_that_passes_on_a_later_value_names_the_value_that_missed(tmp_path, cli, runner):
    project = _project(
        tmp_path,
        [
            "Press Element,${sign_in}", "Validate Screen,${gone},1", "Validate Screen,${half_there},1,all",
            "Assert Presence,elements=${welcome_banner},timeout_str=2",
            "Run Loop,Check Banner,1",
        ],
        config=CONFIG + "file_log: true\n",
    )
    with open(tmp_path / "test_data" / "elements.csv", "a", encoding="utf-8") as elements:
        elements.write(
            "gone,#not-on-the-page,#not-there-either\nhalf_there,Sign in|//missing-one,Sign in|//missing-two\n"
            "welcome_banner,@:#stale-welcome-id,#welcome\n"
            "stale_part,stale-banner-id\nbanner,#${stale_part},#welcome\n")
    with open(tmp_path / "modules" / "modules.csv", "a", encoding="utf-8") as modules:
        modules.write("Check Banner,Assert Presence,${banner},2\n")

    result = cli("execute", project, "--runner", runner, "--output", "plain")

    assert result.returncode == 0
    output = tmp_path / "execution_output"
    report = ElementTree.parse(output / "junit_output.xml")
    pressed, validated, half_there, asserted = [
        kw for kw in report.iter("kw") if kw.get("name") in ("Press Element", "Validate Screen", "Assert Presence")]
    assert pressed.get("fallback") == "true"
    rescue = pressed.find("fallback")
    assert rescue.attrib == {"element": "sign_in", "locator": "Sign in", "position": "2", "of": "2"}
    missed = rescue.find("missed")
    assert (missed.get("locator"), missed.get("position"), missed.get("code")) == ("#stale-sign-in-id", "1", "E0201")
    assert 0 < float(missed.get("time"))
    # Validate Screen passes without raising when no value of ${gone} is on the page, or, under rule=all, only the text
    # of each value of ${half_there} is, so no value of either passed.
    assert (validated.get("fallback"), half_there.get("fallback")) == (None, None)
    # A named param's values arrive as elements=<value>, and still name their element.
    assert (asserted.find("fallback").get("element"), asserted.find("fallback/missed").get("locator")) == ("welcome_banner", "@:****")
    # The step inside Run Loop runs its own ladder; its rescue shows on the Run Loop keyword, under its own element.
    # Its first value is looked for as #stale-banner-id, and reported as written in the elements file.
    looped = next(kw for kw in report.iter("kw") if kw.get("name") == "Run Loop").find("fallback")
    assert (looped.get("element"), looped.find("missed").get("locator")) == ("banner", "#${stale_part}")
    assert "${sign_in} passed on 'Sign in' (locator 2 of 2) after '#stale-sign-in-id' missed" in result.stdout
    log = (output / "execution_logs.log").read_text(encoding="utf-8")
    assert "Locator health: ${sign_in} passed on 'Sign in' in 1 of 1 step; '#stale-sign-in-id' missed every time" in log
    assert "Put 'Sign in' first, or fix '#stale-sign-in-id'." in log
    assert "Locator health: ${welcome_banner} passed on '#welcome' in 1 of 1 step; '@:****' missed every time" in log
    assert "${gone}" not in log
    assert "${half_there}" not in log
    for text in (result.stdout, log, (output / "junit_output.xml").read_text(encoding="utf-8")):
        assert "stale-welcome-id" not in text


def test_typing_into_a_caption_reaches_the_field_it_names(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'fields.html').as_uri()}",
        "Enter Text,Mobile Number,9876543210",
        "Enter Text,text=First Name,John",
        "Enter Text,Last Name,Doe",
        "Assert Presence,text=9876543210/John/Doe,2",
    ])

    assert run_project(project, use_printer=False) is True


def test_a_dropdown_caption_chooses_in_the_select_it_labels(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'state.html').as_uri()}",
        "Select Dropdown Option,Size,Large",
        "Get Text,css=#size,store_as=chosen",
        "Assert Equality,${chosen},Large",
    ])
    assert run_project(project, use_printer=False) is True


def test_a_suite_acts_inside_nested_iframes(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'frames.html').as_uri()}",
        "Enter Text,Card number,4242",
        # The top document wins a text both it and a frame hold; frame= picks the frame's.
        "Press Element,Pay now",
        "Assert Presence,Top pay pressed,2",
        "Press Element,frame=#checkout >> Pay now",
        "Assert Presence,Paid with 4242,2",
        "Press Element,Accept terms",
        "Assert Presence,Terms accepted,2",
    ])

    assert run_project(project, use_printer=False) is True


def test_assert_text_reads_a_field_and_fails_on_a_wrong_value(tmp_path):
    fields = (FIXTURE / "fields.html").as_uri()
    steps = [f"Launch App,{fields}", "Enter Text,Mobile Number,9876543210"]
    right = _project(tmp_path / "right", [*steps, 'Assert Text,css=input[type="tel"],9876543210,2'])
    wrong = _project(tmp_path / "wrong", [*steps, 'Assert Text,css=input[type="tel"],1234567890,2'])

    assert run_project(right, use_printer=False) is True
    assert run_project(wrong, use_printer=False) is False


def test_visibility_fails_for_an_element_its_parent_clips(tmp_path):
    orders = (FIXTURE / "orders.html").as_uri()
    visible = _project(tmp_path / "visible", [f"Launch App,{orders}", "Assert Visibility,Your orders,2"])
    clipped = _project(tmp_path / "clipped", [f"Launch App,{orders}", "Assert Visibility,Gift wrap,2"])
    assert run_project(visible, use_printer=False) is True
    assert run_project(clipped, use_printer=False) is False


@pytest.fixture
def site_headers():
    """A local site and the identity headers every request to it carried."""
    received: list[dict[str, str]] = []

    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            received.append({name.lower(): value for name, value in self.headers.items()})
            body = b"<html><body><h1>Welcome</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", received
    server.shutdown()
    server.server_close()


def test_a_headless_browser_does_not_call_itself_headless_to_the_site(tmp_path, site_headers, full_chromium):
    url, received = site_headers
    project = _project(tmp_path, [f"Launch App,{url}", "Assert Presence,Welcome,2"])

    assert run_project(project, use_printer=False) is True
    identity = [(name, value) for request in received for name, value in request.items() if name in ("user-agent", "sec-ch-ua")]
    assert {name for name, _ in identity} == {"user-agent", "sec-ch-ua"}
    assert not [value for _, value in identity if "headless" in value.lower()]


def test_a_headless_run_falls_back_to_the_headless_shell_where_new_headless_cannot_start(tmp_path, monkeypatch, site_headers):
    url, received = site_headers
    launched = []
    launch = playwright_api.BrowserType.launch

    async def launch_without_new_headless(self, **options):
        launched.append(options.get("channel"))
        if options.get("channel") == "chromium":
            raise playwright_api.Error("Executable doesn't exist")
        return await launch(self, **options)

    monkeypatch.setattr(playwright_api.BrowserType, "launch", launch_without_new_headless)
    project = _project(tmp_path, [f"Launch App,{url}", "Assert Presence,Welcome,2"])

    assert run_project(project, use_printer=False) is True
    assert launched == ["chromium", None]
    assert "headless" not in received[-1]["user-agent"].lower()


def _has_a_tab(port: int) -> bool:
    """Whether the browser on port lists a tab: Chromium opens its debugging port before its first tab."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", "/json/list")
        return any(target.get("type") == "page" for target in json.loads(connection.getresponse().read()))
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


@pytest.fixture
def remote_headless_chromium(tmp_path, full_chromium):
    """A headless Chromium started on its own, and the debugging url a remote browser entry points at."""
    async def executable():
        async with playwright_api.async_playwright() as pw:
            return pw.chromium.executable_path

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    browser = subprocess.Popen(
        [asyncio.run(executable()), "--headless=new", "--no-sandbox", f"--remote-debugging-port={port}",
         f"--user-data-dir={tmp_path / 'remote-profile'}", "--use-mock-keychain", "--password-store=basic", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            if _has_a_tab(port):
                break
            time.sleep(0.1)
        else:
            if os.environ.get("CI"):
                pytest.fail("a headless Chromium would not open its debugging port and first tab")
            pytest.skip("a headless Chromium would not open its debugging port and first tab")
        yield f"http://127.0.0.1:{port}"
    finally:
        browser.terminate()
        try:
            browser.wait(timeout=10)
        except subprocess.TimeoutExpired:
            browser.kill()
            browser.wait()


def test_a_remote_headless_browser_keeps_the_user_agent_it_reports(tmp_path, site_headers, remote_headless_chromium):
    url, received = site_headers
    config = CONFIG.replace("      enabled: true\n      capabilities:", f"      enabled: true\n      url: {remote_headless_chromium}\n      capabilities:", 1)
    project = _project(tmp_path, [f"Launch App,{url}", "Assert Presence,Welcome,2"], config=config)

    assert run_project(project, use_printer=False) is True
    assert "HeadlessChrome" in received[-1]["user-agent"]


async def test_mcp_filters_elements_by_types_named_in_one_string():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server()) as client:
        session_id = await _core_session(client, "index.html")
        try:
            async def tags(filter_config):
                result = await client.call_tool(
                    "get_interactive_elements", {"session_id": session_id, "filter_config": filter_config}
                )
                # An empty list comes back with no content.
                return sorted(el["xpath"] for el in json.loads(result.content[0].text)) if result.content else []

            buttons = await tags("buttons")
            # An MCP tool argument is a string, so the types arrive as "buttons" or "buttons,inputs".
            assert buttons
            assert buttons == await tags('["buttons"]')
            assert await tags("buttons, inputs") == sorted(buttons + await tags("inputs"))
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_one_scroll_moves_the_page_one_screen(tmp_path, engine):
    # Rows are 100 px tall in an 800 px window, so Row 10 is on the second screen only.
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'screen_rows.html').as_uri()}",
        "Scroll,down",
        "Assert Visibility,Row 10,2",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize(("context", "status", "says"), [
    ("existing", 400, "context: existing reads the console of every tab"),
    ("new", 200, "checkout failed"),
])
def test_serve_gives_a_remote_caller_the_console_of_its_own_context_only(
        monkeypatch, fixture_site, remote_headless_chromium, context, status, says):
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "127.0.0.1")
    monkeypatch.setenv("OPTICS_BROWSER_ALLOWED_HOSTS", "localhost")

    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"url": remote_headless_chromium, "capabilities": {"context": context}}}],
            "elements_sources": ["playwright_find_element"],
        })
        assert started.status_code == 200, started.text
        action = f"/v1/sessions/{started.json()['session_id']}/action"
        try:
            for keyword, params in (("Launch App", [f"{fixture_site}/console.html"]), ("Assert Presence", ["Console ready"])):
                ran = client.post(action, json={"mode": "keyword", "keyword": keyword, "params": params})
                assert ran.status_code == 200, ran.text
            read = client.post(action, json={"mode": "keyword", "keyword": "Get Logs", "params": ["error"]})
        finally:
            client.delete(f"/v1/sessions/{started.json()['session_id']}/stop")

    assert read.status_code == status, read.text
    assert says in read.text


GENERATED_TOKEN = "orange-kite-41"


@pytest.mark.parametrize("framework", ["pytest", "robot"])
def test_a_generated_suite_keeps_what_a_step_stores(tmp_path, framework):
    if framework == "robot":
        pytest.importorskip("robot")
    from optics_framework.helper.generate import generate_test_file

    project, out = tmp_path / "shop", tmp_path / "out"
    steps = [
        f"Launch App,{(FIXTURE / 'console.html').as_uri()}",
        "Assert Presence,Console ready",
        "Get Logs,level=error,contains=checkout,store_as=errors",
        "Evaluate,${hit},'checkout failed' in errors",
        "Assert Equality,${hit},True",
        "Get Logs,level=error,contains=cart,store_as=quiet",
        "Assert Equality,${quiet},[]",
        # The token is built in the page, so it appears in no file but the logs a leak would write.
        "Execute Script,() => 'orange-' + 'kite-' + (6 * 7 - 1),store_as=api_token",
        "Evaluate,${live},'kite' in api_token",
        "Assert Equality,${live},True",
        # Robot assigns a whole-value read to a variable of its own, which it writes to output.xml and log.html.
        "Evaluate,${expected},'orange-kite-' + '4' + '1'",
        "Assert Equality,${api_token},${expected}",
    ]
    files = {
        "config.yaml": "driver_sources:\n  - playwright:\n      enabled: true\n      capabilities:\n        headless: true\n"
                       "elements_sources:\n  - playwright_find_element:\n      enabled: true\n",
        "test_cases.csv": "test_case,test_step\nShop,Journey\n",
        "modules.csv": "module_name,module_step,param_1,param_2,param_3\n" + "".join(f"Journey,{step}\n" for step in steps),
        "elements.csv": "Element_Name,Element_ID\n",
    }
    for name, content in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(content, encoding="utf-8")

    generate_test_file(str(project), framework=framework)
    suite = project / "generated" / "Tests" / f"test_shop.{'py' if framework == 'pytest' else 'robot'}"
    logging = {"log_level": "DEBUG", "file_log": True, "execution_output_path": str(out)}
    if framework == "pytest":
        command = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", str(suite)]
        env = {**os.environ, "TEST_SESSION_ENV_VARIABLES": json.dumps(logging)}
    else:
        # The generated Robot setup reads its config from this variable alone.
        config = {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
                  "elements_sources": [{"playwright_find_element": {"enabled": True}}], **logging}
        command = ["-m", "robot", "--outputdir", str(out), "--variable", f"OPTICS_CONFIG_JSON:{json.dumps(config)}", str(suite)]
        env = dict(os.environ)
    ran = subprocess.run([sys.executable, *command], capture_output=True, text=True, timeout=180, env=env, cwd=project)

    assert ran.returncode == 0, ran.stdout + ran.stderr
    internal = (out / "internal_logs.log").read_text(encoding="utf-8")
    assert "Script execution result: ****" in internal
    written = [internal, ran.stdout, ran.stderr, *(path.read_text(errors="replace") for path in [*out.glob("*.xml"), *out.glob("*.html")])]
    assert not [text for text in written if GENERATED_TOKEN in text]


async def test_mcp_session_offers_unique_locators_for_the_suite():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool(
            "start_session", {"driver": "playwright", "capabilities": {"headless": True}}
        )
        session_id = started.content[0].text.split()[1]
        try:
            await client.call_tool(
                "launch_app", {"session_id": session_id, "app_identifier": STORE_URL}
            )
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            compact = json.loads(resource[0].text)
            locators = {el["label"]: el.get("loc") for el in compact}

            assert locators["Email"] == "css=#email"
            assert locators["Password"] == 'css=[data-testid="password"]'
            # The full list that screenshot inspectors read has the same rows and locators.
            screen = await client.read_resource(f"optics://session/{session_id}/screen_elements")
            full = json.loads(screen[0].text)["elements"]
            assert len(full) == len(compact)
            assert {el.get("loc") for el in full} == {el.get("loc") for el in compact}

            for element, text in ((locators["Email"], "ava@example.com"), ("Password", "secret")):
                await client.call_tool(
                    "enter_text", {"session_id": session_id, "element": element, "text": text}
                )
            await client.call_tool("press_element", {"session_id": session_id, "element": "Sign in"})
            await client.call_tool(
                "assert_presence", {"session_id": session_id, "elements": "Welcome, ava@example.com"}
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


@pytest.fixture
def fixture_port():
    """The port of the fixture site served on 127.0.0.1; localhost on the same port is another site."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(SimpleHTTPRequestHandler, directory=FIXTURE))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


@pytest.fixture
def cross_origin_frames(fixture_port):
    """frames.html on 127.0.0.1 with its checkout frame on localhost, another site, so Chromium runs it out of process."""
    return f"http://127.0.0.1:{fixture_port}/frames.html?checkout=http://localhost:{fixture_port}/frame_checkout.html"


async def test_mcp_lists_and_taps_elements_inside_cross_origin_iframes(cross_origin_frames):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server()) as client:
        started = await client.call_tool("start_session", {"driver": "playwright", "capabilities": {"headless": True}})
        session_id = started.content[0].text.split()[1]
        try:
            await client.call_tool("launch_app", {"session_id": session_id, "app_identifier": cross_origin_frames})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Accept terms"})
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            rows = {(el["label"], el.get("loc", "").startswith("frame=")): el for el in json.loads(resource[0].text)}
            checkout, frame_pay, terms = rows[("Checkout", False)], rows[("Pay now", True)], rows[("Accept terms", True)]

            # The nested iframe's title holds " >> ", so its frame step must keep the quoted selector whole.
            assert terms["loc"].startswith('frame=css=#checkout >> frame=css=iframe[title="Terms >> conditions"] >> ')
            screen = await client.read_resource(f"optics://session/{session_id}/screen_elements")
            framed = [el for el in json.loads(screen[0].text)["elements"] if el.get("loc", "").startswith("frame=")]
            # An xpath is unique only in its own document, so a frame row's carries its frame steps too.
            assert framed
            assert all(el["xpath"].startswith("frame=css=#checkout >> ") for el in framed)
            left, top, right, bottom = checkout["bounds"]
            for row in (frame_pay, terms):
                x1, y1, x2, y2 = row["bounds"]
                assert left <= x1 < x2 <= right
                assert top <= y1 < y2 <= bottom

            await client.call_tool("press_element", {"session_id": session_id, "element": frame_pay["loc"]})
            await client.call_tool("press_element", {"session_id": session_id, "element": terms["loc"]})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Paid with"})
            await client.call_tool("assert_presence", {"session_id": session_id, "elements": "Terms accepted"})
            source = await client.read_resource(f"optics://session/{session_id}/source")
            assert "Terms accepted" in source[0].text
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


async def test_mcp_lists_and_acts_on_elements_inside_shadow_roots():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server()) as client:
        session_id = await _core_session(client, "shadow.html")
        try:
            resource = await client.read_resource(f"optics://session/{session_id}/elements")
            elements = json.loads(resource[0].text)
            rows = [(el["label"], el.get("loc")) for el in elements]

            # Playwright's css reaches into open shadow roots and its xpath does not, so each row gets
            # a css locator that only its element matches across every root: two "Apply" buttons need their host.
            assert ("Summer sale", "css=#summer h2") in rows
            assert ("Apply", "css=#summer button.apply") in rows
            assert ("Apply", "css=#winter button.apply") in rows
            assert ("Coupon code", 'css=input[placeholder="Coupon code"]') in rows
            assert ("Pay now", 'css=[data-testid="pay"]') in rows
            # Each root is its own tree: a label names the field beside it, and the host's text
            # does not swallow the root's own heading.
            assert ("First name", "css=#first #field") in rows
            assert ("Last name", "css=#last #field") in rows
            assert "Details" in [label for label, _ in rows]
            # A host that clips its root hides what lies outside it, and so does a box that clips a slot.
            assert [el.get("offscreen") for el in elements if el["label"] == "Clipped"] == [True]
            assert [el.get("offscreen") for el in elements if el["label"] == "Slotted"] == [True]
            # A light element whose test id a shadow element shares gets another locator: css matches both.
            assert ("Save draft", 'css=save-bar [data-testid="save"]') in rows
            assert ("Save", "xpath=//button[normalize-space()='Save']") in rows

            # The full list gives a shadow element its css locator, not an xpath that cannot enter its
            # root, and numbers a light element's xpath among light elements only.
            screen = await client.read_resource(f"optics://session/{session_id}/screen_elements")
            full = json.loads(screen[0].text)["elements"]
            xpaths = {el["text"]: el["xpath"] for el in full}
            assert xpaths["Save draft"] == 'css=save-bar [data-testid="save"]'
            assert xpaths["Save"] == '//button[@data-testid="save"]'
            assert not [el["xpath"] for el in full if "/template/" in el["xpath"] and "name=" not in el["xpath"]]
            # An xpath reads only light text, so a host's xpath leaves out its root's text.
            assert "Details" not in xpaths["Summary"]
            # A host's light text still counts, so the plain div with the same text is numbered after it.
            assert [el["xpath"] for el in full if el["text"] == "Heads up"][1] == '(//div[normalize-space(.)="Heads up"])[2]'
            # An xpath whose attribute value holds "/template/" still names a light element.
            assert ("Odd name", 'css=input[name="/template/"]') in rows
            # The page source, as failure dumps and the source resource read it, holds the shadow roots.
            source = await client.read_resource(f"optics://session/{session_id}/source")
            assert '<template shadowrootmode="open">' in json.loads(source[0].text)["page_source"]

            async def run(tool, **params):
                await client.call_tool(tool, {"session_id": session_id, **params})

            await run("press_element", element="css=#winter button.apply")
            await run("assert_presence", elements="Winter sale applied")
            await run("enter_text", element='css=input[placeholder="Coupon code"]', text="SAVE10")
            await run("press_element", element='css=[data-testid="pay"]')
            await run("assert_presence", elements="Paid with SAVE10")
            await run("press_element", element="xpath=//button[normalize-space()='Save']")
            await run("assert_presence", elements="Draft saved")
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})


def test_filtered_list_reads_a_shadow_buttons_text_from_its_own_tree(tmp_path):
    from optics_framework import Optics
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
        "elements_sources": [{"playwright_page_source": {"enabled": True}}],
        "execution_output_path": str(tmp_path),
    })
    try:
        optics.launch_app((FIXTURE / "shadow.html").as_uri())
        buttons = optics.get_interactive_elements(["buttons"])
    finally:
        optics.quit()
    # The browser cannot reach a shadow button by xpath, so its text comes from the parsed tree.
    assert "Save draft" in [el["text"] for el in buttons]


async def _core_session(client, page, **capabilities):
    started = await client.call_tool(
        "start_session",
        {"driver": "playwright", "app": (FIXTURE / page).as_uri(), "capabilities": {"headless": True, **capabilities}},
    )
    return started.content[0].text.split()[1]


async def test_mcp_tap_waits_through_a_blank_sign_in_hop():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "sign_in.html")
        try:
            tapped = await client.call_tool(
                "tap", {"target": "Continue with Microsoft", "expect_present": ["Settings"]}
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert "· verified: pass" in tapped.content[0].text
    assert '"Settings"' in tapped.content[0].text


async def test_mcp_session_exports_as_a_trajectory_with_its_screens_and_no_typed_password():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "index.html")
        try:
            rows = (await client.call_tool("observe", {})).content[0].text.splitlines()
            email, password = (next(r.split()[0] for r in rows if f'"{name}"' in r and "input" in r) for name in ("Email", "Password"))
            await client.call_tool("type_text", {"target": email, "text": "ada@example.com"})
            await client.call_tool("type_text", {"target": password, "text": 'hunter2"pass'})
            await client.call_tool("tap", {"target": "Sign in", "expect_present": ["Wrong password"]})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})
        read = await client.read_resource(f"optics://session/{session_id}/trajectory")
    document = json.loads(read[0].text)
    steps = document["steps"]

    assert [s["step_id"] for s in steps] == list(range(1, len(steps) + 1))
    assert [s["tool_calls"][-1]["function_name"] for s in steps] == ["launch_app", "enter_text", "enter_text", "press_element"]
    assert "Wrong password" in steps[-1]["observation"]["results"][0]["content"]
    assert "hunter2" not in read[0].text


async def test_mcp_offers_and_taps_an_option_a_script_handles():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "settings.html")
        try:
            seen = await client.call_tool("observe", {"query": "No meetings"})
            row = seen.content[0].text.splitlines()[1]
            tapped = await client.call_tool("tap", {"target": row.split()[0], "expect_present": ["Picked No meetings"]})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert '"No meetings" [tap]' in row
    assert "· verified: pass" in tapped.content[0].text


async def test_mcp_ref_of_a_repeated_label_is_not_tapped_on_a_different_row():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.common import expose_api
    from optics_framework.helper.mcp_server import build_server

    def delete_refs(seen) -> list[str]:
        return [line.split()[0] for line in seen.content[0].text.splitlines() if '"Delete"' in line]

    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "files.html")
        try:
            _alpha, bravo, _charlie = delete_refs(await client.call_tool("observe", {"query": "Delete"}))
            # The page changes with no action of the session, as a live page does: a note shifts the list, then the list sorts itself.
            page = expose_api.session_manager.get_session(session_id).driver.active_instance
            await asyncio.to_thread(page.execute_script, "synced()")
            shifted = await client.call_tool("tap", {"target": bravo, "expect_present": ["Deleted Bravo"]})
            alpha, _bravo, _charlie = delete_refs(await client.call_tool("observe", {"query": "Delete"}))
            await asyncio.to_thread(page.execute_script, "newestFirst()")
            moved = await client.call_tool("tap", {"target": alpha}, raise_on_error=False)
            after = await client.call_tool("observe", {"query": "Deleted"})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert "· verified: pass" in shifted.content[0].text
    assert 'p "Synced"' in shifted.content[0].text
    assert moved.is_error
    assert f'{alpha} ("Delete" button) is not on the current screen' in moved.content[0].text
    assert '"Deleted Bravo"' in after.content[0].text


async def test_mcp_get_logs_shows_the_newest_lines_when_the_reply_is_cut():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "settings.html")
        try:
            await client.call_tool("run_keyword", {"keyword": "execute_script", "params": {
                "script": "for (let i = 0; i < 99; i++) console.warn('noise ' + i + ' ' + 'x'.repeat(60));"
                          " console.error('checkout crashed')",
            }})
            ran = await client.call_tool("run_keyword", {"keyword": "get_logs", "params": {"level": "warning"}})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    text = ran.content[0].text
    head = next(line for line in text.splitlines() if line.startswith("result: "))
    rows = [line for line in text.splitlines() if line.startswith("  ") and " console: " in line]
    assert head.startswith("result: 100 log lines, oldest first; the newest ")
    assert rows[-1].endswith(" error console: checkout crashed")
    assert not any(": noise 0 " in row for row in rows)


async def test_mcp_rows_show_what_a_field_holds_but_never_a_password():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "state.html")
        try:
            typed = await client.call_tool("type_text", {"target": "css=#city", "text": "Paris"})
            secret = await client.call_tool("type_text", {"target": "css=#pin", "text": "hunter2"})
            ticked = await client.call_tool("tap", {"target": "css=#terms"})
            seen = await client.call_tool("observe", {})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert '= "Paris"' in typed.content[0].text
    assert "hunter2" not in secret.content[0].text + seen.content[0].text
    assert "(filled)" in secret.content[0].text
    assert 'input "Accept terms" [tap,toggle] (checked)' in ticked.content[0].text
    assert '= "Small"' in seen.content[0].text


async def test_mcp_selects_only_options_of_the_native_list():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "state.html", element_timeout_ms=700)
        try:
            chosen = await client.call_tool(
                "run_keyword", {"keyword": "select_dropdown_option", "params": {"element": "css=#size", "option": "Large"}},
            )
            missing = await client.call_tool(
                "run_keyword",
                {"keyword": "select_dropdown_option", "params": {"element": "css=#size", "option": "Size guide"}},
                raise_on_error=False,
            )
            seen = await client.call_tool("observe", {})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert '= "Large"' in chosen.content[0].text
    assert missing.is_error
    assert "E0201" in missing.content[0].text
    assert '= "Large"' in seen.content[0].text
    assert 'button "Size guide"' in seen.content[0].text


async def test_mcp_batch_runs_steps_in_order_and_stops_at_the_first_failure():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "state.html")
        try:
            filled = await client.call_tool("batch", {"steps": [
                {"tool": "type_text", "target": "css=#city", "text": "Paris"},
                {"tool": "tap", "target": "css=#terms"},
                {"tool": "press_key", "key": "Tab"},
            ]})
            stopped = await client.call_tool("batch", {"steps": [
                {"tool": "tap", "target": "css=#missing"},
                {"tool": "type_text", "target": "css=#city", "text": "Rome"},
            ]}, raise_on_error=False)
            seen = await client.call_tool("observe", {})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    text = filled.content[0].text
    assert not filled.is_error
    assert [line.split(" -> ")[1].split()[0] for line in text.splitlines() if " -> " in line] == ["ok"] * 3
    assert '= "Paris"' in text
    assert "(checked)" in text
    assert stopped.is_error
    assert "stopped: 2 of 2 steps did not pass" in stopped.content[0].text
    assert "Rome" not in seen.content[0].text


def test_stopping_serve_closes_its_browsers():
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api

    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
            "elements_sources": ["playwright_find_element"],
        })
        assert started.status_code == 200, started.text
        browser = expose_api.session_manager.get_session(started.json()["session_id"]).driver.active_instance._browser
        assert browser.is_connected()

    assert not browser.is_connected()


# A page without a meta viewport is zoomed out to fit the phone.
@pytest.mark.parametrize("page", ["phone.html", "desktop_site.html"])
@pytest.mark.parametrize("engine,device", TOUCH_PROFILES)
def test_a_phone_profile_taps_and_scrolls_with_touch(tmp_path, page, engine, device):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / page).as_uri()}",
        "Assert Presence,Phone layout",
        "Press By Percentage,50,50",
        "Assert Presence,Touched",
        "Scroll,down",
        "Assert Presence,Scrolled",
        "Press Element,Buy",
        "Assert Presence,Bought",
    ], config=_browser_config(engine, device))
    assert run_project(project, use_printer=False) is True


@pytest.mark.skipif("webkit" not in JOURNEY_ENGINES, reason="requires the WebKit journey engine")
@pytest.mark.parametrize("overlay", ["center-column", "center-row", "right-edge"])
def test_zoomed_iphone_taps_the_exposed_part_of_a_button(tmp_path, overlay):
    page = (FIXTURE / "desktop_site.html").as_uri()
    project = _project(tmp_path, [
        f"Launch App,{page}#{overlay}",
        f"Assert Visibility,css=#{overlay},3",
        "Press Element,Buy",
        "Assert Presence,Bought,3",
    ], config=_browser_config("webkit", "iPhone 15"))
    assert run_project(project, use_printer=False) is True


@pytest.mark.skipif("webkit" not in JOURNEY_ENGINES, reason="requires the WebKit journey engine")
def test_zoomed_iphone_taps_a_button_in_an_offset_frame(tmp_path):
    from optics_framework.engines.drivers.playwright import Playwright

    overlay = '<div style="position:absolute;inset:0 10% 0 0"></div>'
    frame = f"""<div style="position:relative;width:200px">
        <button style="width:100%" ontouchend="this.textContent='Tapped'">Tap me</button>{overlay}
        </div>"""
    page = tmp_path / "frame.html"
    page.write_text(f"""<!doctype html>
        <iframe style="position: absolute; left: 300px; top: 250px; width: 400px"
            srcdoc="{escape(frame, quote=True)}"></iframe>
        """, encoding="utf-8")
    driver = Playwright({"capabilities": {"browser": "webkit", "device": "iPhone 15", "headless": True}})
    try:
        driver.launch_app(page.as_uri())
        button = driver.page.frame_locator("iframe").get_by_role("button")
        driver.press_element(button)
        assert driver.get_text_element(button) == "Tapped"
    finally:
        driver.terminate()


def test_a_launched_browser_does_not_announce_automation():
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {"headless": True}})
    try:
        driver.launch_app(STORE_URL)
        assert driver.execute_script("() => navigator.webdriver") is False
    finally:
        driver.terminate()


@contextlib.contextmanager
def _driver_on(page, ready="Accept terms"):
    """A browser on frames.html once ``ready`` has loaded in its frames, closed afterwards even if it never loads."""
    from optics_framework.engines.drivers import playwright_locator
    from optics_framework.engines.drivers.playwright import Playwright

    driver = Playwright({"capabilities": {"headless": True}})
    try:
        driver.launch_app(f"{(FIXTURE / 'frames.html').as_uri()}{page}")
        assert playwright_locator.find(driver, ready, visible_only=False, timeout_s=10)
        yield driver
    finally:
        driver.terminate()


@pytest.mark.parametrize(("page", "shown", "hidden"), [
    ("?below", "Pay now", "Accept terms"),
    ("?clipped", "Card number", "Accept terms"),
], ids=["iframe_below_the_fold", "iframe_clipped_by_its_container"])
def test_an_element_its_iframe_does_not_show_is_present_but_not_on_screen(page, shown, hidden):
    from optics_framework.engines.drivers import playwright_locator
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    with _driver_on(page) as driver:
        assert not playwright_locator.is_visible(driver, hidden)
        assert playwright_locator.is_visible(driver, shown)
        rows = {}
        for row in PlaywrightPageSource(driver=driver).get_interactive_elements(None):
            rows.setdefault(row["text"], row)  # the top document's comes first
    assert rows[hidden].get("offscreen") is True
    assert not rows[shown].get("offscreen")


def test_a_frame_match_below_the_page_fold_does_not_hide_the_next_one_on_screen():
    from optics_framework.engines.drivers import playwright_locator

    with _driver_on("?tall&checkout=frame_twice.html", ready="Help") as driver:
        match = playwright_locator.find(driver, "Help", on_screen=True)
        box = driver.run(match.bounding_box()) if match else None
        height = driver.run(driver.page.evaluate("innerHeight"))
    assert box is not None
    assert box["y"] < height


def test_an_index_counts_the_matches_of_the_page_and_then_of_its_frames():
    from optics_framework.engines.drivers import playwright_locator

    with _driver_on("") as driver:
        second = playwright_locator.find(driver, "Pay now", index=1)
        title = driver.run(second.evaluate("el => el.ownerDocument.title")) if second else None
        total = playwright_locator.count(driver, "Pay now")
    assert title == "Checkout"
    assert total == 2


def test_a_hidden_iframe_holds_present_elements_that_never_count_as_visible():
    from optics_framework.engines.drivers import playwright_locator

    with _driver_on("?hidden") as driver:
        assert playwright_locator.is_present(driver, "Card number")
        assert playwright_locator.find(driver, "Card number") is None
        assert playwright_locator.count(driver, "Pay now") == 1


def test_both_page_sources_hold_each_frame_as_elements_whose_markup_never_reads_as_text():
    from lxml import etree

    from optics_framework.common.error_detection import extract_visible_text
    from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    with _driver_on("") as driver:
        sources = [source(driver=driver).get_page_source()[0] for source in (PlaywrightFindElement, PlaywrightPageSource)]
    nested = "//iframe[@id='checkout']/following-sibling::optics-frame[1]//iframe/following-sibling::optics-frame[1]//button"
    for html in sources:
        assert [button.text for button in etree.HTML(html).xpath(nested)] == ["Accept terms"]
        text = extract_visible_text(html)
        assert "Accept terms" in text
        assert not [leak for leak in ("<", "onclick", "getElementById") if leak in text]


def test_a_frame_row_has_the_bounds_the_browser_draws_it_at():
    from optics_framework.engines.elementsources.playwright_page_source import PlaywrightPageSource

    with _driver_on("?scale") as driver:
        rows = PlaywrightPageSource(driver=driver).get_interactive_elements(None)
        row = next(r for r in rows if r["text"] == "Accept terms")
        button = driver.page.frame_locator("#checkout").frame_locator("iframe").get_by_role("button", name="Accept terms")
        drawn = driver.run(button.bounding_box())
    expected = (drawn["x"], drawn["y"], drawn["x"] + drawn["width"], drawn["y"] + drawn["height"])
    got = tuple(row["bounds"][k] for k in ("x1", "y1", "x2", "y2"))
    # Rows are whole pixels of the page.
    assert got == pytest.approx(expected, abs=1)

@pytest.mark.parametrize("locator, reaction", [
    ("alt=Company logo", "hit alt"),
    ("title=Close dialog", "hit title"),
    ("testid=buy-btn", "hit testid"),
    ('text="Save changes"', "hit save"),
    ("loc=css:#email", "hit css"),
    ("loc=role:button[name='Save changes']", "hit save"),
    ("loc=href:/pricing", "hit href"),
])
def test_suite_presses_by_each_locator_form(tmp_path, locator, reaction):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'locators.html').as_uri()}",
        f"Press Element,{locator}",
        f"Assert Presence,{reaction}",
    ])
    assert run_project(project, use_printer=False) is True


def test_quoted_text_matches_only_the_whole_text(tmp_path):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'locators.html').as_uri()}",
        'Press Element,text="Save"',
    ])
    assert run_project(project, use_printer=False) is False


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_journey_moves_between_windows(tmp_path, engine):
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'tools.html').as_uri()}",
        "Press Element,Open help",
        "Switch Window,Tools",
        "Assert Presence,Open help",
        "Switch Window,help",
        "Assert Presence,Ask a question",
        "Close Window",
        "Assert Presence,Open help",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Tools""]"',
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_go_back_in_a_tab_returns_from_another_site_and_closes_the_tab_only_at_its_first_page(tmp_path, engine, fixture_port):
    project = _project(tmp_path, [
        f"Launch App,http://127.0.0.1:{fixture_port}/tools.html",
        "Press Element,Open hop tab",
        "Assert Presence,Hop start page",
        "Press Element,Go to partner",
        "Assert Presence,Ask a question",
        "Go Back",
        "Assert Presence,Hop start page",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Hop start"", ""Tools""]"',
        "Go Back",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Tools""]"',
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
# A popup a sandboxed frame opens has an opaque origin, where the Navigation API has no current entry. A routed tab's
# page replaces window.navigation and stops popstate from reaching anyone else.
@pytest.mark.parametrize(("opener", "opener_title", "open_tab"), [
    ("sandbox.html", "Sandbox", "Open hop tab"),
    ("tools.html", "Tools", "Open routed tab"),
], ids=["opaque origin", "page owns navigation and popstate"])
def test_go_back_in_a_tab_returns_to_an_entry_its_page_added_at_the_same_url_then_closes_the_tab(
        tmp_path, engine, fixture_port, opener, opener_title, open_tab):
    project = _project(tmp_path, [
        f"Launch App,http://127.0.0.1:{fixture_port}/{opener}",
        f"Press Element,{open_tab}",
        "Press Element,Next step",
        "Assert Presence,Step 2",
        "Go Back",
        "Assert Presence,Step 1",
        "Get Window Titles,store_as=titles",
        f'Assert Equality,${{titles}},"[""Hop start"", ""{opener_title}""]"',
        "Go Back",
        "Get Window Titles,store_as=titles",
        f'Assert Equality,${{titles}},"[""{opener_title}""]"',
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


# The page's popstate handler pushes an entry at the URL the back reached, so the entry index ends where it began.
@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_go_back_in_a_tab_keeps_the_tab_when_the_page_writes_an_entry_where_the_back_landed(
        tmp_path, engine, fixture_port):
    project = _project(tmp_path, [
        f"Launch App,http://127.0.0.1:{fixture_port}/tools.html",
        "Press Element,Open hop tab",
        "Press Element,Guarded step",
        "Assert Presence,Step 2",
        "Go Back",
        "Assert Presence,Back caught",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Hop start"", ""Tools""]"',
        "Go Back",
        "Assert Presence,Step 1",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Hop start"", ""Tools""]"',
        "Go Back",
        "Get Window Titles,store_as=titles",
        'Assert Equality,${titles},"[""Tools""]"',
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_journey_answers_dialogs_uploads_files_and_keeps_both_downloads(tmp_path, engine):
    for name in ("notes.txt", "photo.txt"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    project = _project(tmp_path, [
        f"Launch App,{(FIXTURE / 'tools.html').as_uri()}",
        "Press Element,Delete",
        "Assert Presence,Kept",
        "Handle Dialogs,accept",
        "Press Element,Delete",
        "Assert Presence,Deleted",
        "Get Dialog Message,store_as=message",
        "Assert Equality,${message},Delete the draft?",
        "Handle Dialogs,accept,@:Zebra9Only",
        "Press Element,Ask",
        "Assert Presence,Got Zebra9Only",
        "Upload File,Attachment,notes.txt|photo.txt",
        'Assert Presence,"Attached: notes.txt, photo.txt"',
        "Upload File,Choose photo,photo.txt",
        "Assert Presence,Attached: photo.txt",
        "Press Element,Export",
        "Wait For Download,draft,10",
        "Press Element,Export",
        "Wait For Download,draft,10",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True
    assert "Zebra9Only" not in (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    downloads = tmp_path / "execution_output" / "downloads"
    assert (downloads / "draft.csv").read_text() == "a,b\n1,2\n"
    assert (downloads / "draft (1).csv").read_text() == "a,b\n2,3\n"


# A one-time code is shorter than the log masking masks, so only the recording and the export keep it out.
def test_optics_live_saves_and_exports_a_marked_prompt_answer_only_as_a_secret(tmp_path):
    from optics_framework.helper.live import ActionStatus, LiveController

    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    live = LiveController(str(tmp_path))
    try:
        ran = [live.run_keyword(step).status for step in (
            f"launch_app {(FIXTURE / 'tools.html').as_uri()}",
            "handle_dialogs accept @:7k2",
            "press_element Ask",
        )]
        saved = live.save("Dialogs", "Answer_Prompt")
        exported = pathlib.Path(live.export()).read_text(encoding="utf-8")
    finally:
        live.teardown()
    modules = pathlib.Path(saved.modules_path).read_text(encoding="utf-8")
    elements = pathlib.Path(saved.elements_path).read_text(encoding="utf-8")

    assert "Answer_Prompt,Handle Dialogs,accept,${secret_value}" in modules
    assert "secret_value,<redacted>" in elements
    assert "Got <redacted>" in exported
    assert "7k2" not in modules + elements + exported
    assert ran == [ActionStatus.PASS] * 3


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_get_logs_reads_the_console_of_each_page_and_frame(tmp_path, engine):
    from datetime import datetime
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True, "browser": engine}}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    })
    try:
        optics.launch_app((FIXTURE / "console.html").as_uri())
        optics.assert_presence("Console ready")
        first = optics.get_logs(level="all", since_last_call="true")
        optics.press_element("Open popup")
        optics.assert_presence("Popup ready")
        later = optics.get_logs(level="error", since_last_call="true")
        newest_warning = optics.get_logs(level="warning", contains="CART", max_lines="1")
    finally:
        optics.quit()

    assert {(r["source"], r["level"], r["message"]) for r in first} >= {
        ("console", "info", "page ready"),
        ("console", "warning", "cart is almost full"),
        ("console", "error", "checkout failed"),
        ("console", "error", "frame says hi"),
    }
    assert any(r["source"] == "pageerror" and r["level"] == "error" and "late failure" in r["message"] for r in first)
    assert [r["message"] for r in later] == ["popup says hi"]
    assert [r["message"] for r in newest_warning] == ["cart is almost full"]
    assert all(datetime.fromisoformat(r["timestamp"]).tzinfo is not None for r in first + later)


def _console_page(tmp_path):
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "out"),
    })
    optics.launch_app((FIXTURE / "console.html").as_uri())
    optics.assert_presence("Console ready")
    return optics


def test_get_logs_masks_a_secret_that_the_line_length_limit_cuts(tmp_path):
    optics = _console_page(tmp_path)
    try:
        optics.enter_text("css=#password", "@:hunter-two-secret")
        optics.press_element("Save draft")
        drafts = [r["message"] for r in optics.get_logs(contains="....")]
    finally:
        optics.quit()

    # The secret starts at character 1990, so the 2000-character limit cuts through it.
    assert drafts
    assert all(message.startswith("." * 1990) for message in drafts)
    assert not any("hunter" in message for message in drafts)


def test_a_new_browser_session_starts_a_new_log(tmp_path):
    optics = _console_page(tmp_path)
    try:
        optics.execute_script("console.warn('from the first browser')")
        first = optics.get_logs(contains="first browser")
        optics.close_and_terminate_app()
        optics.launch_app((FIXTURE / "console.html").as_uri())
        optics.assert_presence("Console ready")
        second = optics.get_logs(contains="first browser")
    finally:
        optics.quit()

    assert [r["message"] for r in first] == ["from the first browser"]
    assert second == []


@pytest.mark.parametrize(("option", "value"), [("max_lines", "0"), ("level", "loud")])
def test_a_refused_get_logs_leaves_its_lines_for_the_next_read(tmp_path, option, value):
    optics = _console_page(tmp_path)
    try:
        with pytest.raises(OpticsError) as refused:
            optics.get_logs(**{"level": "error", "since_last_call": "true", option: value})
        unread = optics.get_logs(level="error", since_last_call="true")
    finally:
        optics.quit()

    assert refused.value.code == Code.E0403
    assert "checkout failed" in [r["message"] for r in unread]


CONSOLE_URL = (FIXTURE / "console.html").as_uri()
# The second read finds nothing only when both its level and its contains reached Get Logs.
LOG_STEPS = [
    f"Launch App,{CONSOLE_URL}",
    "Assert Presence,Console ready",
    "Get Logs,level=error,contains=checkout,store_as=errors",
    "Evaluate,${hit},'checkout failed' in errors",
    "Assert Equality,${hit},True",
    "Get Logs,level=error,contains=cart,store_as=quiet",
    "Assert Equality,${quiet},[]",
]
LOG_SUITE_YAML = {
    "test_cases.yaml": "Test Cases:\n  - Read Logs:\n      - Read\n",
    "modules.yaml": f"""\
Modules:
  - Read:
      - Launch App {CONSOLE_URL}
      - Assert Presence "Console ready"
      - Get Logs level=error contains=checkout store_as=errors
      - Evaluate ${{hit}} "'checkout failed' in errors"
      - Assert Equality ${{hit}} True
      - Get Logs level=error contains=cart store_as=quiet
      - Assert Equality ${{quiet}} []
      - Close And Terminate App
""",
    "elements.yaml": 'Elements:\n  state: "#state"\n',
    "config.yaml": CONFIG,
}


def _log_suite(tmp_path, suite_format):
    if suite_format == "csv":
        return _project(tmp_path, LOG_STEPS)
    for name, content in LOG_SUITE_YAML.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    return str(tmp_path)


@pytest.mark.parametrize(("suite_format", "surface"), [
    pytest.param("csv", "execute", id="execute-csv"),
    pytest.param("yaml", "execute", id="execute-yaml"),
    pytest.param("csv", "dry_run", id="dry_run"),
])
def test_get_logs_runs_in_every_suite_format(tmp_path, cli, suite_format, surface):
    project = _log_suite(tmp_path, suite_format)

    if surface == "execute":
        passed, output = run_project(project, use_printer=False), ""
    else:
        checked = cli("dry_run", project, "--no-use-printer")
        passed, output = checked.returncode == 0, checked.stdout + checked.stderr

    assert passed is True, output


async def test_mcp_reads_the_session_logs_without_the_typed_password():
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "console.html")
        try:
            await client.call_tool("check", {"present": ["Console ready"]})
            await client.call_tool("type_text", {"target": "css=#password", "text": "hunter-two-secret"})
            await client.call_tool("tap", {"target": "Sign in"})
            signing_in = await client.call_tool("run_keyword", {"keyword": "get_logs", "params": {"contains": "signing in"}})
            await client.call_tool("run_keyword", {"keyword": "get_logs", "params": {"level": "error", "store_as": "errors"}})
            resource = json.loads((await client.read_resource(f"optics://session/{session_id}/logs"))[0].text)
            steps = json.loads((await client.read_resource(f"optics://session/{session_id}/steps"))[0].text)
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    rows = steps["modules_csv"].splitlines()[1:]
    recorded = [row.split(",")[1] for row in rows]
    get_logs_rows = [row for row in rows if ",Get Logs," in row]
    assert [("store_as=errors" in row) for row in get_logs_rows] == [True], get_logs_rows
    assert {"Enter Text", "Press Element"} <= set(recorded)
    assert "signing in with ****" in signing_in.content[0].text
    assert "hunter-two-secret" not in signing_in.content[0].text
    assert {(r["level"], r["message"]) for r in resource} >= {("warning", "cart is almost full"), ("error", "checkout failed")}
    assert all(r["level"] in ("warning", "error") for r in resource)


def _scroll_page(tmp_path, container):
    content = '<div id="target" style="width:2000px;height:2000px">Content</div>'
    if container in {"visible", "clip"}:
        content = f'<div style="width:1800px;height:1800px;overflow:{container}">{content}</div>'
    if container in {"pane", "visible", "clip"}:
        content = f'<div id="pane" style="margin:50px;width:200px;height:200px;overflow:auto">{content}</div>'
    if container == "nested-axes":
        content = (
            '<div id="vertical" style="width:220px;height:200px;overflow-y:auto">'
            '<div id="pane" style="width:200px;height:2000px;overflow-x:auto">'
            f'{content}</div></div>'
        )
    body_style = "margin:0"
    html_style = ""
    if container.startswith("body-"):
        body_style += ";width:200px;height:200px;overflow:auto"
    if container == "body-independent":
        html_style = "overflow:auto"
    if container == "body-contained":
        body_style += ";contain:layout"
    if container == "body-content-visibility":
        body_style += ";content-visibility:auto"
    if container in {"body-inline-size", "body-size"}:
        body_style += f";container-type:{container.removeprefix('body-')}"
    if container in {"body-root-inline-size", "body-root-size"}:
        html_style = f"container-type:{container.removeprefix('body-root-')}"
    page = tmp_path / f"{container}.html"
    page.write_text(
        f'<!doctype html><html style="{html_style}"><body style="{body_style}">{content}</body></html>',
        encoding="utf-8",
    )
    selector = "body" if container.startswith("body-") else "#pane"
    read_offset = (
        "() => [window.scrollX, window.scrollY]" if container in {"viewport", "body-viewport"} else
        f"() => {{ const pane = document.querySelector('{selector}'); return [pane.scrollLeft, pane.scrollTop]; }}"
    )
    if container == "nested-axes":
        read_offset = "() => [document.querySelector('#pane').scrollLeft, document.querySelector('#vertical').scrollTop]"
    return page.as_uri(), read_offset


def _assert_scroll_offset(optics, read_offset, expected):
    deadline = time.monotonic() + 3
    while (actual := optics.execute_script(read_offset)) != expected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert actual == expected


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_element_scroll_uses_the_requested_axis(tmp_path, engine):
    from optics_framework.optics import Optics

    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {
            "headless": True, "browser": engine, "viewport": {"width": 800, "height": 600},
        }}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path / "output"),
    })
    containers = ["pane", "visible", "clip", "viewport", "body-viewport",
                  "body-independent", "body-contained", "nested-axes", "body-inline-size",
                  "body-size", "body-root-inline-size", "body-root-size"]
    if engine == "chromium":
        # WebKit does not create a scrollable body for content-visibility: auto.
        containers.append("body-content-visibility")
    try:
        for container in containers:
            page, read_offset = _scroll_page(tmp_path, container)
            optics.launch_app(page)
            for forward, backward, offset in (("right", "left", [80, 0]), ("down", "up", [0, 80])):
                for move in (optics.scroll_from_element, optics.swipe_from_element):
                    move("css=#target", forward, "80")
                    _assert_scroll_offset(optics, read_offset, offset)
                    move("css=#target", backward, "80")
                    _assert_scroll_offset(optics, read_offset, [0, 0])
        _point_scroll_journey(optics, tmp_path)
    finally:
        optics.quit()


def _point_scroll_journey(optics, tmp_path):
    for container in ("pane", "viewport"):
        page, read_offset = _scroll_page(tmp_path, container)
        optics.launch_app(page)
        for forward, backward, offset, percentage_offset in (
            ("right", "left", [80, 0], [80, 0]),
            ("down", "up", [0, 80], [0, 60]),
        ):
            optics.swipe("100", "100", forward, "80")
            _assert_scroll_offset(optics, read_offset, offset)
            optics.swipe("100", "100", backward, "80")
            _assert_scroll_offset(optics, read_offset, [0, 0])
            optics.swipe_by_percentage("12", "16", forward, "10")
            _assert_scroll_offset(optics, read_offset, percentage_offset)
            optics.swipe_by_percentage("12", "16", backward, "10")
            _assert_scroll_offset(optics, read_offset, [0, 0])


@pytest.mark.parametrize(("framework", "extension"), [("pytest", "py"), ("robot", "robot")])
def test_generated_suite_clicks_the_second_locator(tmp_path, framework, extension):
    from optics_framework.helper.generate import generate_test_file

    if framework == "robot":
        pytest.importorskip("robot")
    page = tmp_path / "fallback.html"
    page.write_text("""<button id="actual" onclick="this.textContent='Signed in'">Continue</button>""")
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nLogin Test,Sign In\n")
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\ntarget,#stale\ntarget,#actual\n")
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        f"Sign In,Launch App,{page.as_uri()},\n"
        "Sign In,Press Element,${target},\n"
        "Sign In,Assert Presence,Signed in,\n"
        "Sign In,Evaluate,${target},3\n"
        "Sign In,Close And Terminate App,,\n"
    )
    generate_test_file(str(tmp_path), framework=framework)
    suite = tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.{extension}"
    args = ["-q", "-o", "addopts="] if framework == "pytest" else ["--outputdir", str(tmp_path)]
    result = subprocess.run([sys.executable, "-m", framework, *args, str(suite)],
                            capture_output=True, text=True, timeout=90, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def _require_browser(name):
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await getattr(pw, name).launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if name == "chromium" and os.environ.get("CI"):
            raise
        pytest.skip(f"{name} is not installed for Playwright: {e}")


@pytest.mark.parametrize("browser", ["chromium", "webkit"])
@pytest.mark.parametrize("served", ["file", "http"])
def test_a_journey_reads_what_the_page_copied_and_pastes_what_it_set(tmp_path, fixture_site, browser, served):
    _require_browser(browser)
    page = (FIXTURE / "clipboard.html").as_uri() if served == "file" else f"{fixture_site}/clipboard.html"
    config = CONFIG.replace("headless: true\n", f"headless: true\n        browser: {browser}\n")
    project = _project(tmp_path, [
        f"Launch App,{page}",
        "Press Element,Copy code",
        "Assert Presence,Copied",
        "Get Clipboard Text,store_as=copied",
        "Assert Equality,${copied},REF-2026",
        "Set Clipboard Text,WELCOME2026",
        "Press Element,Paste",
        "Assert Presence,Pasted",
        "Assert Text,css=#code,WELCOME2026,2",
    ], config)

    assert run_project(project, use_printer=False) is True


OFFLINE_AND_BACK = [
    "Assert Text,css=#state,Online",
    "Press Element,Sync order",
    "Assert Text,css=#result,Sync 1: synced",
    "Set Network,offline",
    "Assert Text,css=#state,You're offline",
    "Press Element,Sync order",
    "Assert Text,css=#result,Sync 2: failed",
    "Set Network,online",
    "Assert Text,css=#state,Online",
    "Press Element,Sync order",
    "Assert Text,css=#result,Sync 3: synced",
]


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_journey_goes_offline_fails_to_sync_and_syncs_once_back_online(tmp_path, fixture_site, engine):
    project = _project(tmp_path, [f"Launch App,{fixture_site}/network_state.html", *OFFLINE_AND_BACK],
                       config=_browser_config(engine))

    assert run_project(project, use_printer=False) is True


async def test_mcp_offers_and_runs_set_network(fixture_site):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server

    async with fastmcp.Client(build_server("core")) as client:
        started = await client.call_tool(
            "start_session",
            {"driver": "playwright", "app": f"{fixture_site}/network_state.html", "capabilities": {"headless": True}},
        )
        session_id = started.content[0].text.split()[1]
        try:
            catalog = json.loads((await client.read_resource("optics://keywords"))[0].text)
            assert any(row["keyword"] == "set_network" for row in catalog)
            offline = await client.call_tool(
                "run_keyword", {"keyword": "set_network", "params": {"state": "offline"}, "expect_present": ["You're offline"]}
            )
            online = await client.call_tool(
                "run_keyword", {"keyword": "set_network", "params": {"state": "online"}, "expect_present": ["Online"]}
            )
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    assert "· verified: pass" in offline.content[0].text
    assert "· verified: pass" in online.content[0].text


def _report(project):
    suite = ElementTree.parse(pathlib.Path(project, "execution_output", "junit_output.xml")).getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return suite


def test_a_journey_waits_for_the_response_that_a_press_causes(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load orders",
        # The page fetched /api/orders itself on arrival (n=1); only the press's request (n=2) counts.
        "Wait For Response,**/api/orders*,GET,200,path=$.n,condition=$ == 2,store_as=order",
        """Evaluate,${kept},'"n": 2' in '${order}'""",
        "Assert Equality,${kept},True",
        # A script can fire a request too: the press's response (n=3) is older than the script's (n=4).
        "Press Element,Load orders",
        "Execute Script,fetch('/api/orders')",
        "Wait For Response,**/api/orders*,path=$.n,condition=$ == 4",
        "Press Element,Load legacy",
        "Wait For Response,/api/legacy,path=$.name,condition=$ == 'café'",
        "Press Element,Load slow",
        "Assert Presence,Loaded slow",
        "Wait For Response,/api/slow,timeout=5",
        "Press Element,Load broken",
        "Wait For Response,/api/fail,status=500,timeout=5",
    ])

    assert run_project(project, use_printer=False) is True


def _step(keyword, *params):
    row = io.StringIO()
    csv.writer(row).writerow([keyword, *params])
    return row.getvalue().rstrip("\r\n")


def _failure(project):
    failure = _report(project).find("testcase/failure")
    assert failure is not None
    assert failure.get("code") == "E0401"
    return failure.get("message", "")


def test_wait_filters_the_status_and_method_and_reports_the_response_seen(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load broken",
        "Wait For Response,/api/fail,POST,status=200,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    failure = _failure(project)
    assert "No POST 200 response to '/api/fail' came within 1s" in failure
    assert f"GET 500 {shop}/api/fail" in failure


def test_a_secret_in_a_response_never_reaches_the_report(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        "Press Element,Load my orders",
        "Press Element,Load orders",
        "Wait For Response,/api/orders,path=$.n,store_as=mine",
        "Evaluate,${leaked},'c00kie' in '${mine}'",
        "Assert Equality,${leaked},False",
        "Wait For Response,/never,timeout=1",
    ])

    assert run_project(project, use_printer=False) is False
    report = pathlib.Path(project, "execution_output", "junit_output.xml").read_text(encoding="utf-8")
    failure = _report(project).find("testcase/failure")
    assert f"GET 200 {shop}/api/orders" in failure.get("message", "")
    assert TICKET not in report
    assert COOKIE not in report


def test_consecutive_waits_claim_each_response_in_completion_order(tmp_path, shop):
    fetch_pair = """
        window.heldOrder = fetch('/api/ordered/held').then(response => response.text());
        return fetch('/api/ordered/fast').then(response => response.text()).then(() => fetch('/api/release'));
    """
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", fetch_pair),
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'fast'",
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'held'",
        "Wait For Response,/api/ordered/,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert "No response to '/api/ordered/' came within 1s" in _failure(project)


def test_enter_text_invalidates_a_request_still_in_flight(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "window.heldOrder = fetch('/api/ordered/held').then(response => response.text()); return true;"),
        "Enter Text,Search,tea",
        "Assert Presence,Loaded fresh",
        "Wait For Response,/api/ordered/,path=$.kind,condition=$ == 'fresh'",
    ])
    assert run_project(project, use_printer=False) is True


def test_background_responses_cannot_satisfy_an_active_page_wait(tmp_path, shop):
    open_tab = "window.other = window.open('/network.html?background'); return true;"
    fetch_in_both_tabs = """
        await other.fetch('/api/tab?background').then(response => response.text());
        await fetch('/api/tab?active').then(response => response.text());
    """
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "document.title = 'Active orders';"),
        _step("Execute Script", open_tab),
        "Assert Presence,Orders feed",
        "Switch Window,Active orders",
        _step("Execute Script", f"async () => {{ {fetch_in_both_tabs} }}"),
        "Wait For Response,/api/tab,path=$.tab,condition=$ == 'active'",
        "Wait For Response,/api/tab,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert "No response to '/api/tab' came within 1s" in _failure(project)


def test_url_globs_include_the_query_and_respect_path_boundaries(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/*/orders?mode=full,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert f"GET 200 {shop}/api/deep/orders" in _failure(project)

    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/**/orders?mode=*,path=$.query,condition=$ == 'mode=full'",
        _step("Execute Script", "fetch('/api/deep/orders?mode=full').then(response => response.text())"),
        f"Wait For Response,{shop}/**/orders,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    assert f"No response to '{shop}/**/orders' came within 1s" in _failure(project)


def test_oversized_responses_keep_only_metadata_whether_compressed_or_not(tmp_path, shop):
    script = """
        async () => {
            for (const url of ['/api/large', '/api/compressed']) {
                await fetch(url).then(response => response.arrayBuffer());
            }
        }
    """
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", script),
        "Wait For Response,/api/large,status=200,store_as=large",
        """Evaluate,${large_skipped},'"reason": "too large"' in '${large}'""",
        "Assert Equality,${large_skipped},True",
        "Wait For Response,/api/compressed,status=200,store_as=compressed",
        """Evaluate,${compressed_skipped},'"reason": "too large"' in '${compressed}'""",
        "Assert Equality,${compressed_skipped},True",
    ])
    assert run_project(project, use_printer=False) is True


def test_an_open_stream_times_out_while_page_requests_still_complete(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", "async () => { await fetch('/api/stream'); await fetch('/api/orders'); }"),
        "Wait For Response,/api/orders,path=$.n,condition=$ == 2,timeout=3",
        "Wait For Response,/api/stream,timeout=1",
    ])
    assert run_project(project, use_printer=False) is False
    failure = _failure(project)
    assert "No response to '/api/stream' came within 1s" in failure
    assert "streaming response" in failure


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_server_sent_events_after_a_press_are_claimed_one_at_a_time(tmp_path, shop, engine):
    project = _project(tmp_path, [
        f"Launch App,{shop}/events.html",
        "Assert Presence,Stream ready,5",
        "Press Element,Send updates",
        # The hello event arrived before the press, so the first claim is n=1.
        "Wait For Response,/api/events,method=EVENT,store_as=first",
        """Evaluate,${first_ok},'"event": "order"' in '${first}' and '"n": 1' in '${first}'""",
        "Assert Equality,${first_ok},True",
        "Wait For Response,/api/events,method=EVENT,store_as=second",
        """Evaluate,${second_ok},'"n": 2' in '${second}'""",
        "Assert Equality,${second_ok},True",
        "Wait For Response,/api/events,method=EVENT,path=$.kind,condition=$ == 'done'",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
@pytest.mark.parametrize(("name", "data"), [
    ("error", '{"n": 1}'),
    ("open", '{"n": 2}'),
    ("error", ""),
], ids=["error with data", "open with data", "error with empty data"])
def test_a_server_event_named_open_or_error_is_claimed(tmp_path, shop, engine, name, data):
    # Server events can use the names of EventSource's own signals; they are MessageEvents and carry data.
    stored = json.dumps({"event": name, "data": json.loads(data) if data else ""})[1:-1]
    project = _project(tmp_path, [
        _step("Launch App", f"{shop}/named-events.html?" + urlencode({"name": name, "data": data})),
        "Press Element,Connect",
        f"Assert Presence,Got {name} with data,5",
        "Wait For Response,/api/named,method=EVENT,store_as=named",
        _step("Evaluate", "${named_ok}", f"'{stored}' in '${{named}}'"),
        "Assert Equality,${named_ok},True",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_failed_stream_connection_is_not_claimed(tmp_path, shop, engine):
    # The stream is a 404: the page's error listener gets the browser's plain Event, which is not a response.
    project = _project(tmp_path, [
        f"Launch App,{shop}/named-events.html?name=error",
        "Press Element,Connect",
        "Assert Presence,Got error,5",
        "Wait For Response,/api/named,method=EVENT,timeout=2",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is False
    assert "No event to '/api/named' came within 2s" in _failure(project)


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
@pytest.mark.parametrize("handler", ["onerror", "addEventListener"])
def test_server_event_named_error_with_a_property_handler(tmp_path, shop, handler, engine):
    # A server event named error is a MessageEvent, whether the page handles it with onerror or a listener.
    stream = "/api/named?" + urlencode({"name": "error", "data": '{"n": 1}'})
    listen = "s.onerror = show;" if handler == "onerror" else "s.addEventListener('error', show);"
    script = (
        "() => { const s = new EventSource('" + stream + "');"
        " const show = (e) => { const p = document.createElement('p');"
        " p.textContent = 'Got ' + e.type + (e instanceof MessageEvent ? ' with data' : ''); document.body.append(p); };"
        f" {listen} }}"
    )
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", script),
        "Assert Presence,Got error with data,5",
        "Wait For Response,/api/named,method=EVENT,timeout=3",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_url_wait_claims_the_press_response_not_an_event_of_a_stream_under_its_glob(tmp_path, shop, engine):
    # Every event arrives before the press's response finishes, yet the plain wait claims the response.
    project = _project(tmp_path, [
        f"Launch App,{shop}/events.html",
        "Assert Presence,Stream ready,5",
        "Press Element,Send late updates",
        "Assert Presence,All updates in,5",
        "Wait For Response,**/api/**,store_as=claimed",
        """Evaluate,${claimed_ok},'/api/press?late=1' in '${claimed}' and '"event"' not in '${claimed}'""",
        "Assert Equality,${claimed_ok},True",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_a_busy_stream_does_not_push_an_earlier_response_out(tmp_path, shop, engine):
    # 250 events arrive after the tab response: more than the 200 entries a buffer keeps. The stream opens
    # a second after the response, so the response is queued before every event.
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Execute Script", (
            "async () => { await fetch('/api/tab?busy'); await new Promise((later) => setTimeout(later, 1000));"
            " const stream = new EventSource('/api/chatty'); await new Promise((done) => { let seen = 0;"
            " stream.onmessage = () => { if (++seen === 250) { stream.close(); done(); } }; }); }"
        )),
        "Sleep,1",
        "Wait For Response,/api/tab,path=$.tab,condition=$ == 'busy'",
        # Events keep their own newest 200, so the oldest one left is the 51st.
        "Wait For Response,/api/chatty,method=EVENT,path=$.n,condition=$ == 51",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is True


def _existing_tab_config(endpoint):
    return CONFIG.replace(
        "      enabled: true\n      capabilities:\n        headless: true",
        f"      enabled: true\n      url: {endpoint}\n      capabilities:\n        context: existing", 1,
    )


# A page's message handler that says its stream has delivered an event, so none of its first is left to arrive later.
_SAYS_READY = "() => document.body.append('Stream ready')"


def _load_before_attach(endpoint, url, ready, script=None, frame_ready=None):
    """Load url in the remote browser's own tab, run script in it and wait for its text, all before Optics attaches."""
    async def load():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(endpoint)
            page = browser.contexts[0].pages[0]
            await page.goto(url)
            if script:
                await page.evaluate(script)
            if ready:
                await page.get_by_text(ready).wait_for(timeout=5000)
            if frame_ready:
                await page.frame_locator("iframe").get_by_text(frame_ready).wait_for(timeout=5000)

    asyncio.run(load())


def test_a_stream_a_tab_opened_before_optics_attached_is_claimed(tmp_path, shop, remote_headless_chromium):
    # The tab opened the stream and listened for order events before Optics attached; Launch App does not navigate it.
    _load_before_attach(remote_headless_chromium, f"{shop}/events.html", "Stream ready")
    project = _project(tmp_path, [
        # The recorder replaces EventSource in the open page, yet the page's earlier stream is still one.
        "Execute Script,() => updates instanceof EventSource,store_as=still_one",
        "Assert Equality,${still_one},True",
        "Press Element,Send updates",
        "Wait For Response,/api/events,method=EVENT,store_as=first,timeout=5",
        """Evaluate,${first_ok},'"event": "order"' in '${first}' and '"n": 1' in '${first}'""",
        "Assert Equality,${first_ok},True",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 2",
        "Wait For Response,/api/events,method=EVENT,path=$.kind,condition=$ == 'done'",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def test_an_event_a_page_listens_for_after_optics_attached_is_claimed_from_an_earlier_stream(
        tmp_path, shop, remote_headless_chromium):
    # The stream opened before Optics attached with a message handler only; the page listens for order events later.
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Stream ready",
                        f"() => {{ window.orders = new EventSource('/api/events'); orders.onmessage = {_SAYS_READY}; }}")
    project = _project(tmp_path, [
        _step("Execute Script", "() => orders.addEventListener('order', () => {})"),
        "Execute Script,() => fetch('/api/press')",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def test_streams_in_a_page_and_its_frame_open_before_optics_attached_are_claimed(tmp_path, shop, remote_headless_chromium):
    # The page and its frame each opened a stream before Optics attached; the frame opens another after it.
    before = (
        f"() => {{ window.main = new EventSource('/api/events?main'); main.onmessage = {_SAYS_READY};"
        " document.body.append(Object.assign(document.createElement('iframe'), {src: '/events.html'})); }"
    )
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Stream ready", before, "Stream ready")
    later = "/api/named?" + urlencode({"name": "update", "data": '{"n": 7}'})
    project = _project(tmp_path, [
        "Execute Script,() => fetch('/api/press')",
        # The page listens for messages only, so its first is n=2; the frame listens for order events too.
        "Wait For Response,/api/events?main,method=EVENT,path=$.n,condition=$ == 2,timeout=5",
        "Wait For Response,**/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
        _step("Execute Script", "() => { const inner = document.querySelector('iframe').contentWindow;"
                                f" new inner.EventSource('{later}').addEventListener('update', () => {{}}); }}"),
        "Wait For Response,/api/named,method=EVENT,path=$.n,condition=$ == 7,timeout=5",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def test_a_browser_optics_launches_opens_no_cdp_session_for_its_blank_tab(tmp_path, monkeypatch, shop):
    opened = []
    new_cdp_session = playwright_api.BrowserContext.new_cdp_session

    async def counted(self, page):
        opened.append(page.url)
        return await new_cdp_session(self, page)

    monkeypatch.setattr(playwright_api.BrowserContext, "new_cdp_session", counted)
    project = _project(tmp_path, [
        "Assert Presence,Stream ready,5",
        "Press Element,Send updates",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 1",
    ], launch_url=f"{shop}/events.html")

    assert run_project(project, use_printer=False) is True
    assert opened == []


def test_a_stream_a_tab_opens_after_optics_attached_is_claimed_without_a_navigation(
        tmp_path, shop, remote_headless_chromium):
    # The tab loaded before Optics attached, so no init script ran in it; the stream opens after the attach.
    page = f"{shop}/named-events.html?" + urlencode({"name": "update", "data": '{"n": 1}'})
    _load_before_attach(remote_headless_chromium, page, "Waiting")
    project = _project(tmp_path, [
        "Press Element,Connect",
        "Assert Presence,Got update with data,5",
        "Wait For Response,/api/named,method=EVENT,path=$.n,condition=$ == 1,timeout=3",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def _watch_cdp(monkeypatch, before=None, after=None):
    """Wrap the CDP sessions the driver opens: before(method, params) runs ahead of each call and may fail it,
    after(send, method, page) runs once each call has answered, as page code that runs between two calls would."""
    new_cdp_session = playwright_api.BrowserContext.new_cdp_session

    async def watched_session(self, page):
        session = await new_cdp_session(self, page)
        send = session.send

        async def watched(method, params=None):
            if before:
                before(method, params or {})
            result = await send(method, params)
            if after:
                await after(send, method, page)
            return result

        session.send = watched
        return session

    monkeypatch.setattr(playwright_api.BrowserContext, "new_cdp_session", watched_session)


def test_a_listener_the_page_adds_while_its_stream_is_adopted_is_recorded(
        tmp_path, monkeypatch, shop, remote_headless_chromium):
    # The page listens for order events between the read of its listeners and the rest of the adoption.
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Stream ready",
                        f"() => {{ window.orders = new EventSource('/api/events'); orders.onmessage = {_SAYS_READY};"
                        " window.listenLate = () => orders.addEventListener('order', () => {}); }")
    late = []

    async def listen_late(send, method, _page):
        if method == "DOMDebugger.getEventListeners" and not late:
            late.append(await send("Runtime.evaluate", {"expression": "listenLate()"}))

    _watch_cdp(monkeypatch, after=listen_late)
    project = _project(tmp_path, [
        "Execute Script,() => fetch('/api/press')",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True
    assert len(late) == 1


def test_a_frame_whose_context_is_gone_leaves_the_other_frames_streams_adopted(
        tmp_path, monkeypatch, shop, remote_headless_chromium):
    # The page and its frame each listen for order events on a stream opened before Optics attached.
    before = (
        "() => { window.main = new EventSource('/api/events?main'); main.addEventListener('order', () => {});"
        " document.body.append(Object.assign(document.createElement('iframe'), {src: '/events.html'})); }"
    )
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Orders feed", before, "Stream ready")
    gone = []

    def first_world_gone(method, params):
        # The first frame navigates away before the adoption reaches it.
        if method == "Runtime.evaluate" and "contextId" in params and not gone:
            gone.append(params["contextId"])
            raise playwright_api.Error("Cannot find context with specified id")

    _watch_cdp(monkeypatch, before=first_world_gone)
    project = _project(tmp_path, [
        "Execute Script,() => fetch('/api/press')",
        "Wait For Response,**/api/events*,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True
    assert len(gone) == 1


def test_a_stream_a_frame_in_a_blank_popup_opened_before_optics_attached_is_claimed(tmp_path, shop, remote_headless_chromium):
    # Before Optics attached, the page opened a blank popup and wrote into it a frame that opened the stream.
    async def load():
        async with playwright_api.async_playwright() as pw:
            context = (await pw.chromium.connect_over_cdp(remote_headless_chromium)).contexts[0]
            await context.pages[0].goto(f"{shop}/network.html")
            async with context.pages[0].expect_popup() as opened:
                await context.pages[0].evaluate(
                    "() => { const popup = window.open('', '_blank'); popup.document.title = 'Blank popup';"
                    " popup.document.body.innerHTML = '<iframe src=\"/events.html\"></iframe>'; }")
            popup = await opened.value
            await popup.frame_locator("iframe").get_by_text("Stream ready").wait_for(timeout=5000)

    asyncio.run(load())
    project = _project(tmp_path, [
        "Switch Window,Blank popup",
        "Execute Script,() => fetch('/api/press')",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def test_a_stream_a_frame_from_another_site_opened_before_optics_attached_is_claimed(
        tmp_path, shop, remote_headless_chromium):
    # The frame is another site's, so Chromium runs it in a process of its own; it opened the stream before Optics attached.
    other_site = shop.replace("127.0.0.1", "localhost")
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Orders feed",
                        f"() => document.body.append(Object.assign(document.createElement('iframe'), {{src: '{other_site}/events.html'}}))",
                        "Stream ready")
    project = _project(tmp_path, [
        "Execute Script,() => fetch('/api/press')",
        "Wait For Response,**/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


# The page opens, closes and keeps thousands of streams, each of which adoption visits.
_MANY_STREAMS = ("() => { window.earlier = Array.from({length: 5000}, () => {"
                 " const stream = new EventSource('/api/events'); stream.close(); return stream; }); }")


def _short_launch_config(endpoint):
    """``context: existing`` with a launch budget of 9 s, of which recording the open pages gets one action of 3 s."""
    return _existing_tab_config(endpoint).replace("        context: existing", (
        "        context: existing\n        connect_timeout_ms: 3000\n        navigation_timeout_ms: 3000\n"
        "        action_timeout_ms: 3000"), 1)


def _open_tab_before_attach(endpoint, url, ready):
    """Open url in a second tab of the remote browser and wait for its text, before Optics attaches."""
    async def load():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(endpoint)
            page = await browser.contexts[0].new_page()
            await page.goto(url)
            await page.get_by_text(ready).wait_for(timeout=5000)

    asyncio.run(load())


def test_adopting_many_earlier_streams_leaves_the_launch_its_time(tmp_path, shop, remote_headless_chromium):
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Orders feed", _MANY_STREAMS)
    project = _project(tmp_path, [
        "Execute Script,() => fetch('/api/orders')",
        "Wait For Response,/api/orders,path=$.items,condition=len($) == 3",
    ], config=_short_launch_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def test_a_tab_behind_one_whose_streams_take_the_whole_limit_records_a_stream_it_opens_later(
        tmp_path, shop, remote_headless_chromium):
    # Both tabs loaded before Optics attached; adopting the first one's streams outlasts the limit.
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Orders feed", _MANY_STREAMS)
    _open_tab_before_attach(remote_headless_chromium,
                            f"{shop}/named-events.html?" + urlencode({"name": "update", "data": '{"n": 1}'}), "Waiting")
    project = _project(tmp_path, [
        "Switch Window,Named events",
        "Press Element,Connect",
        "Assert Presence,Got update with data,5",
        "Wait For Response,/api/named,method=EVENT,path=$.n,condition=$ == 1,timeout=3",
    ], config=_short_launch_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


# Holds up its tab for longer than the 9 s launch, once the call that carries it has answered.
_FREEZE = "void setTimeout(() => { const end = Date.now() + 15000; while (Date.now() < end); })"


def _in_use(page):
    """Whether page is the tab the run drives: the one Chrome lists first, which need not be the one opened first."""
    return page is page.context.pages[0]


def _freeze_before_the_recorder(monkeypatch):
    evaluate = playwright_api.Frame.evaluate

    async def after_a_freeze(self, expression, arg=None):
        if not _in_use(self.page):
            await evaluate(self, _FREEZE)
        return await evaluate(self, expression, arg)

    monkeypatch.setattr(playwright_api.Frame, "evaluate", after_a_freeze)


def _freeze_during_the_adoption(monkeypatch):
    async def freeze(send, method, page):
        if method == "Runtime.enable" and not _in_use(page):
            await send("Runtime.evaluate", {"expression": _FREEZE})

    _watch_cdp(monkeypatch, after=freeze)


@pytest.mark.parametrize("freeze", [_freeze_before_the_recorder, _freeze_during_the_adoption])
def test_a_tab_that_stops_answering_keeps_neither_the_launch_nor_another_tabs_stream(
        tmp_path, monkeypatch, shop, remote_headless_chromium, freeze):
    # Both tabs, each from its own site, opened their stream before Optics attached. The one not in use freezes as Optics
    # reaches it.
    _load_before_attach(remote_headless_chromium, f"{shop}/events.html", "Stream ready")
    _open_tab_before_attach(remote_headless_chromium, shop.replace("127.0.0.1", "localhost") + "/events.html", "Stream ready")
    freeze(monkeypatch)
    project = _project(tmp_path, [
        "Press Element,Send updates",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
    ], config=_short_launch_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def test_a_page_class_that_extends_event_source_does_not_claim_every_stream(tmp_path, shop):
    project = _project(tmp_path, [
        "Assert Presence,Stream ready,5",
        _step("Execute Script", "() => { class Feed extends EventSource {}; const feed = new Feed('/api/events');"
                                " const kinds = [updates instanceof Feed, feed instanceof Feed, updates instanceof EventSource];"
                                " feed.close(); return kinds.join(' '); }", "store_as=kinds"),
        "Assert Equality,${kinds},false true true",
    ], launch_url=f"{shop}/events.html")
    assert run_project(project, use_printer=False) is True


def test_adoption_keeps_the_pages_own_add_event_listener_on_an_earlier_stream(tmp_path, shop, remote_headless_chromium):
    # Before Optics attached, the page wrapped addEventListener on its stream to note each type it listens for.
    before = (
        f"() => {{ window.orders = new EventSource('/api/events'); orders.onmessage = {_SAYS_READY}; window.noted = [];"
        " const own = orders.addEventListener;"
        " orders.addEventListener = function (type, ...rest) { noted.push(type); return own.call(this, type, ...rest); }; }"
    )
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Stream ready", before)
    project = _project(tmp_path, [
        _step("Execute Script", "() => orders.addEventListener('order', () => {})"),
        "Execute Script,() => fetch('/api/press')",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
        "Execute Script,() => noted.join(' '),store_as=noted",
        "Assert Equality,${noted},order",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


@pytest.mark.parametrize("stream", [
    "window.orders = new EventSource('/api/events'); orders.addEventListener = orders.addEventListener.bind(orders);"
    " window.listen = (type, handle) => { const add = orders.addEventListener; add(type, handle); };",
    "window.orders = new EventSource('/api/events'); Object.defineProperty(orders, 'addEventListener',"
    " {value: orders.addEventListener.bind(orders), writable: false, configurable: true});"
    " window.listen = (type, handle) => orders.addEventListener(type, handle);",
    "class Feed extends EventSource {} window.orders = new Feed('/api/events');"
    " window.listen = (type, handle) => orders.addEventListener(type, handle);",
    "window.EventSource = class extends EventSource {}; window.orders = new EventSource('/api/events');"
    " window.listen = (type, handle) => orders.addEventListener(type, handle);",
    "window.orders = new EventSource('/api/events'); window.EventSource = class extends EventSource {};"
    " window.listen = (type, handle) => orders.addEventListener(type, handle);",
], ids=["its bound method called detached", "its read-only method", "its own EventSource class",
        "its own class in place of EventSource", "its own class in place of EventSource after the stream"])
def test_a_stream_opened_before_optics_attached_records_each_type_the_page_listens_for(
        tmp_path, shop, remote_headless_chromium, stream):
    # Before Optics attached, the page opened the stream as in each row; it listens for order events only after.
    _load_before_attach(remote_headless_chromium, f"{shop}/network.html", "Stream ready",
                        f"() => {{ {stream} orders.onmessage = {_SAYS_READY}; window.heard = []; }}")
    project = _project(tmp_path, [
        _step("Execute Script", "() => listen('order', event => heard.push(JSON.parse(event.data).n))"),
        "Execute Script,() => fetch('/api/press')",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 1,timeout=5",
        "Wait For Response,/api/events,method=EVENT,path=$.n,condition=$ == 2,timeout=5",
        "Execute Script,() => heard.join(' '),store_as=heard",
        "Assert Equality,${heard},1",
    ], config=_existing_tab_config(remote_headless_chromium), launch_url="")
    assert run_project(project, use_printer=False) is True


def test_a_failed_response_condition_redacts_nested_keys_strings_and_numbers(tmp_path, shop):
    project = _project(tmp_path, [
        f"Launch App,{shop}/network.html",
        _step("Enter Text", "Search", "@:" + SECRET_KEY),
        _step("Enter Text", "Search", "@:" + SECRET_VALUE),
        _step("Enter Text", "Search", "@:" + str(SECRET_NUMBER)),
        _step("Execute Script", "fetch('/api/private').then(response => response.text())"),
        "Wait For Response,/api/private,path=$.data,condition=len($) == 2,store_as=private_response",
        _step("Execute Script", "fetch('/api/private').then(response => response.text())"),
        "Wait For Response,/api/private,path=$.data,condition=len($) == 3",
    ])
    assert run_project(project, use_printer=False) is False
    assert "the value is [{\"****\": \"****\"}, ****]" in _failure(project)
    report = (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    for secret in (SECRET_KEY, SECRET_VALUE, str(SECRET_NUMBER)):
        assert secret not in report
        assert json.dumps(secret, ensure_ascii=False)[1:-1] not in report


@pytest.fixture
def orders_sdk(tmp_path, shop):
    sdk = Optics()
    sdk.setup(config=CONFIG, execution_output_path_param=str(tmp_path))
    try:
        sdk.launch_app(f"{shop}/network.html")
        yield sdk
    finally:
        sdk.quit()


def test_sdk_root_body_check_distinguishes_json_null_from_an_omitted_body(orders_sdk):
    network_checks.check_root_body_check_distinguishes_json_null_from_an_omitted_body(orders_sdk)


def test_sdk_invalid_jsonpath_keeps_the_registered_operator_private(orders_sdk):
    network_checks.check_invalid_jsonpath_keeps_the_registered_operator_private(orders_sdk, "Search")


def test_sdk_failed_conversion_keeps_the_matched_value_private(orders_sdk):
    network_checks.check_failed_conversion_keeps_the_matched_value_private(orders_sdk, "Search")


@network_checks.invalid_waits
def test_invalid_wait_leaves_matching_response_available(orders_sdk, url, path, condition, code):
    network_checks.check_invalid_wait_leaves_matching_response_available(orders_sdk, url, path, condition, code)


def test_binary_media_type_ignores_filename_parameter(orders_sdk):
    network_checks.check_binary_media_type_ignores_filename_parameter(orders_sdk)


def test_a_mock_answers_a_request_until_the_mocks_are_cleared(orders_sdk):
    network_checks.check_a_mock_answers_a_request_until_the_mocks_are_cleared(orders_sdk)


@network_checks.decoded_sizes
def test_decoded_size_controls_response_capture(orders_sdk, route, expected):
    network_checks.check_decoded_size_controls_response_capture(orders_sdk, route, expected)


def test_sdk_wait_before_launch_reports_missing_page(tmp_path):
    sdk = Optics()
    sdk.setup(config=CONFIG, execution_output_path_param=str(tmp_path))
    try:
        with pytest.raises(OpticsError) as caught:
            sdk.wait_for_response("/api/orders")
        assert caught.value.code == Code.E0102
    finally:
        sdk.quit()


# What Assert Visibility shows on pinned.html; the element lists mark the rest off-screen, and popup rules miss it.
PINNED_SHOWN = {
    "Fixed banner": True,
    "Escaped menu": True,
    "Clipped menu": False,
    "Clipped by transform": False,
    "Clipped by content visibility": False,
    "Clipped by will change contain": False,
    "Tall under a sideways clip": True,
    "Inside a boxless parent": True,
    "Faded banner": False,
    "Faded button": False,
    "Popover over a transform": True,
}


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
@pytest.mark.parametrize("label, shown", PINNED_SHOWN.items())
def test_visibility_follows_which_ancestors_clip_a_positioned_element(tmp_path, engine, label, shown):
    project = _project(tmp_path, [
        f"Launch Other App,{(FIXTURE / 'pinned.html').as_uri()}",
        f"Assert Presence,{label},2",
        f"Assert Visibility,{label},2",
    ], config=_browser_config(engine))
    assert run_project(project, use_printer=False) is shown
    if not shown:
        report = _report(project)
        assert report.find(".//kw[@name='Assert Presence'][@status='PASS']") is not None
        assert report.find(".//kw[@name='Assert Visibility'][@status='FAIL']") is not None


def test_serve_reads_a_sessions_logs_over_rest(fixture_site):
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api

    def act(keyword, params):
        ran = client.post(f"/v1/sessions/{session_id}/action", json={"mode": "keyword", "keyword": keyword, "params": params})
        assert ran.status_code == 200, ran.text
        return ran.json()["data"]["result"]

    def logs(**query):
        read = client.get(f"/v1/sessions/{session_id}/logs", params=query)
        return read.status_code, read.json()

    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json={
            "driver_sources": [{"playwright": {"capabilities": {"headless": True}}}],
            "elements_sources": ["playwright_find_element"],
        })
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]
        try:
            act("Launch App", [f"{fixture_site}/console.html"])
            act("Assert Presence", ["Console ready"])
            _, errors = logs(level="error")
            _, none_text = logs(contains="None")
            _, first = logs(level="all", since_last_call="true")
            act("Press Element", ["Open popup"])
            act("Assert Presence", ["Popup ready"])
            _, later = logs(level="all", since_last_call="true")
            refused, _ = logs(max_lines=0)
            by_action = act("Get Logs", {"level": "warning"})
        finally:
            client.delete(f"/v1/sessions/{session_id}/stop")

    error_lines = errors["data"]["result"]
    assert {"checkout failed", "frame says hi"} <= {r["message"] for r in error_lines}
    assert all(r["level"] == "error" for r in error_lines)
    assert none_text["data"]["result"] == []
    assert "page ready" in [r["message"] for r in first["data"]["result"]]
    assert [r["message"] for r in later["data"]["result"]] == ["popup says hi"]
    assert refused == 422
    assert {("warning", "cart is almost full"), ("error", "checkout failed")} <= {(r["level"], r["message"]) for r in by_action}


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_listed_elements_are_off_screen_only_where_an_ancestor_that_contains_them_clips(tmp_path, engine):
    sdk = Optics()
    sdk.setup(config=_browser_config(engine), execution_output_path_param=str(tmp_path))
    try:
        sdk.launch_app((FIXTURE / "pinned.html").as_uri())
        rows = {row["text"]: row for row in sdk.get_interactive_elements()}
    finally:
        sdk.quit()
    assert {label: not rows[label].get("offscreen") for label in PINNED_SHOWN} == PINNED_SHOWN


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
async def test_mcp_observe_marks_off_screen_only_what_an_ancestor_that_contains_it_clips(engine):
    fastmcp = pytest.importorskip("fastmcp")
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as client:
        session_id = await _core_session(client, "pinned.html", browser=engine)
        try:
            seen = await client.call_tool("observe", {})
        finally:
            await client.call_tool("terminate_session", {"session_id": session_id})

    lines = seen.content[0].text.splitlines()
    rows = {label: next(line for line in lines if f'"{label}"' in line) for label in PINNED_SHOWN}
    assert {label: "(off-screen)" not in row for label, row in rows.items()} == PINNED_SHOWN


@pytest.mark.parametrize("engine", JOURNEY_ENGINES)
def test_popup_rules_see_only_what_no_ancestor_that_contains_it_clips(engine, popup_driver):
    from optics_framework.common.models import PopupDetect

    popup_driver.launch_app((FIXTURE / "pinned.html").as_uri())
    screen = _read_popup_screen(popup_driver)
    seen = {label: (bool(screen.matches(PopupDetect(text_contains=[label]))),
                    bool(screen.matches(PopupDetect(xpath=f"//div[text()='{label}']")))) for label in PINNED_SHOWN}
    assert seen == {label: (shown, shown) for label, shown in PINNED_SHOWN.items()}
