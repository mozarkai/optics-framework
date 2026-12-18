import json
import sys

import pytest

airhand = pytest.importorskip("airhand")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake dongle runs on a pty")

from airhand import _dongle  # noqa: E402
from airhand.testing import FakeDongle  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.utils import SpecialKey  # noqa: E402
from optics_framework.engines.drivers import ble  # noqa: E402
from optics_framework.engines.drivers.ble import BLEDriver  # noqa: E402

OUTSIDE_THE_FIRMWARE = {"numpadequal", "numpadcomma"}
PARK = ("move", "1.0000", "0.0000")


@pytest.fixture
def plugged(monkeypatch):
    monkeypatch.setattr(_dongle, "HOST_WAIT_S", 0.5)
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    for pause in ("SEARCH_OPEN_S", "SEARCH_RESULTS_S", "APP_OPEN_S", "HOME_TWICE_S", "HOME_SETTLE_S", "SEARCH_CLOSED_S", "SWITCHER_OPEN_S", "FOCUS_MOVE_S", "ASSISTANT_OPEN_S", "ASSISTANT_POLL_S"):
        monkeypatch.setattr(ble, pause, 0)
    fakes: list[FakeDongle] = []

    def plug(**behaviour) -> FakeDongle:
        fakes.append(FakeDongle(**behaviour))
        return fakes[-1]

    yield plug
    for fake in fakes:
        fake.unplug()


class Events:
    def __init__(self):
        self.captured: list[str] = []

    def capture_event(self, name):
        self.captured.append(name)

    def send_all_events(self):
        pass


def make_driver(fake: FakeDongle, platform="android", **caps) -> BLEDriver:
    capabilities = {"port": fake.port, "platform": platform, "frame": {"width": 1080, "height": 2340}, **caps}
    driver = BLEDriver(config={"capabilities": capabilities}, event_sdk=Events())
    driver.apply_brightness()
    fake.commands[:] = _without_brightness(fake.commands)
    return driver


def _without_brightness(commands):
    return [command for command in commands if command not in (("media", "brightnessdown"), ("media", "brightnessup"))]


def _brightness_after(commands, steps: int, start: int) -> int:
    level = start
    for command in commands:
        if command == ("media", "brightnessdown"):
            level = max(0, level - 1)
        elif command == ("media", "brightnessup"):
            level = min(steps, level + 1)
    return level


@pytest.mark.parametrize(
    ("platform", "caps", "steps", "level"),
    [
        pytest.param("ios", {}, 16, 4, id="iOS at a quarter by default"),
        pytest.param("android", {}, 10, 3, id="Android at the nearest step by default"),
        pytest.param("ios", {"brightness": 0}, 16, 0, id="iOS at its lowest"),
        pytest.param("ios", {"brightness": None}, 16, None, id="left as it is"),
    ],
)
def test_a_phone_is_at_the_configured_brightness_from_its_first_action(plugged, platform, caps, steps, level):
    fake = plugged()
    driver = BLEDriver(config={"capabilities": {"port": fake.port, "platform": platform, "frame": {"width": 1080, "height": 2340}, **caps}}, event_sdk=Events())
    assert fake.commands == []
    driver.press_keycode("enter")
    assert fake.commands[-1] == ("key", "enter")
    ends = {_brightness_after(fake.commands, steps, start) for start in (0, steps // 2, steps)}
    assert ends == ({level} if level is not None else {0, steps // 2, steps})


PAIRED = [("20:32:C6:02:7B:47", "iPhone"), ("78:ED:BC:25:5A:24", "OnePlus 15")]


@pytest.mark.parametrize(
    ("firmware", "host", "says"),
    [("airhand 0.2.0", "Galaxy", "iPhone (20:32:C6:02:7B:47)"), ("airhand 0.1.7", "iPhone", "airhand setup")],
    ids=["unpaired host", "older firmware"],
)
def test_a_session_that_cannot_reach_its_host_stops(plugged, firmware, host, says):
    fake = plugged(firmware=firmware, hosts=PAIRED)
    with pytest.raises(OpticsError) as stopped:
        make_driver(fake, host=host)
    assert stopped.value.code == Code.E0501
    assert says in str(stopped.value)
    assert not any(words[0] == "use" and words[1] != "any" for words in fake.commands if len(words) > 1)


def test_a_long_press_holds_the_point_for_its_duration(plugged):
    fake = plugged()
    make_driver(fake, "ios").long_press((540, 1170), 1.5)
    assert fake.commands == [("hold", "0.5000", "0.5000", "1500"), PARK]


# The drag moves 0.4 of the screen's height, which takes 533 ms at MIN_DRAG_SPEED.
@pytest.mark.parametrize(("platform", "sent"), [
    pytest.param("android", [("swipe", "0.5000", "0.5000", "0.5000", "0.1000", "533", "1000")], id="Android holds first"),
    pytest.param("ios", [("swipe", "0.5000", "0.5000", "0.5000", "0.1000", "533", "1000"), PARK], id="iOS holds first"),
    pytest.param("linux", [("swipe", "0.5000", "0.5000", "0.5000", "0.1000", "533")], id="a computer moves at once"),
])
def test_a_drag_presses_one_point_and_releases_it_on_the_other(plugged, platform, sent):
    fake = plugged()
    make_driver(fake, platform).drag((540, 1170), (540, 234))
    assert fake.commands == sent


def test_every_optics_key_reaches_the_dongle(plugged):
    driver = make_driver(plugged(), "android")
    refused = {}
    for key in {k.value for k in SpecialKey} - ble.NO_HID_KEY:
        try:
            driver.press_keycode(key)
        except OpticsError as exc:
            refused[key] = exc.code
    assert refused == dict.fromkeys(OUTSIDE_THE_FIRMWARE, Code.E0403)


def blind_project(folder, port, steps):
    (folder / "test_cases").mkdir()
    (folder / "modules").mkdir()
    (folder / "config.yaml").write_text(
        "driver_sources:\n"
        "  - ble:\n"
        "      enabled: true\n"
        f"      capabilities: {{port: '{port}', platform: ios, frame: {{width: 1080, height: 2340}}}}\n"
        "elements_sources: []\n"
        "json_log: false\n"
    )
    (folder / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nDrive blind,Blind steps\n")
    rows = "".join(f"Blind steps,{','.join(step)}\n" for step in steps)
    (folder / "modules" / "modules.csv").write_text(f"module_name,module_step,param_1,param_2\n{rows}")
    return str(folder)


def test_a_project_without_a_camera_runs_by_coordinates_and_keys(plugged, tmp_path):
    from optics_framework.helper.execute import run_project

    fake = plugged()
    folder = blind_project(tmp_path, fake.port, [("Press By Percentage", "50", "50"), ("Enter Text Using Keyboard", "hi")])

    assert run_project(folder, use_printer=False)
    assert _without_brightness(fake.commands) == [("tap", "0.5000", "0.5000"), PARK, ("text", '"hi"'), ("reset",)]


def _row(text, x, y):
    return {"text": text, "bounds": {"x1": x, "y1": y, "x2": x + 30 * len(text), "y2": y + 40}}


class NavigationStack:
    """An iOS app three pages deep that goes back on Cmd+[, a drag from the left edge or a tap on its back control, where the app lets them."""

    def __init__(self, fake, pops_on, chevron, blank=()):
        self.fake, self.pops_on, self.chevron, self.blank = fake, pops_on, chevron, blank
        self.pages, self.seen, self.reads = ["Settings", "General", "About"], 0, 0

    def read(self):
        for command, *args in self.fake.commands[self.seen:]:
            key = (command, args) == ("key", ["cmd+["])
            edge = command == "swipe" and float(args[0]) == 0
            tap = command == "tap" and float(args[0]) * 1080 < 300 and 150 <= float(args[1]) * 2340 <= 190
            if (key and "key" in self.pops_on or edge and "edge" in self.pops_on or tap and "tap" in self.pops_on) and len(self.pages) > 1:
                self.pages.pop()
        self.seen = len(self.fake.commands)
        self.reads += 1
        if self.reads in self.blank:
            return []
        page, back = self.pages[-1], self.pages[-2:-1]
        labels = [f"< {label}" if self.chevron else label for label in back]
        return [_row("12:00", 40, 30), *[_row(label, 40, 150) for label in labels], _row(page, 500, 150), _row(f"{page} list", 40, 1200)]


@pytest.mark.parametrize("pops_on, chevron, blank, sent, page", [
    (("key", "edge"), True, (), ["key"], "General"),
    (("edge",), True, (), ["key", "swipe"], "General"),
    (("tap",), True, (), ["key", "swipe", "tap"], "General"),
    (("tap",), False, (), ["key", "swipe"], None),
    (("edge",), True, (1,), ["key"], "About"),
    (("edge",), True, (2, 3), ["key"], "About"),
], ids=[
    "a stock stack goes back on Cmd+[ once", "an app that ignores Cmd+[ goes back on an edge drag",
    "an app that ignores both goes back on a tap of its chevron", "a top-left text with no chevron is never tapped",
    "a blank first read sends Cmd+[ unchecked", "blank reads after Cmd+[ send nothing more",
])
def test_go_back_on_ios_tries_cmd_bracket_an_edge_drag_then_the_back_control(plugged, pops_on, chevron, blank, sent, page):
    fake = plugged()
    phone = NavigationStack(fake, pops_on, chevron, blank)
    driver = make_driver(fake, "ios")
    driver.attach_screen(phone.read)
    if page:
        driver.go_back()
    else:
        with pytest.raises(OpticsError) as raised:
            driver.go_back()
        assert raised.value.code == Code.E0405
    assert [command[0] for command in fake.commands if command[0] in ("key", "swipe", "tap")] == sent
    assert phone.pages[-1] == (page or "About")


class Springboard:
    """An iPhone in an app that types what it gets into its own search, and opens a page of its own on Enter."""

    def __init__(self, fake, home_works):
        self.fake, self.home_works, self.seen, self.screen, self.query = fake, home_works, 0, "Amazon", ""

    def _apply(self, command, args):
        if command == "media" and args == ["home"] and self.home_works:
            self.screen, self.query = "home", ""
        elif (command, args) == ("key", ["cmd+space"]) and self.screen == "home":
            self.screen = "spotlight"
        elif command == "text":
            self.query = json.loads(args[0])
        elif (command, args) == ("key", ["enter"]) and self.query:
            self.screen = "Amazon" if self.screen == "spotlight" else "Prime payment"

    def read(self):
        for command, *args in self.fake.commands[self.seen:]:
            self._apply(command, args)
        self.seen = len(self.fake.commands)
        rows = {
            "home": [_row("Amazon", 100, 1900), _row("Settings", 400, 1900), _row("Photos", 700, 1900)],
            "spotlight": [_row(self.query or "Search", 40, 200), *([_row(self.query, 40, 400)] if self.query else [])],
            "Amazon": [_row("Amazon", 40, 150), _row(self.query or "Search Amazon", 40, 300), _row("Deals", 40, 600),
                       *([_row(self.query, 40, 450)] if self.query else [])],
        }.get(self.screen, [_row(self.screen, 40, 150)])
        return [_row("12:00", 40, 30), *rows]


@pytest.mark.parametrize("home_works", [True, False], ids=["opens the app from the system search", "types nothing into an app that keeps the screen"])
def test_launch_app_on_ios_types_only_into_the_system_search(plugged, home_works):
    fake = plugged()
    phone = Springboard(fake, home_works)
    driver = make_driver(fake, "ios")
    driver.attach_screen(phone.read)
    if home_works:
        driver.launch_app("Amazon")
    else:
        with pytest.raises(OpticsError) as raised:
            driver.launch_app("Amazon")
        assert raised.value.code == Code.E0405
    assert phone.screen == "Amazon"
    assert any(command[0] == "text" for command in fake.commands) == home_works


class Launcher:
    """A phone whose launcher reacts to the dongle as one kind of real launcher does."""

    APPS = [f"App {n:02}" for n in range(45)] + ["Settings"] + [f"Tool {n:02}" for n in range(6)]

    def __init__(self, fake, opens_list=True, types=False, box_y=None, home=()):
        self.fake, self.opens_list, self.types, self.box_y, self.home = fake, opens_list, types, box_y, home
        self.seen, self.screen, self.query, self.focused, self.page = 0, "home", "", False, 0

    def _rows(self):
        if self.screen == "web":
            return [_row("12:00", 40, 30), _row(self.query or "Search the web", 40, 200), *([_row(self.query, 40, 400)] if self.query else [])]
        if self.screen != "list":
            return [_row("12:00", 40, 30), *({"home": [_row("Search", 300, 2200), *self.home]}.get(self.screen, [_row(self.screen, 40, 150)]))]
        rows = [_row("12:00", 40, 30), _row("All", 300, 150), _row("Categories", 450, 150), _row("Frequently used", 40, 420)]
        if self.box_y:
            rows.append(_row(self.query or "Search", 300, self.box_y))
        if self.query:
            return [*rows, _row(self.query, 40, 900), _row(self.query, 40, 1300)]
        return rows + [_row(app, 40 + 260 * (i % 4), 500 + 350 * (i // 4)) for i, app in enumerate(self.APPS[self.page * 20:][:20])]

    def _tap(self, x, y):
        for row in self._rows():
            b = row["bounds"]
            if row["text"] in self.APPS and b["x1"] - 40 <= x <= b["x2"] + 40 and b["y1"] - 160 <= y <= b["y1"]:
                self.screen = row["text"]
        self.focused = self.screen == "list" and self.box_y is not None and abs(y - self.box_y - 20) < 60
        if self.screen == "home" and abs(y - 2220) < 60:
            self.screen = "web"

    def _takes_text(self):
        return self.screen == "web" or self.screen == "list" and (self.types or self.focused)

    def _apply(self, command, args):
        if command == "media" and args == ["home"]:
            self.screen, self.query, self.focused, self.page = "home", "", False, 0
        elif (command, args) == ("key", ["meta"]) and self.opens_list:
            self.screen = "list"
        elif command == "text" and self._takes_text():
            self.query = json.loads(args[0])
        elif command == "tap":
            self._tap(float(args[0]) * 1080, float(args[1]) * 2340)
        elif command == "swipe" and self.screen == "list":
            self.page = min(self.page + 1, len(self.APPS) // 20)
        elif (command, args) == ("key", ["enter"]) and self.query in self.APPS and self.screen in ("list", "web"):
            self.screen = self.query if self.screen == "list" else "Web results"

    def read(self):
        for command, *args in self.fake.commands[self.seen:]:
            self._apply(command, args)
        self.seen = len(self.fake.commands)
        return self._rows()


@pytest.mark.parametrize("launcher", [
    {"types": True, "box_y": 200},
    {"box_y": 2100},
    {"box_y": 200},
    {},
    {"opens_list": False, "home": [_row("Phone", 100, 1900), _row("Settings", 400, 1900)]},
], ids=["types into its app list", "searches from a box at the bottom", "searches from a box at the top", "has no search box", "has no app list"])
def test_launch_app_opens_the_app_on_any_kind_of_launcher(plugged, launcher):
    fake = plugged()
    phone = Launcher(fake, **launcher)
    driver = make_driver(fake)
    driver.attach_screen(phone.read)
    for _ in range(2):
        before = len(fake.commands)
        driver.launch_app("Settings")
        assert phone.read()[1]["text"] == "Settings"
    assert any(command[0] == "swipe" for command in fake.commands) == (launcher == {})
    assert any(command[0] == "text" for command in fake.commands[before:]) == ("box_y" in launcher)


class AssistantPhone:
    """A phone whose home screen opens an app only when its voice assistant is spoken to."""

    def __init__(self, fake, opens=True, splash=False, overlay=False, ocr_error=False, spotlight=False):
        self.fake, self.opens, self.splash, self.overlay, self.ocr_error, self.spotlight = fake, opens, splash, overlay, ocr_error, spotlight
        self.seen, self.screen, self.spoken = 0, "OldApp", []
        self.events: list[tuple[str, ...]] = []

    def _voice(self, text: str):
        self.events.append(("prepare", text, str(len(self.fake.commands))))

        def play() -> None:
            self.events.append(("play", text, str(self.fake.hfp_state)))
            self.spoken.append(text)
            if self.opens:
                self.screen = text
            elif self.overlay:
                self.screen = "overlay"

        return play

    def _apply(self, command, args):
        if command == "media" and args == ["home"]:
            self.screen = "home"
        elif self.spotlight and (command, args) == ("key", ["cmd+space"]) and self.screen == "home":
            self.screen = "spotlight"
        elif command == "tap" and self.screen == "home":
            self._tap_home(float(args[0]) * 1080, float(args[1]) * 2340)

    def _tap_home(self, x, y):
        for row in [_row("Phone", 100, 1900), _row("Messages", 400, 1900), _row("Camera", 700, 1900)]:
            b = row["bounds"]
            if b["x1"] - 40 <= x <= b["x2"] + 40 and b["y1"] - 160 <= y <= b["y1"]:
                self.screen = row["text"]

    def read(self):
        for command, *args in self.fake.commands[self.seen:]:
            self._apply(command, args)
        self.seen = len(self.fake.commands)
        if self.screen not in ("OldApp", "home", "overlay", "spotlight"):
            if self.ocr_error:
                raise OpticsError(Code.E0401, message="OCR unavailable")
            if self.splash:
                return []
            return [_row("12:00", 40, 30), _row(self.screen, 40, 200), _row("Account", 40, 400), _row("Balance", 40, 600)]
        rows = {
            "home": [_row("Phone", 100, 1900), _row("Messages", 400, 1900), _row("Camera", 700, 1900)],
            "overlay": [_row("Phone", 100, 1900), _row("Messages", 400, 1900), _row("Camera", 700, 1900), _row("Listening", 40, 1600)],
            "spotlight": [_row("Search", 40, 200)],
        }.get(self.screen, [_row("OldApp", 40, 200)])
        return [_row("12:00", 40, 30), *rows]


def _assistant_driver(fake, platform, caps, phone=None, voice=None):
    driver = make_driver(fake, platform, **caps)
    if phone is not None:
        driver.attach_screen(phone.read)
    if voice is not None:
        driver.attach_voice(voice)
    return driver


@pytest.mark.parametrize("case", [
    {"platform": "ios", "caps": {"launch": ["assistant"]}, "app": "Settings", "phrase": "Open Settings", "ok": True, "call": True, "before_hfp": True},
    {"platform": "android", "caps": {"launch": ["assistant"], "assistant_phrase": "Launch {app}", "assistant_names": {"GPay": "Google Pay"}}, "app": "gpay", "phrase": "Launch Google Pay", "ok": True, "call": True},
    {"platform": "ios", "caps": {}, "app": "Settings", "phrase": "Open Settings", "ok": True, "call": True, "repeat": True, "spotlight": True},
    {"platform": "android", "caps": {}, "app": "Settings", "voice": False, "ok": False, "code": Code.E0405, "call": False},
    {"platform": "ios", "caps": {"launch": ["assistant"]}, "app": "Settings", "opens": False, "ok": False, "code": Code.E0405, "call": True},
    {"platform": "ios", "caps": {"launch": ["assistant"]}, "app": "Settings", "opens": False, "overlay": True, "ok": False, "code": Code.E0405, "call": True},
    {"platform": "ios", "caps": {"launch": ["assistant"]}, "app": "Settings", "hfp": "connected", "ok": False, "code": Code.E0405, "call": True},
    {"platform": "android", "caps": {"launch": ["assistant"]}, "app": "Settings", "hfp": "idle", "ok": False, "code": Code.E0109, "call": True},
    {"platform": "ios", "caps": {"launch": ["assistant", "home_icon"]}, "app": "Phone", "hfp": "idle", "ok": True, "call": True, "tapped": True},
    {"platform": "ios", "caps": {"launch": ["assistant"]}, "app": "Settings", "tts_error": True, "ok": False, "code": Code.E0501, "call": False},
    {"platform": "ios", "caps": {}, "app": "Settings", "tts_error": True, "ok": False, "code": Code.E0405, "call": False, "spotlight": True},
    {"platform": "ios", "caps": {"launch": ["assistant"]}, "app": "Settings", "splash": True, "ok": True, "call": True},
    {"platform": "ios", "caps": {"launch": ["assistant"]}, "app": "Settings", "ocr_error": True, "ok": False, "code": Code.E0405, "call": True},
], ids=[
    "iOS prepares phrase before assistant command and opens app",
    "Android applies custom phrase and case-insensitive spoken name",
    "iOS default falls back to assistant and tries it first next time",
    "Android default with no voice never sends assistant command",
    "explicit assistant fails E0405 when screen stays on home",
    "explicit assistant fails E0405 when only compact overlay shows",
    "explicit assistant fails E0405 when voice channel never opens",
    "explicit assistant fails E0109 when hands-free link is idle",
    "assistant failure falls back to next configured launch method",
    "explicit assistant propagates missing TTS E0501 before calling phone",
    "default assistant swallows missing TTS E0501 into E0405",
    "splash screen with no OCR rows after speech succeeds unchecked",
    "OCR failure after speech fails launch with E0405",
])
def test_launch_app_opens_the_app_with_the_voice_assistant(plugged, monkeypatch, case):
    monkeypatch.setattr(ble, "HEADSET_WAIT_S", 0.05)
    fake = plugged(hfp_state=case.get("hfp", "audio"))
    phone = AssistantPhone(fake, opens=case.get("opens", True), splash=case.get("splash", False),
                           overlay=case.get("overlay", False), ocr_error=case.get("ocr_error", False),
                           spotlight=case.get("spotlight", False))

    def missing_tts(_text: str):
        raise OpticsError(Code.E0501, message="tts missing")

    voice = missing_tts if case.get("tts_error") else phone._voice
    if case.get("voice") is False:
        voice = None
    driver = _assistant_driver(fake, case["platform"], case["caps"], phone=phone, voice=voice)
    if case["ok"]:
        driver.launch_app(case["app"])
        if case.get("repeat"):
            before = len(fake.commands)
            driver.launch_app(case["app"])
            assert not any(cmd[0] == "text" for cmd in fake.commands[before:])
    else:
        with pytest.raises(OpticsError) as raised:
            driver.launch_app(case["app"])
        assert raised.value.code == case["code"]
    assert (("call", "assistant", "on") in fake.commands) is case["call"]
    if case.get("before_hfp"):
        assert phone.events[0] == ("prepare", case["phrase"], "0")
        assert phone.events[1] == ("play", case["phrase"], "audio")
    elif case.get("phrase") and case["ok"]:
        assert phone.spoken == [case["phrase"]] * (2 if case.get("repeat") else 1)
    if case.get("tapped"):
        assert any(cmd[0] == "tap" for cmd in fake.commands)


@pytest.mark.parametrize("with_screen", [True, False], ids=["checked", "unchecked"])
def test_explicit_assistant_without_an_airhand_voice_fails_e0501(plugged, with_screen):
    fake = plugged(hfp_state="audio")
    phone = AssistantPhone(fake)
    driver = _assistant_driver(fake, "ios", {"launch": ["assistant"]}, phone=phone if with_screen else None)
    with pytest.raises(OpticsError) as raised:
        driver.launch_app("Settings")
    assert raised.value.code == Code.E0501
    assert fake.commands == []


@pytest.mark.parametrize("caps", [
    {"platform": "macos", "launch": ["assistant"]},
    {"platform": "ios", "assistant_phrase": "Open app"},
    {"platform": "ios", "assistant_names": {"": "Settings"}},
    {"platform": "ios", "assistant_names": {"Settings": "  "}},
], ids=["assistant on desktop", "phrase without placeholder", "empty app key", "empty spoken name"])
def test_invalid_assistant_capabilities_are_refused(plugged, caps):
    config = {"capabilities": {"port": plugged().port, "frame": {"width": 1080, "height": 2340}, **caps}}
    events = Events()
    with pytest.raises(OpticsError) as raised:
        BLEDriver(config=config, event_sdk=events)
    assert raised.value.code == Code.E0503
