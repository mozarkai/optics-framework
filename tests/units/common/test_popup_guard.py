"""PopupGuard against a fake device: no Appium, no clock, no output folder."""
from collections import Counter
from datetime import datetime, timezone
from xml.sax.saxutils import quoteattr

from optics_framework.common.error import Code
from optics_framework.common.popup_guard import GONE_TIMEOUT, Outcome, PopupGuard, PopupIO, PopupRun, Verdict
from optics_framework.engines.drivers.appium_popup import AppiumScreen
from tests.units.popup_helpers import rule

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
STAMP = "2026-10-30T12:00:00.000+00:00"
RUN = "run1"


def node(tag="android.widget.TextView", **attrs):
    return f"<{tag} " + " ".join(f"{k.replace('_', '-')}={quoteattr(v)}" for k, v in attrs.items()) + "/>"


def android(*children):
    return "<hierarchy>" + "".join(children) + "</hierarchy>"


PLAIN = android(node(text="Balance"), node(text="Transfer"))
RATE_US = android(node(text="Balance", package="in.app"), node(resource_id="android:id/alertTitle", text="Rate Us"),
                  node("android.widget.Button", text="Maybe Later"), node("android.widget.Button", text="Rate Now"))
BOUNDED = android(node(text="Balance", package="in.app"), node(resource_id="android:id/alertTitle", text="Rate Us"),
                  node("android.widget.Button", text="Maybe Later", bounds="[100,200][300,260]"))
UPDATE = android(node(resource_id="android:id/alertTitle", text="New update"), node("android.widget.Button", text="Not now"))
COOKIES = android(node(text="Balance", package="in.app"), node(resource_id="android:id/alertTitle", text="We use cookies"),
                  node("android.widget.Button", text="Accept all"))
SESSION = android(node(text="Your session is about to expire"), node("android.widget.Button", text="Continue Session"))
MAPS = "<AppiumAUT><XCUIElementTypeApplication name='Maps'/></AppiumAUT>"
LOCATION = ("Allow “Maps” to use your location?", ["Allow Once", "Allow While Using App", "Don’t Allow"])

SESSION_RULE = rule("Session", check="before_every_step", detect={"text_contains": ["about to expire"]},
                    action={"type": "tap", "target": "Continue Session"})


class Device:
    """A screen that changes when an action hits what dismisses it, and records what was done to it."""

    def __init__(self, source, after=PLAIN, dismisses=("Maybe Later", "Continue Session", "Not now", "Accept all"),
                 dismiss_points=(), system_alert=None, fails=()):
        self.source, self.after, self.dismisses, self.dismiss_points = source, after, set(dismisses), set(dismiss_points)
        self.system_alert, self.fails = system_alert, set(fails)
        self.taps, self.points, self.backs, self.alerts, self.modules = [], [], 0, [], []
        self.saved_images, self.saved_text = [], []
        self.on_module = None

    def _maybe_fail(self, what):
        if what in self.fails:
            raise RuntimeError(f"{what} failed")

    def read_source(self):
        self._maybe_fail("read_source")
        return self.source

    def read_alert(self):
        self._maybe_fail("read_alert")
        return self.system_alert

    def tap(self, target):
        self._maybe_fail(f"tap {target}")
        self.taps.append(target)
        if target in self.dismisses:
            self.source = self.after
            return True
        return False

    def tap_at(self, x, y):
        self.points.append((x, y))
        if (x, y) in self.dismiss_points:
            self.source = self.after

    def back(self):
        self._maybe_fail("back")
        self.backs += 1
        self.source = self.after

    def alert(self, button):
        self.alerts.append(button)
        self.source, self.system_alert = self.after, None

    def run_module(self, name):
        self.modules.append(name)
        if self.on_module:
            self.on_module(name)

    def screenshot(self):
        return None if "screenshot" in self.fails else "frame"

    def io(self):
        return PopupIO(
            read_source=self.read_source, screen_of=AppiumScreen, tap=self.tap, tap_at=self.tap_at, back=self.back,
            alert=self.alert, run_module=self.run_module, read_alert=self.read_alert, screenshot=self.screenshot,
            save_image=lambda image, name: self.saved_images.append(name) or f"{name}.png",
            save_text=lambda text, name: self.saved_text.append((name, text)) or f"{name}.xml",
        )


class Clock:
    def __init__(self):
        self.now = 0.0
        self.on_sleep = None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


def setup(device, *rules):
    run, clock = PopupRun(id=RUN), Clock()
    guard = PopupGuard(lambda: list(rules), device.io(), lambda: run, sleep=clock.sleep, clock=clock, now=lambda: NOW)
    guard.begin_step("press_element", "Balance card")
    return guard, run, clock


def event(**fields):
    """A popup event of the step under test, every field written out."""
    return {
        "type": "popup", "keyword": "press_element", "element": "Balance card", "platform": "android", "app_id": "in.app",
        "check": "on_failure", "rule": None, "matched": [], "popup_kind": None, "popup_text": None, "popup_title": None,
        "verdict": "none", "timestamp": STAMP, "action": "", "popup_gone": None, "dismissed_in_ms": None,
        "step_count": 0, "run_count": 0, "screenshots": [], "page_source": None, "code": None, "stop_run": False,
        **fields,
    }


def rate_us(**fields):
    return event(rule="Rate Us", matched=["text_contains"], popup_kind="in_app", popup_text="Rate Us",
                 popup_title="Rate Us", **fields)


class TestBeforeStep:
    def test_inside_the_module_of_the_rule_that_is_dismissing_the_popup(self):
        device = Device(RATE_US)
        guard, run, _ = setup(device, rule(check="before_every_step", action={"type": "module", "target": "Dismiss Rate Us"}))
        inside = []

        def module(name):
            guard.begin_step("press_element", "Maybe Later")
            inside.extend([guard.before_step(), guard.on_failure()])
            device.source = PLAIN

        device.on_module = module
        assert guard.before_step().verdict is Verdict.HANDLED
        assert inside == [Outcome(Verdict.NONE), Outcome(Verdict.NONE)]
        assert device.modules == ["Dismiss Rate Us"]
        assert run.count("Rate Us") == 1


class TestOnFailure:
    def test_a_popup_that_stays_after_the_tap(self):
        device = Device(RATE_US, after=RATE_US)
        guard, run, clock = setup(device, rule())
        assert guard.on_failure() == Outcome(
            Verdict.STOP, Code.E0408, False, "Popup 'Rate Us' is still on screen after 'tap Maybe Later'")
        assert clock.now == GONE_TIMEOUT
        assert run.drain() == [rate_us(
            verdict="stopped", action="tap Maybe Later", popup_gone=False, step_count=1, run_count=1,
            screenshots=[f"popup_{RUN}_1_before.png", f"popup_{RUN}_1_after.png"],
            page_source=f"popup_{RUN}_1_source.xml", code="E0408",
        )]

    def test_a_popup_that_goes_while_the_guard_waits(self):
        device = Device(RATE_US, after=RATE_US)
        guard, run, clock = setup(device, rule())
        clock.on_sleep = lambda: setattr(device, "source", PLAIN)
        assert guard.on_failure() == Outcome(Verdict.HANDLED, None, False, "")
        assert run.drain()[0]["dismissed_in_ms"] == 500

    def test_an_ios_system_alert_outside_the_page_source(self):
        device = Device(MAPS, system_alert=LOCATION)
        guard, run, _ = setup(device, rule("Location", detect={"text_contains": ["use your location"]},
                                           action={"type": "alert", "target": "Allow While Using App"}))
        assert guard.on_failure().verdict is Verdict.HANDLED
        assert (device.alerts, device.taps, device.points) == (["Allow While Using App"], [], [])
        assert run.drain() == [event(
            platform="ios", app_id="Maps", rule="Location", matched=["text_contains"], popup_kind="system_alert",
            popup_text="Allow “Maps” to use your location? Allow Once Allow While Using App Don’t Allow",
            popup_title="Allow “Maps” to use your location?", verdict="handled", action="alert Allow While Using App",
            popup_gone=True, dismissed_in_ms=0, step_count=1, run_count=1,
            screenshots=[f"popup_{RUN}_1_before.png", f"popup_{RUN}_1_after.png"],
        )]

    def test_a_popup_past_the_per_step_limit(self):
        device = Device(RATE_US)
        guard, run, _ = setup(device, rule(max_per_step=1))
        guard.on_failure()
        device.source = RATE_US
        assert guard.on_failure() == Outcome(
            Verdict.STOP, Code.E0407, False, "Popup 'Rate Us' came back too often (step 1/1, run 1/5)")
        assert device.taps == ["Maybe Later"]
        assert run.drain()[1] == rate_us(verdict="limit", step_count=1, run_count=1,
                                          screenshots=[f"popup_{RUN}_2_before.png"], code="E0407")

    def test_a_popup_past_the_per_run_limit_in_a_later_step(self):
        device = Device(RATE_US)
        guard, run, _ = setup(device, rule(max_per_step=5, max_per_run=1))
        guard.on_failure()
        guard.begin_step("press_element", "Transfer")
        device.source = RATE_US
        assert guard.on_failure() == Outcome(
            Verdict.STOP, Code.E0407, False, "Popup 'Rate Us' came back too often (step 0/5, run 1/1)")
        assert device.taps == ["Maybe Later"]
        assert run.counts == {"Rate Us": Counter(handled=1, limit=1)}

    def test_a_popup_inside_the_module(self):
        device = Device(RATE_US)
        guard, run, _ = setup(
            device, rule(max_per_step=2, action={"type": "module", "target": "Dismiss Rate Us"}),
            rule("Cookies", detect={"text_contains": ["We use cookies"]}, action={"type": "tap", "target": "Accept all"}),
        )
        inside = []

        def module(name):
            device.source = COOKIES
            guard.begin_step("tap", "Close")
            inside.append(guard.on_failure().verdict)
            device.source = PLAIN

        device.on_module = module
        assert guard.on_failure().verdict is Verdict.HANDLED
        assert inside == [Verdict.HANDLED]
        device.source = RATE_US
        guard.on_failure()
        device.source = RATE_US
        assert guard.on_failure().code is Code.E0407
        assert run.counts == {"Cookies": Counter(handled=2), "Rate Us": Counter(handled=2, limit=1)}
