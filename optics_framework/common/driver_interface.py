import ast
import functools
import inspect
import textwrap
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, ClassVar, NoReturn, Optional, NamedTuple
from enum import StrEnum
from pathlib import Path

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.popup_screen import BlankScreen, PopupScreen
from optics_framework.common.session_logs import LogRecord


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
        """
        Launch an application.

        :param event_name: The event triggering the app launch.
        :type event_name: str
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: The session ID of the launched application, if available.
        :rtype: Optional[str]
        """
        pass

    @abstractmethod
    def launch_other_app(self, app_name: str, event_name: str | None) -> None:
        """
        Launch an application.

        :param event_name: The event triggering the app launch.
        :type event_name: str
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def get_app_version(self) -> str:
        """
        Get the version of the application.

        :return: The version of the application.
        :rtype: str
        """
        pass

    @abstractmethod
    def press_coordinates(self, coor_x: int, coor_y: int, event_name: Optional[str] = None) -> None:
        """
        Press an element by absolute coordinates.
        :param coor_x: X coordinate of the press.
        :param coor_y: Y coordinate of the press.
        :param repeat: Number of times to repeat the press.
        :param event_name: The event triggering the press.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def press_element(self, element: str, repeat: int, event_name: Optional[str] = None) -> None:
        """
        Press an element using Appium.
        :param element: The element to be pressed.
        :param event_name: The event triggering the press.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def press_percentage_coordinates(self, percentage_x: float, percentage_y: float, repeat: int, event_name: Optional[str] = None) -> None:
        """
        Press an element by percentage coordinates.
        :param percentage_x: X coordinate of the press.
        :param percentage_y: Y coordinate of the press.
        :param repeat: Number of times to repeat the press.
        :param event_name: The event triggering the press.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def enter_text(self, text: str, event_name: Optional[str] = None) -> None:
        """
        Enter text into an element.
        :param element: The element to receive the text.
        :param text: The text to be entered.
        :param event_name: The event triggering the text entry.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def press_keycode(self, keycode: str, event_name: Optional[str] = None) -> None:
        """
        Press a key code.
        :param keycode: The key code to be pressed.
        :param event_name: The event triggering the key press.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def enter_text_element(self, element: str, text: str, event_name: Optional[str] = None) -> None:
        """
        Enter text into an element.
        :param element: The element to receive the text.
        :param text: The text to be entered.
        :param event_name: The event triggering the text entry.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def enter_text_using_keyboard(self, text: str, event_name: Optional[str] = None) -> None:
        """
        Enter text using the keyboard.
        :param text: The text to be entered.
        :param event_name: The event triggering the text entry.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def clear_text(self, event_name: Optional[str] = None) -> None:
        """
        Clear text from an element.
        :param element: The element to receive the text.
        :param event_name: The event triggering the text clearing.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def clear_text_element(self, element: str, event_name: Optional[str] = None) -> None:
        """
        Clear text from an element.
        :param element: The element to receive the text.
        :param event_name: The event triggering the text clearing.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def swipe(self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: Optional[str] = None) -> None:
        """
        Swipe in a specified direction.
        :param x_coor: The starting x coordinate of the swipe.
        :param y_coor: The starting y coordinate of the swipe.
        :param direction: The direction of the swipe.
        :param swipe_length: The length of the swipe in pixels.
        :param event_name: The event triggering the swipe.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def swipe_percentage(self, x_percentage: int, y_percentage: int, direction: str, swipe_length_percentage: int, event_name: Optional[str] = None) -> None:
        """
        Swipe in a specified direction by percentage.
        :param x_percentage: The starting x coordinate of the swipe as a percentage of the screen width (0-100).
        :param y_percentage: The starting y coordinate of the swipe as a percentage of the screen height (0-100).
        :param direction: The direction of the swipe.
        :param swipe_length_percentage: The percentage of the screen to swipe (0-100).
        :param event_name: The event triggering the swipe.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def swipe_element(self, element: str, direction: str, swipe_length: int, event_name: Optional[str] = None) -> None:
        """
        Swipe an element in a specified direction.
        :param element: The element to be swiped.
        :param direction: The direction of the swipe.
        :param duration: The duration of the swipe.
        :param event_name: The event triggering the swipe.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def scroll(self, direction: str, duration: int, event_name: Optional[str] = None) -> None:
        """
        Scroll in a specified direction.
        :param direction: The direction of the scroll.
        :param duration: The duration of the scroll.
        :param event_name: The event triggering the scroll.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def get_text_element(self, element: str) -> str:
        """
        Get the text of an element.
        :param element: The element to get the text from.
        :return: The text of the element.
        :rtype: str
        """
        pass

    @abstractmethod
    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        """
        Forcefully terminates the specified application.
        :param app_name: The name of the application to terminate.
        :param event_name: The event triggering the forced termination, if any.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def terminate(self) -> None:
        """
        Terminate the application.
        :return: None
        :rtype: None
        """
        pass

    @abstractmethod
    def get_driver_session_id(self) -> Optional[str]:
        """
        Return the underlying Appium session ID if supported by the driver.

        For non-Appium drivers, raise NotImplementedError.
        :return: The Appium session ID if available, otherwise None.
        :rtype: Optional[str]
        """
        pass

    @abstractmethod
    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        """
        Execute JavaScript/script in the current context.

        :param script: The JavaScript code or script command to execute.
        :type script: str
        :param *args: Optional arguments to pass to the script.
        :param event_name: The event triggering the script execution, if any.
        :type event_name: Optional[str]
        :return: The result of the script execution.
        :rtype: Any
        :raises NotImplementedError: If the method is not implemented in a subclass.
        """
        pass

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

    def rotate(self, orientation: str, event_name: Optional[str] = None) -> None:
        """Turn the screen to ``portrait`` or ``landscape``."""
        self._unsupported("rotate")

    def background_app(self, seconds: float, event_name: Optional[str] = None) -> None:
        """Put the app in the background for ``seconds``, then bring it back to the front."""
        self._unsupported("background_app")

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

    def _unsupported(self, capability: str) -> NoReturn:
        raise OpticsError(
            Code.E0105,
            message=f"'{capability}' is not supported by the {type(self).__name__} driver.",
        )

    def connect(self) -> Optional[tuple[str, str]]:
        """Start the driver's session before the first step of a run, where the driver has a session to start.

        Returns what names the one physical device that the session got, where the driver knows it."""
        return None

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

    def apply_brightness(self) -> None:
        """Sets the screen to the brightness the driver is configured for, raising only when the session is lost; a driver without one leaves it as it is."""

    def popup_screen(self, source: Optional[str]) -> PopupScreen:
        """The popup guard's view of ``source``, this driver's page source or None when it could not be read. A driver that can read popups overrides this."""
        return BlankScreen()

    # session migration (#351): a driver opts in only when its backend keeps the session and a new client can attach
    supports_session_migration: ClassVar[bool] = False

    def session_location(self) -> tuple[str | None, str | None]:
        """The resolved backend endpoint and device identifier, when the driver knows them."""
        return None, None

    def get_reattach_params(self) -> dict[str, Any]:
        """What another process needs to ``reattach`` to this live backend session; holds no server URL or secret."""
        self._unsupported("get_reattach_params")

    def reattach(self, params: dict[str, Any]) -> str:
        """Attach to the live backend session ``params`` names and return its id.

        Strict: when that session is gone it raises, and never starts a new one in its place.
        """
        self._unsupported("reattach")

    def terminate_verified(self) -> None:
        """End a portable session. Raise if the backend cannot confirm termination."""
        self.terminate()

    def detach(self) -> None:
        """Let go of the backend session without ending it, so ``reattach`` can pick it up.

        A driver that cannot keep its session alive without this process ends it instead.
        """
        self.terminate()

    def read_logs(self, since_last_call: bool = False) -> list[LogRecord]:
        """The app's or browser's log lines this session has seen, oldest first; with ``since_last_call``, only those after the last such read."""
        self._unsupported("read_logs")
