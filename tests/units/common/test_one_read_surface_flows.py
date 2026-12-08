"""How often each flow that reads the screen more than once reads the Appium page source.

Each flow below used to read the same, unchanged screen several times: the popup guard and the lookup after it, the
two lookups of Drag Element, the strategies of one assertion round and the boxes drawn for its hits, and the element
list and page source of a serve workspace snapshot. On one screen each reads it once; after an action, a dismissed
popup or a poll it reads it again.
"""
import asyncio
import base64
import io
import json
import re
from contextlib import aclosing

import numpy as np
import pytest
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import WebDriverException
from PIL import Image

from optics_framework.api.app_management import AppManagement
from optics_framework.common import events, expose_api
from optics_framework.common.events import CommandType, EventStatus, EventSubscriber
from optics_framework.common.runner.test_runnner import TestRunner as BatchRunner
from optics_framework.helper import execute as execute_module
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer

CAPABILITIES = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
APPIUM = {"enabled": True, "url": "http://appium.test:4723", "capabilities": CAPABILITIES}
PAGE_SOURCE = {"appium_page_source": {"enabled": True}}
SCREENSHOT = {"appium_screenshot": {"enabled": True}}
RATE_US = {"name": "Rate us", "check": "before_every_step", "detect": {"resource_id": "in.app:id/rate_dialog"},
           "action": {"type": "back"}}


def node(text, bounds, rid="", cls="android.widget.Button"):
    return f'<{cls} class="{cls}" text="{text}" content-desc="" resource-id="{rid}" bounds="{bounds}" clickable="true"/>'


def screen(*nodes):
    return '<hierarchy rotation="0">' + "".join(nodes) + "</hierarchy>"


SHOP = screen(node("Buy", "[0,0][200,50]", "in.app:id/buy"), node("Basket", "[0,100][200,150]", "in.app:id/basket"),
              node("Help", "[0,200][200,250]", "in.app:id/help"))
RATE_DIALOG = screen(node("Rate this app", "[0,0][400,300]", "in.app:id/rate_dialog", "android.widget.FrameLayout"),
                     node("Not now", "[0,300][200,350]", "in.app:id/not_now"))
LOADING = screen(node("Loading", "[0,0][50,50]", cls="android.widget.ProgressBar"))


def _png() -> str:
    data = io.BytesIO()
    Image.new("RGB", (400, 800), (210, 210, 210)).save(data, "PNG")
    return base64.b64encode(data.getvalue()).decode()


class Device(AppiumServer):
    """The fake server as a phone: a scripted list of screens, moved on by the actions that change the screen."""

    PNG = _png()

    def __init__(self, *screens, moved_by=("back", "actions", "click")):
        super().__init__(answers={"page_source": self._shown})
        self.screens, self.moved_by = list(screens), moved_by

    def _shown(self):
        return self.screens[0]

    @property
    def page(self):
        """What the device shows now: the screen element lookups search, as the page source does."""
        return self.answers["page_source"]()

    @page.setter
    def page(self, _value):
        pass

    def received(self, command, *args):
        result = super().received(command, *args)
        if command in self.moved_by and len(self.screens) > 1:
            self.screens.pop(0)
        return result

    def reads(self) -> int:
        return len(self.commands("page_source"))

    @property
    def remote(self):
        device, base = self, super().remote

        class Remote(base):
            def get_screenshot_as_base64(self):
                device.received("screenshot")
                return Device.PNG

            def back(self):
                device.received("back")

        return Remote


@pytest.fixture
def phone(monkeypatch, tmp_path):
    started = []

    def on(device, sources=(PAGE_SOURCE,), popup_rules=(), captures=True):
        monkeypatch.setattr(appium_webdriver, "Remote", device.remote)
        optics = Optics()
        started.append(optics)
        config = {"driver_sources": [{"appium": APPIUM}], "elements_sources": [*sources, SCREENSHOT],
                  "popup_rules": list(popup_rules)}
        if captures:
            (tmp_path / "out").mkdir(exist_ok=True)  # Optics does not create it (#1047)
            config["execution_output_path"] = str(tmp_path / "out")
        optics.setup(config=config)
        optics.launch_app()
        device.log.clear()
        return optics
    yield on
    for optics in started:
        optics.quit()


def test_a_popup_guarded_step_reads_a_still_screen_once(phone):
    device = Device(SHOP)
    phone(device, popup_rules=[RATE_US]).press_element("Basket")
    assert (device.reads(), len(device.commands("click"))) == (1, 1)


def test_a_popup_module_looks_again_after_a_coordinate_press(phone):
    device = Device(RATE_DIALOG, CHECKOUT, SHOP, moved_by=("tap", "click"))
    close = dict(RATE_US, check="on_failure", action={"type": "module", "target": "Dismiss"})
    optics = phone(device, popup_rules=[close])
    optics.add_module("Dismiss", [("Press By Coordinates", ["12", "24"]), ("Press Element", ["Pay"])])
    optics.press_element("Basket")
    assert len(device.commands("tap")) == 1
    assert len(device.commands("click")) == 2


def test_a_dismissed_popup_is_never_looked_up_in_again(phone):
    """The guard reads the dialog and presses back; the lookup must not find "Buy" in the read taken before the back."""
    device = Device(RATE_DIALOG, SHOP)
    phone(device, popup_rules=[RATE_US]).press_element("Buy")
    assert device.commands("back") == [("back",)]
    # The dialog's read, then one read of the shop that the guard checks the popup is gone on and the lookup uses.
    assert device.reads() == 2


def test_a_popup_that_comes_up_after_the_guard_looked_is_still_found(phone):
    """The guard's first look sees no popup and the lookup misses on that read; the guard then reads the screen as it
    is now, finds the dialog that came up meanwhile, dismisses it, and the step finds its element."""
    device = Device(RATE_DIALOG, SHOP)
    shown = iter([LOADING])
    device.answers["page_source"] = lambda: next(shown, device.screens[0])
    phone(device, popup_rules=[{**RATE_US, "check": "on_failure"}]).press_element("Buy")
    assert (device.commands("back"), len(device.commands("click"))) == ([("back",)], 1)


def test_an_assertion_under_the_popup_guard_reads_a_still_screen_once(phone):
    device = Device(SHOP)
    assert phone(device, popup_rules=[RATE_US]).assert_presence(["//*[@text='Buy']", "Basket"], timeout="3", rule="all")
    assert device.reads() == 1


def test_drag_element_reads_a_still_screen_once(phone):
    device = Device(SHOP)
    phone(device).drag_element("Buy", "Basket")
    assert (device.reads(), len(device.commands("actions"))) == (1, 1)


def test_drag_element_under_the_popup_guard_reads_a_still_screen_once(phone):
    device = Device(SHOP)
    phone(device, popup_rules=[RATE_US]).drag_element("//*[@text='Buy']", "Basket")
    assert device.reads() == 1


@pytest.mark.parametrize("elements", [
    pytest.param(["Buy"], id="one text, boxed"),
    pytest.param(["//*[@text='Buy']", "Basket"], id="xpath and text, boxed"),
    pytest.param(["//*[@text='Buy']", "//*[@text='Basket']", "Help"], id="three hits, boxed"),
])
def test_an_assertion_round_and_the_boxes_of_its_hits_read_the_screen_once(phone, elements, tmp_path):
    device = Device(SHOP)
    assert phone(device).assert_presence(elements, timeout="3", rule="all") is True
    assert device.reads() == 1
    saved = [p for p in (tmp_path / "out").rglob("*.jpg") if "assert_elements" in p.name]
    assert len(saved) == 1, "the screen of the hits is saved"
    drawn = np.asarray(Image.open(saved[0]).convert("RGB")) != (210, 210, 210)
    assert drawn.any(axis=2).any(), "with a box drawn around the hits, read from the round's page read"


@pytest.mark.parametrize(("rules", "reads"), [
    pytest.param([], 1, id="the press uses the read that found the element"),
    pytest.param([RATE_US], 2, id="the popup guard looks at the screen again before the press"),
])
def test_detect_and_press_reads_a_still_screen_once(phone, rules, reads):
    """Detect And Press finds the element and presses it on one screen; only the popup guard reads it again, since it
    looks for a popup that may have come up meanwhile."""
    device = Device(SHOP)
    phone(device, popup_rules=rules).detect_and_press("Buy", timeout="3")
    assert (device.reads(), len(device.commands("click"))) == (reads, 1)


def test_scroll_until_an_element_shows_reads_each_check_once(phone):
    """Scroll Until Element Appears checks outside any step; each check and the box drawn around its hit share a read."""
    device = Device(SHOP)
    phone(device).scroll_until_element_appears("Help", timeout="5")
    assert device.reads() == 1


def test_each_poll_round_reads_the_screen_again(phone):
    device = Device(LOADING, SHOP)
    reads = iter([LOADING, LOADING, SHOP])
    device.answers["page_source"] = lambda: next(reads, SHOP)
    assert phone(device).assert_presence(["//*[@text='Buy']", "Basket"], timeout="5", rule="all") is True
    assert device.reads() == 3


@pytest.mark.parametrize(("rules", "reads"), [
    pytest.param([], 3, id="no popup rule"),
    pytest.param([RATE_US], 4, id="a popup rule, whose guard looks again before the step's first look"),
])
def test_waiting_for_an_element_to_go_reads_the_screen_again_on_each_look(phone, rules, reads):
    """A spinner that is gone on the third screen: each look of the wait reads the screen as it is then, so a read held
    for the step's first look never keeps the spinner on screen until the timeout."""
    device = Device(LOADING)
    optics = phone(device, popup_rules=rules, captures=False)
    device.answers["page_source"] = lambda: LOADING if device.reads() <= 2 else SHOP  # gone from the third read
    optics.is_element("Loading", "invisible", "5")
    assert device.reads() == reads


def test_a_step_after_an_action_reads_the_screen_again(phone):
    device = Device(SHOP, SHOP)
    optics = phone(device, popup_rules=[RATE_US])
    optics.press_element("Buy")
    optics.press_element("Basket")
    assert device.reads() == 2


# --- execute: a failed test case's element list and page source ---------------------------------------------------

@pytest.fixture
def fake_appium_up(monkeypatch):
    """The Appium server is the fake in this process, so the start's TCP probe of its URL is answered here."""
    monkeypatch.setattr(execute_module, "_probe_tcp", lambda *_args, **_kwargs: True)


def _project(tmp_path, steps, output, *, halt_duration=0.1):
    (tmp_path / "test_cases").mkdir(parents=True)
    (tmp_path / "modules").mkdir()
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCheckout,Journey\n", encoding="utf-8")
    rows = "".join(f"Journey,{step}\n" for step in steps)
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1,param_2\n" + rows, encoding="utf-8")
    output.mkdir(parents=True, exist_ok=True)  # Optics does not create it (#1047)
    (tmp_path / "config.yaml").write_text(
        "driver_sources:\n  - appium:\n      enabled: true\n      url: http://appium.test:4723\n      capabilities:\n"
        + "".join(f"        {k}: {v}\n" for k, v in CAPABILITIES.items())
        + "elements_sources:\n  - appium_page_source:\n      enabled: true\n  - appium_screenshot:\n      enabled: true\n"
        + f"execution_output_path: {output}\nhalt_duration: {halt_duration}\n", encoding="utf-8")
    return str(tmp_path)


def test_a_failed_step_lists_its_screen_before_processing_commands(monkeypatch, tmp_path, fake_appium_up):
    device = Device(SHOP, CHECKOUT, moved_by=())

    def failed_tap(_bounds):
        raise WebDriverException("the tap did not reach the app")

    device.answers["click"] = failed_tap
    monkeypatch.setattr(appium_webdriver, "Remote", device.remote)

    async def screen_changes_while_handling_commands(*_args):
        device.screens.pop(0)
        return False

    monkeypatch.setattr(BatchRunner, "_process_commands", screen_changes_while_handling_commands)
    output = tmp_path / "out"
    project = _project(tmp_path / "project", ["Launch App", "Press Element,Buy"], output, halt_duration=0)
    assert execute_module.run_project(project, use_printer=False) is False
    elements = json.loads((output / "failed_steps_elements.json").read_text(encoding="utf-8"))
    sources = sorted(output.rglob("*failure_Checkout*"))
    saved_source = next(p for p in sources if p.suffix in (".xml", ".txt", ".html")).read_text(encoding="utf-8")
    assert [e["label"] for e in elements[0]["elements"]] == ["Buy", "Basket", "Help"]
    assert "in.app:id/checkout" in saved_source


CHECKOUT = screen(node("Checkout", "[0,0][200,50]", "in.app:id/checkout"), node("Pay", "[0,100][200,150]", "in.app:id/pay"))


class RetriesAFailedPress(EventSubscriber):
    """A client of the run (as optics serve forwards one) that asks the run to retry a Press Element that failed."""

    def __init__(self, manager):
        self.manager = manager

    async def on_event(self, event):
        if event.entity_type == "keyword" and event.name.startswith("Press Element") and event.status == EventStatus.FAIL:
            await self.manager.publish_command(CommandType.RETRY, event.entity_id)


def test_a_step_retried_after_it_failed_keeps_the_screen_it_failed_on(monkeypatch, tmp_path, fake_appium_up):
    """The tap on Buy fails once on the device; the client retries the step, the tap goes through and the app moves on to
    checkout, where a later step fails. The failed press keeps the shop screen it failed on in failed_steps_elements.json,
    not the checkout screen the later failure lists."""
    taps = []

    def tap(_bounds):
        taps.append(1)
        if len(taps) == 1:
            raise WebDriverException("the tap did not reach the app")
    device = Device(SHOP, CHECKOUT)
    device.answers["click"] = tap
    monkeypatch.setattr(appium_webdriver, "Remote", device.remote)
    created = events.EventManagerRegistry.get_event_manager

    def with_client(self, session_id):
        manager = created(self, session_id)
        manager.subscribe("retry-client", RetriesAFailedPress(manager))
        return manager
    monkeypatch.setattr(events.EventManagerRegistry, "get_event_manager", with_client)
    output = tmp_path / "out"
    project = _project(tmp_path / "project", ["Launch App", "Press Element,Buy", "Assert Equality,1,2"], output)
    assert execute_module.run_project(project, use_printer=False) is False
    records = json.loads((output / "failed_steps_elements.json").read_text(encoding="utf-8"))
    listed = {" ".join(r["step"].split(" ")[:2]): [e["label"] for e in r["elements"]] for r in records}
    assert (len(taps), listed) == (2, {"Press Element": ["Buy", "Basket", "Help"], "Assert Equality": ["Checkout", "Pay"]})


def test_a_failed_test_case_after_the_session_died_saves_nothing_and_still_fails(monkeypatch, tmp_path, fake_appium_up):
    device = Device(SHOP)
    monkeypatch.setattr(appium_webdriver, "Remote", device.remote)
    output = tmp_path / "out"
    project = _project(tmp_path / "project", ["Launch App", "Close And Terminate App", "Assert Presence,Checkout,1"], output)
    assert execute_module.run_project(project, use_printer=False) is False
    assert not list(output.rglob("*failure_Checkout*"))


# --- optics serve: one workspace snapshot ---------------------------------------------------------------------------

async def _serve_session(device):
    started = await expose_api.create_session(expose_api.SessionConfig(
        driver_sources=[{"appium": APPIUM}], elements_sources=[PAGE_SOURCE, SCREENSHOT]))
    session = expose_api.session_manager.get_session(started.session_id)
    await asyncio.to_thread(session.optics.build(AppManagement).launch_app)
    device.log.clear()
    return session


async def _workspace_event(session):
    async with aclosing(expose_api.workspace_generator(session, interval_seconds=0, include_source=True)) as stream:
        return json.loads((await anext(stream))["data"])


def test_a_workspace_snapshot_reads_the_screen_once(monkeypatch):
    device = Device(SHOP)
    monkeypatch.setattr(appium_webdriver, "Remote", device.remote)

    async def snapshot():
        session = await _serve_session(device)
        try:
            return await _workspace_event(session)
        finally:
            expose_api.session_manager.terminate_session(session.session_id)
    data = asyncio.run(snapshot())
    assert ([e.get("text") or e.get("label") for e in data["elements"]][:3], "in.app:id/help" in data["source"]) == (
        ["Buy", "Basket", "Help"], True)
    assert device.reads() == 1


def test_two_callers_snapshotting_at_once_each_get_one_screen_whole(monkeypatch):
    """Every read shows a new screen. Each snapshot's elements and source must come from one read, and a read held for
    one caller must never be handed to the other."""
    shown = iter(range(1, 1000))

    def next_screen():
        n = next(shown)
        return screen(node(f"Screen {n}", "[0,0][200,50]", f"in.app:id/screen_{n}"))
    device = Device(SHOP)
    device.answers["page_source"] = next_screen
    monkeypatch.setattr(appium_webdriver, "Remote", device.remote)

    async def two_at_once():
        session = await _serve_session(device)
        try:
            return await asyncio.gather(_workspace_event(session), _workspace_event(session))
        finally:
            expose_api.session_manager.terminate_session(session.session_id)
    snapshots = asyncio.run(two_at_once())
    seen = []
    for data in snapshots:
        listed = {e.get("text") or e.get("label") for e in data["elements"]}
        in_source = set(re.findall(r'text="(Screen \d+)"', data["source"]))
        assert listed == in_source, "the element list and the page source of one snapshot show one screen"
        seen.append(in_source)
    assert seen[0] != seen[1], "each caller read its own screen"
    assert device.reads() == 2
