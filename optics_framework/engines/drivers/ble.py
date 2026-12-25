import math
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, ValidationError, model_validator

from optics_framework.common import utils
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import invalid_fields
from optics_framework.common.popup_screen import BlankScreen, PopupScreen
from optics_framework.engines.drivers.ble_popup import OCRPopupScreen
from optics_framework.engines.drivers.web_keys import written_key

try:
    import airhand
except ImportError:
    airhand = None

LEGACY_KEYS = frozenset({"device_id", "x_invert", "y_invert", "pixel_width", "pixel_height", "mickeys_width", "mickeys_height"})
SWIPE_MS = 1000
# Android and iOS lift a row or a view for a drag only after a long press, so a drag on a phone holds before it moves.
DRAG_HOLD_MS = 1000
DRAG_MS = 1000
# In frame heights per second; iOS reads a slower drag as a tap at its start, or ignores it.
MIN_DRAG_SPEED = 0.75
WHEEL_LINES = 5
# iOS reads a burst of detents as one flick and reverses its sign: 1-2 move nothing, 8 move 0.46 of an iPhone screen.
IOS_WHEEL_LINES = 8
# iOS sends the wheel to the view under the pointer.
WHEEL_AT = (0.5, 0.5)
DIRECTIONS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
DESKTOP_WHEEL = {"up": (WHEEL_LINES, 0), "down": (-WHEEL_LINES, 0), "left": (0, -WHEEL_LINES), "right": (0, WHEEL_LINES)}
IOS_WHEEL = {"up": (-IOS_WHEEL_LINES, 0), "down": (IOS_WHEEL_LINES, 0)}
# Android ignores the wheel from the dongle; a 0.6-screen drag this slow moves the content 1.08 times, an 800 ms one 1.5 times and up to a screen.
ANDROID_SCROLL_MS = 4000
MEDIA = {"volumeup": "volup", "volumedown": "voldown"}
NO_HID_KEY = frozenset({"power", "camera"})
SEARCH_OPEN_S = 0.6
# iOS ignores an Enter that arrives before Spotlight has listed its results.
SEARCH_RESULTS_S = 1.5
# Keys sent while the app opens are lost.
APP_OPEN_S = 1.5
HOME_TWICE_S = 0.15
# A switcher opened while the app still animates home lays its cards out from that app, not from the home screen.
HOME_SETTLE_S = 1.0
# iOS ignores Cmd+Space for a moment after Home closes Spotlight.
SEARCH_CLOSED_S = 2.5
# Android draws the focus move before an Enter can act on it.
FOCUS_MOVE_S = 0.4
SWITCHER_OPEN_S = 1.2
FLICK_MS = 250
# The cursor stays where it pressed and hides that spot from the camera; the status bar holds nothing a test reads.
PARK = (1.0, 0.0)
LaunchMethod = Literal["search_key", "launcher_key", "drawer_search", "drawer_tap", "drawer_list", "home_icon", "assistant"]
DRAWER_METHODS = frozenset({"drawer_search", "drawer_tap"})
SEEING_METHODS = frozenset({"home_icon", "drawer_list"})
# A search that found the app shows its name twice: the typed query and the result.
SEARCH_SHOWS_NAME = 2
# The icon's middle is about two label heights above its label.
ICON_ABOVE_LABEL = 2.0
# Fractions of the frame height: the status bar, and the band at the top and bottom of an app list that holds its search box.
STATUS_BAR = 0.05
SEARCH_BOX_BAND = 0.25
# A key that opened a screen of its own leaves less than half of the home screen's text; a list that stopped scrolling keeps most of it.
NEW_SCREEN = 0.5
SAME_SCREEN = 0.8
# Scrolls of about 0.65 screens each; an app list of 300 apps is about 12.
LIST_SCROLLS = 15
# A drag from the left edge goes back on iOS, unless it starts over a horizontal scroll view such as a tab pager; the navigation bar holds none.
EDGE_DRAG = ("edge", "a drag from the left edge")
EDGE_DRAG_Y = 0.10
EDGE_DRAG_LENGTH = 0.45
# A back replaces the title in the top band; a key the app ignored leaves it there.
TOP_BAND = 0.15
# The back control at the top left names the page it goes back to, so it stays when a back works.
BACK_LABEL = 0.3
BACK_SETTLE_S = 0.5
# A phone acts on a headset command (opens the voice channel, starts a call) in less than this.
HEADSET_WAIT_S = 5.0
# After the HID link of a host comes up, an iPhone took up to 52 s to bring up its media link, and 31 s for the hands-free link.
SOUND_LINKS_WAIT_S = 60.0
SOUND_LINKS = {"hfp": "hands-free", "a2dp": "media"}
# How long a phone's assistant takes to open the requested app after the voice command is spoken.
ASSISTANT_OPEN_S = 5.0
ASSISTANT_POLL_S = 0.5
DEFAULT_ASSISTANT_PHRASE = "Open {app}"
# More presses of volume up than any Android phone has media volume levels.
MEDIA_VOLUME_STEPS = 30
# The board takes about 20 quick presses before its queue is full; it sends them in less than this.
BUSY_WAIT_S = 0.2
BUSY_TRIES = 10
# A phone that the board refused once does not connect again by itself.
RECONNECT_HINT = ("On the device, open the Bluetooth settings and select airhand HID. "
                  "If it does not connect, forget the airhand rows there and run: airhand pair")
# The board could not leave its last device: the fault is the board's state, not the config's host.
STUCK_BOARD = {
    "stuck": "The board did not let its last device go; unplug the board and plug it in again",
    "restarted": "The board restarted to let its last device go, and the chosen device did not connect",
}
_HOST_HINTS = {
    "not connected": RECONNECT_HINT,
    "restarted": RECONNECT_HINT,
    "stuck": "Unplug the board and plug it in again, then run again.",
    "not secure": "Forget the airhand rows in the device's Bluetooth settings and run: airhand pair",
}
# Only a text that starts with a chevron is a back control: a large title also sits at the top left.
BACK_TAP = ("tap", "a tap on the back control")
BACK_GLYPHS = ("<", "‹", "〈", "❮")


@dataclass(frozen=True)
class Platform:
    # The (dongle method, argument) pairs that go back, tried in order; only a ladder of two or more reads the screen.
    back: tuple[tuple[str, str], ...]
    launcher: Optional[str]
    touch: bool
    media_home: bool
    select_all: str = "ctrl+a"
    # Where the App Switcher shows the last app used, when it is opened from the home screen.
    last_app_card: Optional[float] = None
    # Where a flick that closes that card starts and ends; Android lets a short flick snap back about one time in ten.
    card_flick: tuple[float, float] = (0.5, 0.05)
    # Android reads the dongle's pointer as a relative mouse, so it gets touches.
    finger: bool = False
    # Opens the list of apps with its search box, and the app switcher, when the system search cannot open an app.
    app_list: Optional[str] = None
    switcher: Optional[str] = None
    # Home from an app that the system search opened goes back to the search, so leaving it takes a second Home.
    search_returns: bool = False
    # The wheel detents and pan that scroll each direction; a direction without one drags.
    wheel: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    # How long a Scroll drag lasts, when the screen flings content on by the release speed.
    scroll_ms: Optional[int] = None
    # Presses of a brightness key from the lowest level to the highest; a computer's keys may dim another screen.
    brightness_steps: Optional[int] = None
    assistant: bool = False


PLATFORMS: dict[str, Platform] = {
    "android": Platform(
        (("media", "back"),),
        None,
        touch=True,
        media_home=True,
        last_app_card=0.5,
        card_flick=(0.75, 0.02),
        finger=True,
        app_list="meta",
        switcher="meta+tab",
        scroll_ms=ANDROID_SCROLL_MS,
        brightness_steps=10,
        assistant=True,
    ),
    "ios": Platform(
        (("key", "cmd+["), EDGE_DRAG, BACK_TAP),
        "cmd+space",
        touch=True,
        media_home=True,
        select_all="cmd+a",
        last_app_card=0.5,
        search_returns=True,
        wheel=IOS_WHEEL,
        brightness_steps=16,
        assistant=True,
    ),
    "macos": Platform((("key", "cmd+["),), "cmd+space", touch=False, media_home=False, select_all="cmd+a", wheel=DESKTOP_WHEEL),
    "windows": Platform((("key", "alt+left"),), "ctrl+escape", touch=False, media_home=False, wheel=DESKTOP_WHEEL),
    "linux": Platform((("key", "alt+left"),), None, touch=False, media_home=False, wheel=DESKTOP_WHEEL),
}


class Frame(BaseModel):
    width: PositiveInt
    height: PositiveInt


class Point(BaseModel):
    x: NonNegativeInt
    y: NonNegativeInt


class Capabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    serial: Optional[str] = None
    port: Optional[str] = None
    # The paired device to drive, by its Bluetooth name or address; the dongle drops any other one's link.
    host: Optional[str] = None
    platform: Literal["android", "ios", "macos", "windows", "linux"]
    frame: Frame
    # Some Android launchers start an app search only from a tap on their search box.
    app_search: Optional[Point] = None
    launch: Optional[list[LaunchMethod]] = Field(None, min_length=1)
    # In percent, set on a phone when the session opens: a camera reads a dim screen without glare. None leaves it as it is.
    brightness: Optional[int] = Field(25, ge=0, le=100)
    # Android scales the sound it sends to the board by its media volume, so a session that listens sets it to full.
    media_volume: Optional[Literal["full"]] = "full"
    assistant_phrase: str = DEFAULT_ASSISTANT_PHRASE
    assistant_names: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _refuse_legacy_keys(cls, data: Any) -> Any:
        legacy = sorted(LEGACY_KEYS & set(data)) if isinstance(data, dict) else []
        if legacy:
            raise ValueError(f"{', '.join(legacy)} belong to the v1 ble driver")
        return data

    @model_validator(mode="after")
    def _one_link(self) -> "Capabilities":
        if self.serial is not None and self.port is not None:
            raise ValueError("set serial (the dongle's USB serial number) or port, not both")
        return self

    @model_validator(mode="after")
    def _app_search_in_frame(self) -> "Capabilities":
        box = self.app_search
        if box is not None and (box.x >= self.frame.width or box.y >= self.frame.height):
            raise ValueError(f"app_search ({box.x}, {box.y}) is outside the frame {self.frame.width}x{self.frame.height}")
        return self

    @model_validator(mode="after")
    def _launch_fits_platform(self) -> "Capabilities":
        platform = PLATFORMS[self.platform]
        missing = {
            "launcher_key": platform.launcher is None,
            "drawer_search": platform.app_list is None,
            "drawer_tap": platform.app_list is None or self.app_search is None,
            "drawer_list": platform.app_list is None,
            "home_icon": not platform.media_home,
            "assistant": not platform.assistant,
        }
        refused = [method for method in self.launch or [] if missing.get(method)]
        if refused:
            raise ValueError(f"launch methods {', '.join(refused)} are not available on platform {self.platform} with these capabilities")
        return self

    @model_validator(mode="after")
    def _assistant_settings(self) -> "Capabilities":
        if "{app}" not in self.assistant_phrase:
            raise ValueError("assistant_phrase must include '{app}', for example 'Open {app}'")
        if any(not key.strip() or not value.strip() for key, value in self.assistant_names.items()):
            raise ValueError("assistant_names keys and spoken names must not be empty")
        return self

    @property
    def launch_methods(self) -> list[str]:
        if self.launch:
            return list(self.launch)
        platform = PLATFORMS[self.platform]
        if platform.app_list:
            methods = ["drawer_tap" if self.app_search else "drawer_search"]
        else:
            methods = ["launcher_key"] if platform.launcher else []
        # Some launchers have no app drawer, or give its key to the assistant; their apps sit on the home screen.
        if methods and platform.media_home:
            methods.append("home_icon")
        # The last resort reads the app list page by page, so it needs no search box.
        return methods + ["drawer_list"] if platform.app_list else methods


class BLEDriver(DriverInterface):
    """Drives a device as a Bluetooth keyboard and pointer through an airhand dongle; positions are in ``frame`` pixels."""

    DEPENDENCY_TYPE = "driver_sources"
    NAME = "ble"

    def __init__(self, config: Optional[Dict[str, Any]] = None, event_sdk: Optional[EventSDK] = None):
        if event_sdk is None:
            raise OpticsError(Code.E0101, message="The ble driver needs an EventSDK")
        if airhand is None:
            raise OpticsError(
                Code.E0601,
                message="The ble driver needs the airhand package; install it with: optics setup --install ble",
                hint="Then reconnect or restart whatever runs Optics, such as the optics MCP server: a running process does not load new packages.",
            )
        self.event_sdk = event_sdk
        try:
            self.capabilities = Capabilities(**(config or {}).get("capabilities", {}))
        except ValidationError as exc:
            raise OpticsError(Code.E0503, message=f"Invalid ble capabilities: {invalid_fields(exc, (config or {}).get('capabilities'), 'capabilities')}") from None
        self.platform = PLATFORMS[self.capabilities.platform]
        self._read_screen: Optional[Callable[[], list[dict]]] = None
        self._voice: Optional[Callable[[str], Callable[[], None]]] = None
        self._found_search_box: Optional[tuple[float, float]] = None
        self._opens_with: Optional[str] = None
        self._sound_links_by = 0.0
        self._links_due: set[str] = set()
        self._other_hosts: set[str] = set()
        # Set at the first action, so a dry run leaves the phone as it is.
        self._brightness_due = True
        try:
            with _mapped():
                self._dongle = airhand.Dongle(self.capabilities.serial, port=self.capabilities.port, touch=self.platform.finger)
        except ValueError as exc:
            raise OpticsError(Code.E0503, message=f"{exc} in capabilities.serial") from exc
        internal_logger.info(f"ble dongle ready: {self._dongle.identity}")
        if self.capabilities.host:
            try:
                self._use_host(self.capabilities.host)
            except BaseException:
                self._dongle.close()
                raise

    def sound_board(self) -> "airhand.Dongle":
        """The open board, for the audio source that records through it: the board has one serial link."""
        return self._dongle

    def start_assistant(self) -> None:
        self.await_sound_links("hfp")
        with _headset():
            self._dongle.assistant()
        self._await_headset("hfp", ("audio",), "The phone did not start its assistant")

    def dial(self, number: str) -> None:
        if not re.fullmatch(r"[0-9*#+]+", number):
            raise OpticsError(Code.E0403, message=f"A number to dial has digits, +, * and #, and it is '{number}'")
        self.await_sound_links("hfp")
        with _headset():
            self._dongle.dial(number)
        self._await_headset("call", ("outgoing", "active"), "The phone did not start the call")

    def answer_call(self) -> None:
        self.await_sound_links("hfp")
        with _headset():
            self._dongle.answer()
        self._await_headset("call", ("active",), "The phone did not answer a call")

    def end_call(self) -> None:
        self.await_sound_links("hfp")
        with _headset():
            self._dongle.hang_up()
        self._await_headset("call", ("idle",), "The phone did not end the call")

    def send_tones(self, digits: str) -> None:
        if not re.fullmatch(r"[0-9*#]+", digits):
            raise OpticsError(Code.E0403, message=f"Tones are the keys 0 to 9, * and #, and they are '{digits}'")
        self.await_sound_links("hfp")
        with _headset():
            self._dongle.tones(digits)

    def await_sound_links(self, *links: str) -> None:
        """Wait for these sound links of a host that the session switched to; they come up after its HID link."""
        while self._links_due.intersection(links):
            with _mapped():
                status = self._dongle.audio_status()
            # The links of the host before can still show for a moment.
            if status.get("peer", "").casefold() not in self._other_hosts:
                self._links_due -= {link for link in SOUND_LINKS if status.get(link) != "idle"}
            late = self._links_due.intersection(links)
            if late and time.monotonic() < self._sound_links_by:
                time.sleep(0.5)
            elif late:
                self._links_due -= late
                names = " and ".join(SOUND_LINKS[link] for link in sorted(late))
                internal_logger.warning(f"The phone did not open its {names} link to the board in {SOUND_LINKS_WAIT_S:g} s after the host switch")

    def _await_headset(self, field: str, wanted: tuple[str, ...], failure: str) -> None:
        """Wait until the board's audio status shows that the phone did what the headset command asked."""
        deadline = time.monotonic() + HEADSET_WAIT_S
        while True:
            with _mapped():
                status = self._dongle.audio_status()
            state = status.get(field, "")
            if state in wanted:
                return
            if status.get("hfp") == "idle":
                raise OpticsError(Code.E0109, message="The phone's hands-free link to the board dropped")
            if time.monotonic() >= deadline:
                raise OpticsError(
                    Code.E0405,
                    message=f"{failure}: its {field} state is '{state}'",
                    hint="Make sure the device is unlocked and allows calls and voice commands over Bluetooth; run optics doctor to check the board's sound links.",
                )
            time.sleep(0.2)

    def full_media_volume(self) -> None:
        """Bring an Android phone to full media volume, for the audio source that records it."""
        if self.capabilities.platform != "android" or self.capabilities.media_volume is None:
            return
        try:
            with _mapped():
                for _ in range(MEDIA_VOLUME_STEPS):
                    self._press_media("volup")
        except OpticsError as exc:
            if exc.code == Code.E0106:
                raise
            internal_logger.warning(f"The media volume was not set: {exc}")

    def _use_host(self, host: str) -> None:
        with _mapped():
            try:
                chosen = self._dongle.use(host)
            except airhand.HostUnavailable as exc:
                hint = _HOST_HINTS.get(exc.reason)
                if exc.reason in STUCK_BOARD:
                    raise OpticsError(Code.E0106, message=STUCK_BOARD[exc.reason], cause=exc, hint=hint) from exc
                raise OpticsError(Code.E0501, message=f"capabilities.host '{host}'", cause=exc, hint=hint) from exc
            except airhand.Refused as exc:
                raise OpticsError(Code.E0501, message=f"capabilities.host '{host}'", cause=exc) from exc
        if not chosen.connected:
            with _mapped():
                self._other_hosts = {known.address.casefold() for known in self._dongle.hosts()} - {chosen.address.casefold()}
            self._sound_links_by, self._links_due = time.monotonic() + SOUND_LINKS_WAIT_S, set(SOUND_LINKS)
        internal_logger.info(f"ble host: {chosen.name or chosen.address}")

    def apply_brightness(self) -> None:
        self._brightness_due = False
        steps, level = self.platform.brightness_steps, self.capabilities.brightness
        if steps is None or level is None:
            return
        try:
            with _mapped():
                # Twice the steps reaches the lowest level from any level, so the presses up always end at the same one.
                for _ in range(2 * steps):
                    self._press_media("brightnessdown")
                for _ in range(math.floor(level * steps / 100 + 0.5)):
                    self._press_media("brightnessup")
        except OpticsError as exc:
            if exc.code == Code.E0106:
                self._brightness_due = True
                raise
            internal_logger.warning(f"The screen brightness was not set: {exc}")
            return
        internal_logger.info(f"Screen brightness set to about {level}%")

    def _press_media(self, name: str) -> None:
        """One media key; a board whose queue is full takes it after a short wait."""
        for _ in range(BUSY_TRIES):
            try:
                self._dongle.media(name)
                return
            except airhand.Refused as exc:
                if not re.search(r"(?<!\w)-12(?!\w)", exc.reason or ""):
                    raise
                time.sleep(BUSY_WAIT_S)
        self._dongle.media(name)

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        lost = airhand is not None and isinstance(exc, (airhand.DongleLost, airhand.HostUnavailable))
        return lost or (isinstance(exc, OpticsError) and exc.code == Code.E0106)

    def supports(self, capability: str) -> bool:
        if capability == "point_at":
            return not self.platform.finger
        opens_apps = bool(self.capabilities.launch_methods)
        if capability in ("launch_app", "launch_other_app"):
            return opens_apps
        if capability == "force_terminate_app":
            return opens_apps and self.platform.last_app_card is not None
        return super().supports(capability)

    def device_platform(self) -> Optional[str]:
        return self.capabilities.platform

    def get_driver_session_id(self) -> Optional[str]:
        return self._dongle.identity

    def press_coordinates(self, coor_x: int, coor_y: int, event_name: Optional[str] = None) -> None:
        self._begin_action(event_name)
        with _mapped():
            self._dongle.tap(*self._to_fractions(coor_x, coor_y))
            self._park()

    def point_at(self, point: Optional[tuple[float, float]]) -> None:
        if self.platform.finger:
            self._unsupported("point_at")
        with _mapped():
            if point is None:
                self._park()
            else:
                self._dongle.move(*point)

    def press_percentage_coordinates(self, percentage_x: float, percentage_y: float, repeat: int, event_name: Optional[str] = None) -> None:
        self._begin_action(event_name)
        with _mapped():
            for _ in range(repeat):
                self._dongle.tap(percentage_x / 100, percentage_y / 100)
            self._park()

    def long_press(self, target: Any, seconds: float, event_name: Optional[str] = None) -> None:
        self._begin_action(event_name)
        with _mapped():
            self._dongle.hold(*self._to_fractions(*target), round(seconds * 1000))
            self._park()

    def drag(self, source: Any, target: Any, event_name: Optional[str] = None) -> None:
        start, end = self._to_fractions(*source), self._to_fractions(*target)
        self._begin_action(event_name)
        with _mapped():
            hold_ms = DRAG_HOLD_MS if self.platform.touch else 0
            self._dongle.swipe(start, end, self._drag_ms(start, end, DRAG_MS), hold_ms)
            self._park()

    def swipe(self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: Optional[str] = None) -> None:
        dx, dy = _direction(direction)
        frame = self.capabilities.frame
        end_x = min(max(x_coor + dx * swipe_length, 0), frame.width)
        end_y = min(max(y_coor + dy * swipe_length, 0), frame.height)
        self._begin_action(event_name)
        self._drag(self._to_fractions(x_coor, y_coor), self._to_fractions(end_x, end_y), SWIPE_MS)

    def swipe_percentage(self, x_percentage: int, y_percentage: int, direction: str, swipe_length_percentage: int, event_name: Optional[str] = None) -> None:
        dx, _ = _direction(direction)
        frame = self.capabilities.frame
        length = (frame.width if dx else frame.height) * swipe_length_percentage / 100
        self.swipe(frame.width * x_percentage / 100, frame.height * y_percentage / 100, direction, length, event_name)

    def scroll(self, direction: str, duration: int = 1000, event_name: Optional[str] = None) -> None:
        fractions = utils.SCROLL_FRACTIONS.get(direction)
        if fractions is None:
            raise OpticsError(Code.E0403, message=f"Unknown scroll direction '{direction}'")
        self._begin_action(event_name)
        if self.platform.scroll_ms is not None:
            with _mapped():
                self._dongle.swipe(fractions[:2], fractions[2:], self.platform.scroll_ms)
            return
        wheel = self.platform.wheel.get(direction)
        if wheel is None:
            self._drag(fractions[:2], fractions[2:], int(duration))
            return
        with _mapped():
            if self.platform.touch:
                self._dongle.move(*WHEEL_AT)
            self._dongle.wheel(*wheel)
            self._park()

    def enter_text(self, text: str | utils.SpecialKey, event_name: Optional[str] = None) -> None:
        if isinstance(text, utils.SpecialKey):
            self.press_keycode(text.value, event_name)
            return
        self._begin_action(event_name)
        with _mapped():
            self._dongle.type_text(utils.strip_sensitive_prefix(text))

    def enter_text_using_keyboard(self, text: str | utils.SpecialKey, event_name: Optional[str] = None) -> None:
        self.enter_text(text, event_name)

    def press_keycode(self, keycode: str, event_name: Optional[str] = None) -> None:
        name = _dongle_key(utils.strip_sensitive_prefix(str(keycode)))
        if not name or any(char.isspace() for char in name):
            raise OpticsError(Code.E0403, message="A key name is empty or holds a space or line break")
        if name in NO_HID_KEY:
            self._unsupported(f"press_keycode {name}")
        if name == "back":
            self.go_back(event_name)
            return
        media = MEDIA.get(name, name)
        self._begin_action(event_name)
        with _mapped():
            if name == "search":
                self._search()
            elif media in airhand.MEDIA and (name != "home" or self.platform.media_home):
                self._dongle.media(media)
            else:
                self._dongle.key(name)

    def clear_text(self, event_name: Optional[str] = None) -> None:
        self._begin_action(event_name)
        with _mapped():
            self._dongle.key(self.platform.select_all)
            self._dongle.key("backspace")

    def go_back(self, event_name: Optional[str] = None) -> None:
        self._begin_action(event_name)
        methods = self.platform.back
        before = self._read_texts() if len(methods) > 1 and self._read_screen else None
        if not before:
            self._back_unchecked(methods)
            return
        tried, now = [], before
        for method in methods:
            if not self._send_back(method, now):
                internal_logger.info(f"No back control was read at the top left, so {method[1]} was not sent")
                continue
            tried.append(method[1])
            now = self._read_after(method)
            if not now or _went_back(before, now, self.capabilities.frame):
                return
            internal_logger.info(f"{method[1]} did not go back")
        raise OpticsError(Code.E0405, message=f"Nothing went back: tried {' and '.join(tried)}",
                          hint="Tap the app's own back control, usually at the top left of the screen.")

    def _back_unchecked(self, methods: tuple[tuple[str, str], ...]) -> None:
        self._send_back(methods[0], [])
        if len(methods) > 1:
            internal_logger.warning(f"Sent {methods[0][1]} to go back; the screen was not read, so the back is not checked")

    def _read_after(self, method: tuple[str, str]) -> list[dict]:
        time.sleep(BACK_SETTLE_S)
        rows = self._read_texts() or self._read_texts()
        if not rows:
            internal_logger.warning(f"Sent {method[1]} to go back; the screen was not read after it, so the back is not checked")
        return rows

    def _send_back(self, method: tuple[str, str], rows: list[dict]) -> bool:
        """Send one way back; a tap needs the back control on the screen as last read."""
        if method == EDGE_DRAG:
            self._drag((0.0, EDGE_DRAG_Y), (EDGE_DRAG_LENGTH, EDGE_DRAG_Y), SWIPE_MS)
            return True
        if method == BACK_TAP:
            control = _back_control(rows, self.capabilities.frame)
            if control is None:
                return False
            with _mapped():
                self._dongle.tap(*self._to_fractions(*control))
                self._park()
            return True
        kind, name = method
        with _mapped():
            getattr(self._dongle, kind)(name)
        return True

    def terminate(self) -> None:
        self._dongle.close()

    def launch_app(self, app_identifier: str | None = None, app_activity: str | None = None, event_name: str | None = None) -> None:
        # A session opens the configured app with no name; a ble project configures none, so the screen stays as it is.
        if not app_identifier or not app_identifier.strip():
            return
        self._require("launch_app")
        self._open_app(app_identifier, event_name)

    def launch_other_app(self, app_name: str, event_name: str | None) -> None:
        self._require("launch_other_app")
        self._open_app(app_name, event_name)

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        self._require("force_terminate_app")
        self._open_app(app_name, event_name)
        card = self.platform.last_app_card
        with _mapped():
            self._go_home()
            if self.platform.switcher:
                self._dongle.key(self.platform.switcher)
            else:
                self._dongle.media("home")
                time.sleep(HOME_TWICE_S)
                self._dongle.media("home")
            time.sleep(SWITCHER_OPEN_S)
        start, end = self.platform.card_flick
        self._drag((card, start), (card, end), FLICK_MS)
        with _mapped():
            self._dongle.media("home")
        time.sleep(SWITCHER_OPEN_S)

    def _search(self) -> None:
        if self.platform.launcher:
            self._dongle.key(self.platform.launcher)
        else:
            self._dongle.media("search")

    def attach_screen(self, read: Optional[Callable[[], list[dict]]]) -> None:
        self._read_screen = read

    def attach_voice(self, speak: Optional[Callable[[str], Callable[[], None]]]) -> None:
        self._voice = speak

    def popup_screen(self, source: Optional[str]) -> PopupScreen:
        if self._read_screen is None:
            return BlankScreen()
        frame = self.capabilities.frame
        try:
            strict = self.event_sdk.config_handler.config.strict_element_match
        except AttributeError:
            strict = False
        return OCRPopupScreen(self._read(), frame.width, frame.height, platform=self.capabilities.platform,
                              strict_element_match=strict)

    def _launch_methods(self) -> list[str]:
        if self.capabilities.launch:
            if "assistant" in self.capabilities.launch and self._voice is None:
                raise OpticsError(
                    Code.E0501,
                    message="The assistant launch method speaks through the board; enable airhand under audio_sources",
                )
            return list(self.capabilities.launch)
        methods = self.capabilities.launch_methods
        return [*methods, "assistant"] if self.platform.assistant and self._voice is not None else methods

    def _open_app(self, app_name: str | None, event_name: str | None) -> None:
        name = (app_name or "").strip()
        if not name:
            raise OpticsError(Code.E0403, message="The ble driver opens an app by the name the system search shows; give that name")
        self._begin_action(event_name)
        methods = self._launch_methods()
        if self._read_screen is None:
            self._launch_unchecked(name, methods)
            return
        tried = sorted(methods, key=lambda method: method != self._opens_with)
        for method in tried:
            if self._launched(method, name):
                self._opens_with = method
                if method != methods[0]:
                    internal_logger.warning(f"'{name}' opened with {method} after {', '.join(methods[:methods.index(method)])} did not open it; "
                                            f"to try it first on this device, set capabilities.launch: [{', '.join([method] + [m for m in methods if m != method])}]")
                return
            internal_logger.info(f"{method} did not open '{name}'")
            with _mapped():
                self._go_home()
        raise OpticsError(Code.E0405, message=f"No launch method opened '{name}': tried {', '.join(methods)}. "
                                              "Something such as an alert may cover the home screen; close it, "
                                              "or set capabilities.launch to the methods that open apps on this device")

    def _launch_unchecked(self, name: str, methods: list[str]) -> None:
        blind = [method for method in methods if method not in SEEING_METHODS]
        if not blind:
            raise OpticsError(Code.E0501, message="The home_icon and drawer_list launch methods find the app with the camera; add camera_screenshot and an OCR engine, or another launch method")
        if blind[0] == "assistant":
            self._speak_to_assistant(name)
        else:
            with _mapped():
                box = self._search_box(blind[0])
                self._leave_for_search(blind[0])
                self._open_search(blind[0], box)
                self._type_query(name)
                self._commit(box)
        time.sleep(APP_OPEN_S)
        internal_logger.info(f"Opened '{name}' with {blind[0]}; no camera reads the screen, so the launch is not checked")

    def _launched(self, method: str, name: str) -> bool:
        if method == "assistant":
            return self._launch_assistant(name)
        if method == "home_icon":
            return self._tap_home_icon(name)
        if method == "drawer_list":
            return self._tap_listed_app(name)
        box = self._search_box(method)
        if not self._search_opened(method, box, name):
            return False
        with _mapped():
            self._type_query(name)
        search = self._read()
        if search is None:
            return False
        if len(_labels(search, name)) < SEARCH_SHOWS_NAME:
            return method == "drawer_search" and box is None and self._launched_from_search_box(search, name)
        with _mapped():
            self._commit(box)
        return self._opened(search, method, name)

    def _assistant_phrase(self, name: str) -> str:
        names = self.capabilities.assistant_names
        spoken = names.get(name) or next((value for key, value in names.items() if key.casefold() == name.casefold()), name)
        return self.capabilities.assistant_phrase.replace("{app}", spoken.strip()).strip()

    def _speak_to_assistant(self, name: str) -> None:
        if self._voice is None:
            raise OpticsError(Code.E0501, message="The assistant launch method speaks through the board; enable airhand under audio_sources")
        play = self._voice(self._assistant_phrase(name))
        self.start_assistant()
        play()

    def _prepare_voice(self, name: str) -> Optional[Callable[[], None]]:
        if self._voice is None:
            return None
        try:
            return self._voice(self._assistant_phrase(name))
        except OpticsError as exc:
            if self.capabilities.launch or exc.code != Code.E0501:
                raise
            internal_logger.warning(f"Assistant launch skipped because no voice engine is ready: {exc.message}")
            return None

    def _run_assistant(self, name: str, play: Callable[[], None]) -> bool:
        try:
            self.start_assistant()
            play()
            return True
        except OpticsError as exc:
            if self.capabilities.launch == ["assistant"] or exc.code not in (Code.E0109, Code.E0405):
                raise
            internal_logger.info(f"assistant did not open '{name}': {exc.message}")
            return False

    def _launch_assistant(self, name: str) -> bool:
        play = self._prepare_voice(name)
        if play is None:
            return False
        with _mapped():
            self._go_home()
        before = self._read()
        if before is None or not self._run_assistant(name, play):
            return False
        return self._assistant_opened(before, name)

    def _assistant_opened(self, before: list[dict], name: str) -> bool:
        time.sleep(APP_OPEN_S)
        height = self.capabilities.frame.height
        home = _body(before, height)
        deadline = time.monotonic() + ASSISTANT_OPEN_S
        while True:
            after = self._read()
            if after is None:
                internal_logger.info(f"Could not verify '{name}' with assistant: the camera read failed")
                return False
            if not after:
                internal_logger.info(f"Opened '{name}' with assistant; the camera did not read the screen, so the launch is not checked")
                return True
            if _overlap(home, _body(after, height)) < NEW_SCREEN:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(ASSISTANT_POLL_S)

    def _search_opened(self, method: str, box: Optional[tuple[float, float]], name: str) -> bool:
        """Open the search; false when a phone's screen stayed as it was, since keys typed into the app in front can open any page of it."""
        # A computer's search box leaves most of the screen as it was, so only a phone is checked.
        with _mapped():
            self._leave_for_search(method)
        start = (self._read_texts() or self._read_texts()) if self.platform.touch else []
        with _mapped():
            self._open_search(method, box)
        if not self.platform.touch:
            return True
        opened = self._read_texts() or self._read_texts()
        if not start or not opened:
            internal_logger.info(f"The camera did not read the screen around {method}, so '{name}' was not typed")
            return False
        if _overlap(start, opened) < SAME_SCREEN:
            return True
        if method == "launcher_key":
            # The home screen always opens the system search, so a tap on what this screen shows could hit the app.
            raise OpticsError(Code.E0405, message=f"Home and {self.platform.launcher} left the screen as it was, so '{name}' was not typed. "
                                                  "An app or an alert holds the screen; close it")
        internal_logger.info(f"{method} left the screen as it was, so '{name}' was not typed")
        return False

    def _launched_from_search_box(self, untyped: list[dict], name: str) -> bool:
        """Retry drawer_search through a tap on the app list's search box, when the typing reached no field and the list key opened a screen of its own."""
        box = _search_box_at(untyped, self.capabilities.frame.height)
        with _mapped():
            self._go_home()
        home = self._read()
        if box is None or home is None or _overlap(home, untyped) >= NEW_SCREEN:
            return False
        self._found_search_box = box
        if self._launched("drawer_search", name):
            return True
        self._found_search_box = None
        with _mapped():
            self._go_home()
        return False

    def _search_box(self, method: str) -> Optional[tuple[float, float]]:
        box = self.capabilities.app_search
        if method == "drawer_tap" and box:
            return box.x, box.y
        return self._found_search_box if method == "drawer_search" else None

    def _opened(self, before: Optional[list[dict]], method: str, name: str) -> bool:
        time.sleep(APP_OPEN_S)
        after = self._read() if before is not None else None
        if after is None:
            internal_logger.info(f"Could not verify '{name}' with {method}: the camera read failed")
            return False
        if not after:
            internal_logger.info(f"Opened '{name}' with {method}; the camera did not read the screen, so the launch is not checked")
            return True
        return not any(_near(shown, still) for shown in _labels(before, name) for still in _labels(after, name))

    def _read(self) -> Optional[list[dict]]:
        try:
            return self._read_screen()
        except OpticsError as exc:
            if exc.code in (Code.E0106, Code.E0305):
                raise
            internal_logger.warning(f"The camera did not read the screen: {exc}")
            return None

    def _read_texts(self) -> list[dict]:
        return [row for row in self._read() or [] if _key(row.get("text", ""))]

    def _leave_for_search(self, method: str) -> None:
        if method in DRAWER_METHODS:
            self._dongle.media("home")
            time.sleep(SEARCH_OPEN_S)
        elif self.platform.search_returns:
            # Cmd+Space closes a search that is already open.
            self._go_home()

    def _open_search(self, method: str, box: Optional[tuple[float, float]]) -> None:
        if method in DRAWER_METHODS:
            self._dongle.key(self.platform.app_list)
        elif method == "search_key":
            self._dongle.media("search")
        else:
            self._dongle.key(self.platform.launcher)
        time.sleep(SEARCH_OPEN_S)
        if box:
            self._dongle.tap(*self._to_fractions(*box))
            time.sleep(SEARCH_OPEN_S)

    def _type_query(self, name: str) -> None:
        self._dongle.type_text(name)
        time.sleep(SEARCH_RESULTS_S)

    def _commit(self, box: Optional[tuple[float, float]]) -> None:
        # A tapped box keeps the focus, so Up moves it to the top result; a launcher that searches as keys come opens it on Enter.
        if box:
            self._dongle.key("up")
            time.sleep(FOCUS_MOVE_S)
        self._dongle.key("enter")

    def _tap_home_icon(self, name: str) -> bool:
        with _mapped():
            self._go_home()
        home = self._read()
        labels = _labels(home, name) if home is not None else []
        return bool(labels) and self._tap_icon(home, labels[0], "home_icon", name)

    def _tap_listed_app(self, name: str) -> bool:
        with _mapped():
            self._go_home()
            self._dongle.key(self.platform.app_list)
        time.sleep(SEARCH_OPEN_S)
        shown = self._read()
        for _ in range(LIST_SCROLLS):
            if shown is None:
                return False
            labels = _labels(shown, name)
            if labels:
                return self._tap_icon(shown, labels[0], "drawer_list", name)
            self.scroll("down")
            moved = self._read()
            if moved is not None and not _labels(moved, name) and _overlap(shown, moved) > SAME_SCREEN:
                return False
            shown = moved
        return False

    def _tap_icon(self, rows: list[dict], label: tuple[int, int, int, int], method: str, name: str) -> bool:
        left, top, right, bottom = label
        x = (left + right) / 2
        y = max(top - ICON_ABOVE_LABEL * (bottom - top), 0)
        with _mapped():
            self._dongle.tap(*self._to_fractions(x, y))
            self._park()
        return self._opened(rows, method, name)

    def _go_home(self) -> None:
        self._dongle.media("home")
        time.sleep(HOME_SETTLE_S)
        if self.platform.search_returns:
            self._dongle.media("home")
            time.sleep(SEARCH_CLOSED_S)

    def _drag(self, start: tuple[float, float], end: tuple[float, float], ms: int) -> None:
        with _mapped():
            self._dongle.swipe(start, end, self._drag_ms(start, end, ms))
            self._park()

    def _drag_ms(self, start: tuple[float, float], end: tuple[float, float], ms: int) -> int:
        """``ms``, or less, so the move from ``start`` to ``end`` is not slower than ``MIN_DRAG_SPEED``."""
        frame = self.capabilities.frame
        heights = math.hypot((end[0] - start[0]) * frame.width, (end[1] - start[1]) * frame.height) / frame.height
        return max(1, min(ms, round(1000 * heights / MIN_DRAG_SPEED)))

    def _park(self) -> None:
        """Move the pointer off the screen; a refused move must not make the touch before it count as failed."""
        if not self.platform.touch or self.platform.finger:
            return
        try:
            self._dongle.move(*PARK)
        except (airhand.DongleLost, airhand.HostUnavailable):
            raise
        except airhand.AirhandError as exc:
            internal_logger.warning(f"The pointer was not moved off the screen: {exc}")

    def _require(self, capability: str) -> None:
        if not self.supports(capability):
            self._unsupported(capability)

    def _to_fractions(self, x: float, y: float) -> tuple[float, float]:
        frame = self.capabilities.frame
        return float(x) / frame.width, float(y) / frame.height

    def _begin_action(self, event_name: Optional[str]) -> None:
        if self._brightness_due:
            self.apply_brightness()
        if event_name:
            self.event_sdk.capture_event(event_name)


@contextmanager
def _headset() -> Iterator[None]:
    """A headset command: a phone with no hands-free link to the board cannot take it, and the session is still good."""
    with _mapped():
        try:
            yield
        except airhand.HostUnavailable as exc:
            raise OpticsError(Code.E0109, message="The phone has no hands-free link to the board", cause=exc) from exc


@contextmanager
def _mapped() -> Iterator[None]:
    try:
        yield
    except airhand.HostUnavailable as exc:
        raise OpticsError(Code.E0106, message=str(exc), hint=_HOST_HINTS.get(exc.reason)) from exc
    except airhand.DongleLost as exc:
        raise OpticsError(Code.E0106, message=str(exc)) from exc
    except airhand.WrongFirmware as exc:
        raise OpticsError(Code.E0501, message=str(exc)) from exc
    except airhand.Unsupported as exc:
        raise OpticsError(Code.E0403, message=str(exc)) from exc
    except airhand.AirhandError as exc:
        raise OpticsError(Code.E0401, message=str(exc)) from exc


def _direction(direction: str) -> tuple[int, int]:
    if direction not in DIRECTIONS:
        raise OpticsError(Code.E0403, message=f"Unknown swipe direction '{direction}'")
    return DIRECTIONS[direction]


def _dongle_key(written: str) -> str:
    """The dongle's name for a written key or chord (``ctrl+a``, ``<ctrl> + <enter>``, ``ctrl++``): each part stripped
    and read by ``written_key``, so a key name may be in any case, with or without ``<...>``, ``_``, an Android
    ``KEYCODE_`` prefix or a common synonym; a part it does not know goes to the dongle as written, to refuse."""
    text = written.strip()
    *modifiers, key = [*text[:-2].split("+"), "+"] if text.endswith("++") else text.split("+")
    parts = [part.strip() for part in (*modifiers, key)]
    if not all(parts):
        return text.lower()
    return "+".join([*(part.strip("<>").lower() for part in parts[:-1]), _dongle_name(parts[-1])])


def _dongle_name(written: str) -> str:
    key = written_key(written)
    return key.value if isinstance(key, utils.SpecialKey) else (key or written).lower()


def _key(text: str) -> str:
    return "".join(text.split()).casefold()


def _box(row: dict) -> tuple[int, int, int, int]:
    bounds = row["bounds"]
    return bounds["x1"], bounds["y1"], bounds["x2"], bounds["y2"]


def _same_line(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    short, tall = sorted((a, b), key=lambda box: box[3] - box[1])
    return tall[1] <= (short[1] + short[3]) / 2 <= tall[3]


def _beside(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    """b starts within half a text height of a's end, as the next word of one label does."""
    return b[0] - a[2] <= min(a[3] - a[1], b[3] - b[1]) / 2


def _cut_off(text: str, wanted: str) -> bool:
    """A label the launcher shortened, read as its start and the ellipsis."""
    shown = re.fullmatch(r"(.*[^\W_])[\W_]+", text.strip())
    start = _key(shown.group(1)) if shown else ""
    return len(start) >= 4 and wanted.startswith(start)


def _labels(rows: list[dict], name: str) -> list[tuple[int, int, int, int]]:
    """Boxes of the rows, or runs of words side by side on one line, that read the name, then those that read its cut-off start."""
    wanted = _key(name)
    rows = sorted((row for row in rows if _key(row.get("text", ""))), key=lambda row: _box(row)[0])
    found = []
    for i, row in enumerate(rows):
        run, read = _run_from(rows, i, wanted)
        if read == wanted:
            cut = _key(row["text"]) != wanted and _cut_off(row["text"], wanted)
            found.append((cut, (min(b[0] for b in run), min(b[1] for b in run), max(b[2] for b in run), max(b[3] for b in run))))
    return [box for _, box in sorted(found, key=lambda f: f[0])]


def _run_from(rows: list[dict], start: int, wanted: str) -> tuple[list[tuple[int, int, int, int]], str]:
    """The boxes and joined text of the words from ``rows[start]`` on that read toward ``wanted``."""
    first = rows[start]
    run, read = [_box(first)], _key(first["text"])
    if read != wanted and _cut_off(first["text"], wanted):
        read = wanted
    for row in rows[start + 1:]:
        if read == wanted or not wanted.startswith(read):
            break
        if _same_line(run[-1], _box(row)) and _beside(run[-1], _box(row)):
            run.append(_box(row))
            read += _key(row["text"])
    return run, read


def _search_box_at(rows: list[dict], height: int) -> Optional[tuple[float, float]]:
    """The middle of the text nearest the top or bottom edge that stands alone on its line, as a search box's hint does in an app list."""
    boxes = [_box(row) for row in rows if len(_key(row.get("text", ""))) > 1]

    def edge(box: tuple[int, int, int, int]) -> float:
        middle = (box[1] + box[3]) / 2
        return min(middle, height - middle)

    alone = [
        box for i, box in enumerate(boxes)
        if box[1] > STATUS_BAR * height and edge(box) < SEARCH_BOX_BAND * height
        and not any(_same_line(box, other) for j, other in enumerate(boxes) if j != i)
    ]
    if not alone:
        return None
    left, top, right, bottom = min(alone, key=edge)
    return (left + right) / 2, (top + bottom) / 2


def _overlap(a: list[dict], b: list[dict]) -> float:
    """The share of the texts on either screen that both screens show."""
    first, second = _texts(a), _texts(b)
    both = first | second
    return len(first & second) / len(both) if both else 1.0


def _texts(rows: list[dict]) -> set[str]:
    return {_key(row.get("text", "")) for row in rows} - {""}


def _top_texts(rows: list[dict], frame: Frame) -> set[str]:
    return _texts([
        row for row in rows
        if STATUS_BAR * frame.height <= (_box(row)[1] + _box(row)[3]) / 2 < TOP_BAND * frame.height
        and (_box(row)[0] + _box(row)[2]) / 2 >= BACK_LABEL * frame.width
    ])


def _back_control(rows: list[dict], frame: Frame) -> Optional[tuple[float, float]]:
    """The middle of the one text in the top band's left part that starts with a back chevron."""
    found = [
        _box(row) for row in rows
        if row.get("text", "").strip().startswith(BACK_GLYPHS)
        and STATUS_BAR * frame.height <= (_box(row)[1] + _box(row)[3]) / 2 < TOP_BAND * frame.height
        and _box(row)[0] < BACK_LABEL * frame.width
    ]
    if len(found) != 1:
        return None
    left, top, right, bottom = found[0]
    return (left + right) / 2, (top + bottom) / 2


def _went_back(before: list[dict], after: list[dict], frame: Frame) -> bool:
    """Most of the top band's texts are gone; the whole screen counts when the top band has none."""
    shown, still = _top_texts(before, frame), _top_texts(after, frame)
    if not shown:
        shown, still = _texts(before), _texts(after)
    return len(shown & still) < len(shown) / 2


def _near(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return all(abs(p - q) <= (a[3] - a[1]) / 2 for p, q in zip(a, b))


def _body(rows: list[dict], height: int) -> list[dict]:
    """Screen rows below the status bar."""
    return [row for row in rows if (_box(row)[1] + _box(row)[3]) / 2 >= STATUS_BAR * height]
