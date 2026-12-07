import time
from typing import Optional
from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.caller_policy import refuse_local_resource
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.session_logs import LogRecord, check_log_options, select_logs
from optics_framework.common.strategies import StrategyManager, changing_screen

_WINDOW_POLL_S = 0.25


def _pick_window(titles: list[str], wanted: str) -> Optional[str]:
    """The title that is ``wanted`` exactly, else the one title that holds it, ignoring case; None when no title does."""
    for matches in ([t for t in titles if t == wanted], [t for t in titles if wanted.casefold() in t.casefold()]):
        if len(matches) == 1:
            return matches[0]
        if matches:
            raise OpticsError(Code.E0403, f"{len(matches)} windows match '{wanted}': {', '.join(repr(t) for t in matches)}. Use a longer part of one title")
    return None


def _no_window(wanted: str, titles: list[str]) -> OpticsError:
    return OpticsError(Code.E0201, f"No window title holds '{wanted}'. The windows are: {', '.join(repr(t) for t in titles) or 'none'}")


class AppManagement:
    """
    A high-level API for managing applications.

    This class provides functionality for launching, terminating,
    and modifying app settings.

    Attributes:
        driver (object): The driver instance for managing applications.
    """

    def __init__(self, builder: OpticsBuilder):
        self.driver: InstanceFallback = builder.get_driver()
        self._config = builder.session_config
        if self.driver is None:
            internal_logger.error("Driver could not be initialized due to not being provided.")
            # Optionally raise an exception if this should halt execution
            # raise ValueError(f"Driver '{builder.driver_config}' could not be initialized.")
            return
        text_detection = builder.get_text_detection()
        sources = builder.get_element_source()
        image_detection = builder.get_image_detection()
        for driver in self.driver.instances:
            owned = InstanceFallback([source for source in sources.instances if getattr(source, "driver", None) is driver])
            screen = StrategyManager(owned, text_detection, image_detection, annotate_assertions=False)

            def read(screen=screen):
                with changing_screen():
                    return screen.get_interactive_elements()

            driver.attach_screen(read if screen.sees_screen and text_detection is not None else None)

    def initialise_setup(self) -> None:
        """
        Sets up the environment for the driver module.

        This method should be called before performing any application
        management operations.

        Not exposed on the Optics SDK because it currently performs no operation and doesn't
        delegate to the driver's own initialise_setup (e.g. AppiumDriver.initialise_setup).
        """
        internal_logger.debug("Initialising setup for AppManagement.")

    def launch_app(self, app_identifier: Optional[str] = None, app_activity: Optional[str] = None, event_name: Optional[str] = None) -> str:
        """
        Launches the specified application.

        :param app_identifier: The app identifier (package name for Android, bundle ID for iOS).
        :param app_activity: The app activity to launch (Android only).
        :param event_name: The event triggering the app launch, if any.
        """
        refuse_local_resource(self._config, app_identifier)
        return self.driver.launch_app(
            app_identifier=app_identifier,
            app_activity=app_activity,
            event_name=event_name,
        )

    def start_appium_session(self, event_name: Optional[str] = None) -> None:
        """
        Starts an Appium session.

        :param event_name: The event triggering the session start, if any.
        """
        self.driver.launch_app(event_name=event_name)

    def get_driver_session_id(self) -> Optional[str]:
        """Return the current driver session id, if available."""
        return self.driver.get_driver_session_id()

    def launch_other_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        """
        Starts another application.

        :param app_name: The package name of the application.
        :param event_name: The event triggering the app start, if any.
        """
        refuse_local_resource(self._config, app_name)
        self.driver.launch_other_app(app_name=app_name, event_name=event_name)

    def close_and_terminate_app(self) -> None:
        """
        Tears down the active driver session.

        Behaviour depends on the configured driver: WebDriver-based drivers
        (Appium, Selenium) call quit(); Playwright closes the page, context,
        and browser; BLE releases held input and closes the serial port. Pending
        EventSDK events are flushed when the owning Optics session ends.
        """
        self.driver.terminate()

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        """
        Forcefully terminates the specified application.

        :param app_name: The name of the application to terminate.
        :param event_name: The event triggering the forced termination, if any.
        """
        self.driver.force_terminate_app(app_name=app_name, event_name=event_name)

    def get_app_version(self, app_package: Optional[str] = None) -> Optional[str]:
        """
        Gets the version of the application.

        :param app_package: The app package/bundle ID to check, or the current app if None.
        :return: The version of the application, or None if not available.
        """
        return self.driver.get_app_version(app_package=app_package) if app_package else self.driver.get_app_version()

    def get_window_titles(self) -> list[str]:
        """
        Gets the titles of the app's windows, or of the browser's tabs, the one in use first.

        :return: The window titles.
        """
        return self.driver.window_titles()

    def switch_window(self, title: str, timeout: str = "10", event_name: Optional[str] = None) -> None:
        """
        Acts on another window of the app, or another browser tab, from this step on.

        The window title must be ``title``, or be the only title that holds it, ignoring case.
        The step waits up to ``timeout`` seconds for the window to open. On a desktop app,
        every window is already on the screen that the keywords read; the step brings this one to the front.

        :param title: The title of the window, or a part of it.
        :param timeout: The seconds to wait for the window.
        :param event_name: The event triggering the switch, if any.
        """
        deadline = time.monotonic() + float(timeout)
        while (found := _pick_window(titles := self.driver.window_titles(), title)) is None:
            if time.monotonic() >= deadline:
                raise _no_window(title, titles)
            time.sleep(_WINDOW_POLL_S)
        self.driver.switch_window(found)
        if event_name:
            self.session.event_sdk.capture_event(event_name)

    def close_window(self, title: Optional[str] = None, event_name: Optional[str] = None) -> None:
        """
        Closes a window of the app, or a browser tab.

        :param title: The title of the window, or a part of it, as Switch Window matches it. Without it, the window in use closes.
        :param event_name: The event triggering the close, if any.
        """
        found = None
        if title:
            titles = self.driver.window_titles()
            found = _pick_window(titles, title)
            if found is None:
                raise _no_window(title, titles)
        self.driver.close_window(found)
        if event_name:
            self.session.event_sdk.capture_event(event_name)

    def get_logs(
        self, level: str = "info", since_last_call: bool | str = False, contains: Optional[str] = None, max_lines: str = "100",
    ) -> list[LogRecord]:
        """
        Gets the app's or browser's log lines from this session: logcat on Android and Android TV and the system
        and crash logs on iOS through Appium, the console and uncaught page errors on Playwright (every tab, popup
        and frame), and Chrome's browser log on Selenium. Secrets are masked. Logcat keeps the lines of the app the
        session names, a crash included; the iOS system log holds every app on the device, so filter it with
        contains. A driver that keeps no logs refuses the keyword.

        :param level: The lowest level to return: error, warning, info or all.
        :param since_last_call: Only lines that arrived after the last Get Logs that set it. Lines that read filters out are not returned later.
        :param contains: Only lines that hold this text, ignoring case.
        :param max_lines: At most this many lines, the newest.
        :return: The lines, oldest first, as {timestamp, level, source, message}.
        """
        since = utils.to_bool(since_last_call)
        # Refused before the read, which moves the since_last_call cursor past lines this call would not return.
        check_log_options(level, max_lines)
        return select_logs(self.driver.read_logs(since), level, contains, max_lines, since)

    def enroll_biometrics(self, enrolled: str = "true", event_name: Optional[str] = None) -> None:
        """
        Enroll or unenroll biometrics on an iOS simulator so Answer Biometric Prompt can run.

        On Android this keyword raises E0105: enroll a fingerprint once in the emulator Settings
        (needs a screen lock) and keep that state in the AVD snapshot. Real devices also raise E0105.

        :param enrolled: true to enroll, false to unenroll. Default: true.
        :param event_name: The event triggering the enrollment, if any.
        """
        self.driver.enroll_biometric(enrolled=utils.to_bool(enrolled, True), event_name=event_name)

    def answer_biometric_prompt(
        self, result: str = "match", kind: Optional[str] = None, event_name: Optional[str] = None
    ) -> None:
        """
        Pass or fail the open fingerprint / Face ID / Touch ID prompt on an emulator or simulator.

        ``result`` is ``match`` or ``no_match``. ``kind`` is iOS only: ``face`` or ``touch`` (Face ID or Touch ID).
        On Android, fingerprint id 1 is treated as enrolled and a never-enrolled id models failure.
        Real devices raise E0105.

        :param result: match or no_match. Default: match.
        :param kind: face or touch on iOS; omit on Android.
        :param event_name: The event triggering the answer, if any.
        """
        wanted = str(result).strip().lower()
        if wanted not in ("match", "no_match"):
            raise OpticsError(
                Code.E0403, message=f"'result' must be match or no_match, got '{str(result)[:20]}'"
            )
        self.driver.answer_biometric(
            match=(wanted == "match"),
            kind=None if kind is None or str(kind).strip() == "" else str(kind).strip(),
            event_name=event_name,
        )
