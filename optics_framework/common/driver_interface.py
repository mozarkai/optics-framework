import ast
import functools
import inspect
import textwrap
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, NamedTuple, NoReturn, Optional

from optics_framework.common.error import Code, OpticsError, PartlyActed, plain
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.popup_screen import BlankScreen, PopupScreen
from optics_framework.common.session_logs import LogRecord


@dataclass(frozen=True)
class AlertButton:
    """A button on a system alert outside the app's page source, pressed through ``DriverInterface.answer_alert``."""

    label: str



@contextmanager
def nth_press(done: int, repeat: int) -> Iterator[None]:
    """Around press ``done`` (from 0) of ``repeat``. A press that fails after an earlier one went through raises
    ``PartlyActed``, so the step ends instead of pressing again through another result or value."""
    try:
        yield
    except Exception as e:
        if done == 0:
            raise
        raise_if_session_dead(e)
        raise PartlyActed(f"The press failed after {done} of {repeat} presses: {plain(e)}", cause=e) from e

class StepObservation(NamedTuple):
    source_kind: str
    source: str | None
    pending_requests: dict[str, int] | None = None


@functools.cache
def _only_refuses(method: Callable[..., Any]) -> bool:
    """Whether the whole body of ``method`` raises NotImplementedError or calls ``_unsupported``."""
    try:
        body = ast.parse(textwrap.dedent(inspect.getsource(inspect.unwrap(method)))).body[0].body  # type: ignore[attr-defined]
    except (OSError, TypeError, SyntaxError):
        return False
    if isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    return len(body) == 1 and ast.unparse(body[0]).startswith(("raise NotImplementedError", "self._unsupported("))


class ScreenChange(StrEnum):
    """A change to how the screen shows the app that leaves the app's own state alone, except ``RELOAD``."""

    SCROLL = "scroll"
    VIEWPORT = "viewport"
    COLOR_SCHEME = "color_scheme"
    RELOAD = "reload"


class DriverInterface(ABC):
    """
    Abstract base class for application drivers.

    This interface enforces the implementation of essential methods
    for interacting with applications.
    """

    @abstractmethod
    def launch_app(
        self,
        app_identifier: str | None = None,
        app_activity: str | None = None,
        event_name: str | None = None,
    ) -> Optional[str]:
        """Launch an application and return its session ID if available."""
        pass

    def launch_other_app(self, app_name: str, event_name: str | None) -> None:
        """Launch an application."""
        self._unsupported("launch_other_app")

    def get_app_version(self) -> str:
        """Get the version of the application."""
        self._unsupported("get_app_version")

    @abstractmethod
    def press_coordinates(self, coor_x: int, coor_y: int, event_name: Optional[str] = None) -> None:
        """Press an element by absolute coordinates."""
        pass

    def press_element(self, element: str, repeat: int, event_name: Optional[str] = None) -> None:
        """Press an element using Appium."""
        self._unsupported("press_element")

    def press_percentage_coordinates(self, percentage_x: float, percentage_y: float, repeat: int, event_name: Optional[str] = None) -> None:
        """Press an element by percentage coordinates."""
        self._unsupported("press_percentage_coordinates")

    @abstractmethod
    def enter_text(self, text: str, event_name: Optional[str] = None) -> None:
        """Enter text into an element."""
        pass

    def press_keycode(self, keycode: str, event_name: Optional[str] = None) -> None:
        """Press a key code."""
        self._unsupported("press_keycode")

    def enter_text_element(self, element: str, text: str, event_name: Optional[str] = None) -> None:
        """Enter text into an element."""
        self._unsupported("enter_text_element")

    @abstractmethod
    def enter_text_using_keyboard(self, text: str, event_name: Optional[str] = None) -> None:
        """Enter text using the keyboard."""
        pass

    @abstractmethod
    def clear_text(self, event_name: Optional[str] = None) -> None:
        """Clear text from an element."""
        pass

    def clear_text_element(self, element: str, event_name: Optional[str] = None) -> None:
        """Clear text from an element."""
        self._unsupported("clear_text_element")

    def swipe(self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: Optional[str] = None) -> None:
        """Swipe in a specified direction starting at ``(x_coor, y_coor)`` for ``swipe_length`` pixels."""
        self._unsupported("swipe")

    def swipe_percentage(self, x_percentage: int, y_percentage: int, direction: str, swipe_length_percentage: int, event_name: Optional[str] = None) -> None:
        """Swipe in a specified direction by percentage; ``x_percentage``, ``y_percentage`` (start position) and ``swipe_length_percentage`` are 0-100 percentages of the screen width and height."""
        self._unsupported("swipe_percentage")

    def swipe_element(self, element: str, direction: str, swipe_length: int, event_name: Optional[str] = None) -> None:
        """Swipe an element in a specified direction."""
        self._unsupported("swipe_element")

    @abstractmethod
    def scroll(self, direction: str, duration: int, event_name: Optional[str] = None) -> None:
        """Scroll in a specified direction."""
        pass

    def get_text_element(self, element: str) -> str:
        """Get the text of an element."""
        self._unsupported("get_text_element")

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        """Forcefully terminates the specified application."""
        self._unsupported("force_terminate_app")

    @abstractmethod
    def terminate(self) -> None:
        """Terminate the application."""
        pass

    def get_driver_session_id(self) -> Optional[str]:
        """Return the underlying Appium session ID if supported by the driver."""
        self._unsupported("get_driver_session_id")

    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        """Execute JavaScript/script in the current context."""
        self._unsupported("execute_script")

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        return False

    def is_element_enabled(self, element: Any) -> bool:
        return element.is_enabled()

    def is_element_checked(self, element: Any) -> bool:
        return element.is_selected()

    # Optional: drivers override these only where the platform has the concept.
    def go_back(self, event_name: Optional[str] = None) -> None:
        self._unsupported("go_back")

    def start_assistant(self) -> None:
        """Start the device's voice assistant, and return when it listens."""
        self._unsupported("start_assistant")

    def dial(self, number: str) -> None:
        """Start a call to ``number``."""
        self._unsupported("dial")

    def answer_call(self) -> None:
        self._unsupported("answer_call")

    def end_call(self) -> None:
        """End the call, or refuse the one that rings."""
        self._unsupported("end_call")

    def send_tones(self, digits: str) -> None:
        """Press keypad keys in the call."""
        self._unsupported("send_tones")

    def rotate(self, orientation: str, event_name: Optional[str] = None) -> None:
        """Turn the screen to ``portrait`` or ``landscape``."""
        self._unsupported("rotate")

    def background_app(self, seconds: float, event_name: Optional[str] = None) -> None:
        """Put the app in the background for ``seconds``, then bring it back to the front."""
        self._unsupported("background_app")

    def set_network(self, state: str, event_name: Optional[str] = None) -> None:
        """Cut the session's network (``offline``) or give it back (``online``)."""
        self._unsupported("set_network")

    def get_clipboard_text(self) -> str:
        """Return the plaintext text on the device clipboard."""
        self._unsupported("get_clipboard_text")

    def set_clipboard_text(self, text: str, event_name: Optional[str] = None) -> None:
        """Put plaintext ``text`` on the device clipboard."""
        self._unsupported("set_clipboard_text")

    def uses_host_clipboard(self) -> bool:
        """Whether the session's clipboard is the one of the machine the driver runs on, as a headed browser's is."""
        return False

    def device_platform(self) -> Optional[str]:
        """The device family the driver drives, such as ``android`` or ``ios``; None when it does not know."""
        return None

    def point_at(self, point: Optional[tuple[float, float]]) -> None:
        """Show the pointer at ``point``, as fractions of the screen's width and height, without pressing; ``None`` moves it off the screen."""
        self._unsupported("point_at")

    def long_press(self, target: Any, seconds: float, event_name: Optional[str] = None) -> None:
        """Press ``target``, a located element or an ``(x, y)`` point, and hold it for ``seconds`` before releasing."""
        self._unsupported("long_press")

    def drag(self, source: Any, target: Any, event_name: Optional[str] = None) -> None:
        """Press ``source``, move to ``target`` while pressed and release there; each is a located element or an ``(x, y)`` point."""
        self._unsupported("drag")

    def pinch(self, target: Any, distance: int = 200, event_name: Optional[str] = None) -> None:
        """Pinch inward with two fingers centered on ``target``, a located element or an ``(x, y)`` point."""
        self._unsupported("pinch")

    def zoom(self, target: Any, distance: int = 200, event_name: Optional[str] = None) -> None:
        """Zoom outward with two fingers spreading from ``target``, a located element or an ``(x, y)`` point."""
        self._unsupported("zoom")

    def pinch_percentage(
        self, percentage_x: float, percentage_y: float, distance: int = 200, event_name: Optional[str] = None
    ) -> None:
        """Pinch inward centered at ``(percentage_x, percentage_y)`` of the screen."""
        self._unsupported("pinch_percentage")

    def zoom_percentage(
        self, percentage_x: float, percentage_y: float, distance: int = 200, event_name: Optional[str] = None
    ) -> None:
        """Zoom outward centered at ``(percentage_x, percentage_y)`` of the screen."""
        self._unsupported("zoom_percentage")

    def window_titles(self) -> list[str]:
        """The titles of the app's windows, or a browser's tabs, the one the session acts on first."""
        self._unsupported("window_titles")

    def switch_window(self, title: str) -> None:
        """Act on the window whose title is exactly ``title`` from now on."""
        self._unsupported("switch_window")

    def close_window(self, title: Optional[str] = None) -> None:
        """Close the window whose title is exactly ``title``, or the one the session acts on."""
        self._unsupported("close_window")

    def execute_main_script(self, script: str) -> Any:
        """Run JavaScript in the main process of an Electron app and return its value."""
        self._unsupported("execute_main_script")

    def handle_dialogs(self, accept: bool, text: Optional[str] = None) -> None:
        """Accept or dismiss the alert, confirm and prompt dialogs that come next; ``text`` answers a prompt."""
        self._unsupported("handle_dialogs")

    def dialog_message(self) -> Optional[str]:
        """The message of the last dialog the session answered, or None."""
        self._unsupported("dialog_message")

    def upload_files(self, element: Any, paths: list[str]) -> None:
        """Give ``paths`` to the file field ``element`` is, or to the file chooser it opens."""
        self._unsupported("upload_files")

    def wait_for_download(self, name: Optional[str], timeout_s: float, folder: str) -> str:
        """Save the next download whose file name holds ``name`` into ``folder`` and return its path."""
        self._unsupported("wait_for_download")

    def vary_screen(self, change: ScreenChange, size: Optional[tuple[int, int]] = None) -> Callable[[], None]:
        """Make ``change`` (``size`` is the viewport's width and height) and return what puts the screen back."""
        self._unsupported("vary_screen")

    def wait_for_response(self, url: str, method: Optional[str], status: Optional[int], timeout_s: float) -> dict[str, Any]:
        """Claim the first completed matching response whose request began after the last action."""
        self._unsupported("wait_for_response")

    def mock_response(self, url: str, status: int, body: str, content_type: str) -> None:
        """Answer each fetch or XHR request that fits ``url`` with this response; the newest mock that fits wins."""
        self._unsupported("mock_response")

    def clear_mocks(self) -> None:
        """Let every request reach its server again."""
        self._unsupported("clear_mocks")

    def use_virtual_authenticator(self) -> None:
        """Create and use passkeys with a made-up device that approves every prompt."""
        self._unsupported("use_virtual_authenticator")

    def read_alert(self) -> Optional[tuple[str, list[str]]]:
        self._unsupported("read_alert")

    def answer_alert(self, button: str) -> None:
        self._unsupported("answer_alert")

    def select_option(self, element: Any, option: str, event_name: Optional[str] = None) -> bool:
        """Choose ``option`` in a native list, or raise if selection fails. Return False for other controls."""
        return False

    def supports(self, capability: str) -> bool:
        """Whether this driver's ``capability`` method can run in the session, so agents are offered only what works."""
        return not _only_refuses(getattr(type(self), capability))

    def session_notes(self) -> list[str]:
        """What the driver learned at the start of the session that its user must know, one sentence each."""
        return []

    def _unsupported(self, capability: str) -> NoReturn:
        raise OpticsError(
            Code.E0105,
            message=f"'{capability}' is not supported by the {type(self).__name__} driver.",
        )

    def connect(self) -> Optional[tuple[str, str]]:
        """Start the driver's session before the first step of a run, where the driver has a session to start.

        Returns what names the one physical device that the session got, where the driver knows it."""
        return None

    def validate_case_isolation(self) -> None:
        """Refuse case_isolation when this driver cannot give each case a fresh session that it owns."""
        self._unsupported("case_isolation")

    def start_isolated_case(self) -> None:
        """Replace the previous case's session state with a fresh one for the next case and its hooks."""
        self._unsupported("case_isolation")

    def keep_alive(self) -> None:
        """Send the session's server one cheap command, so it does not end a session that waits for its turn."""

    def enable_repeat_observation(self) -> None:
        """Start collecting optional browser signals before the first repeat step."""

    def observe_repeat_step(self) -> StepObservation | None:
        """Look at a running session without starting it or waiting for its screen to settle."""
        return None

    def start_run_artifacts(self, output_dir: str) -> Callable[[bool], list[Path]] | None:
        """Optionally start collecting artifacts and return their finalizer."""
        return None

    def attach_screen(self, read: Optional[Callable[[], list[dict]]]) -> None:
        """Hands the driver a reader of the session's screen rows, or None when nothing reads the screen."""

    def attach_voice(self, speak: Optional[Callable[[str], Callable[[], None]]]) -> None:
        """Hands the driver a voice that prepares spoken words and returns what plays them into the device, or None."""

    def apply_brightness(self) -> None:
        """Sets the screen to the brightness the driver is configured for, raising only when the session is lost; a driver without one leaves it as it is."""

    def popup_screen(self, source: Optional[str]) -> PopupScreen:
        """The popup guard's view of ``source``, this driver's page source or None when it could not be read. A driver that can read popups overrides this."""
        return BlankScreen()

    def read_logs(self, since_last_call: bool = False, own_only: bool = False) -> list[LogRecord]:
        """The app's or browser's log lines this session has seen, oldest first; with ``since_last_call``, only those after the last such read.

        With ``own_only``, a source that cannot yet tell the session's lines from others keeps only those it can."""
        self._unsupported("read_logs")

    def unscoped_logs(self) -> Optional[str]:
        """Why this session's logs hold lines of other apps or tabs, or None when they hold only its own."""
        return None
