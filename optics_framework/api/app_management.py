import time
from typing import Optional
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.caller_policy import refuse_local_resource
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.strategies import StrategyManager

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
        self.event_sdk: EventSDK = builder.event_sdk
        if self.driver is None:
            internal_logger.error("Driver could not be initialized due to not being provided.")
            # Optionally raise an exception if this should halt execution
            # raise ValueError(f"Driver '{builder.driver_config}' could not be initialized.")
            return
        text_detection = builder.get_text_detection()
        screen = StrategyManager(builder.get_element_source(), text_detection, builder.get_image_detection(), annotate_assertions=False)
        read = screen.get_interactive_elements if screen.sees_screen and text_detection is not None else None
        for driver in self.driver.instances:
            driver.attach_screen(read)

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
        Tears down the active driver session and flushes all pending events.

        Behaviour depends on the configured driver: WebDriver-based drivers
        (Appium, Selenium) call quit(); Playwright closes the page, context,
        and browser; BLE releases held input and closes the serial port. All variants flush pending
        EventSDK events and release the driver reference.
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
            self.event_sdk.capture_event(event_name)

    def enroll_biometrics(self, enrolled: str = "true", event_name: Optional[str] = None) -> None:
        """
        Enrolls the simulated face or fingerprint of an iOS simulator, or removes it, so the app sees biometrics as set up or not.

        An Android emulator is enrolled once by hand and keeps it in its snapshot: set a screen lock in Settings,
        add a fingerprint, and touch the sensor with ``Answer Biometric Prompt`` when Settings asks. Enroll finger 1 only.

        :param enrolled: ``true`` to enroll, ``false`` to remove.
        :param event_name: The event triggering the enrollment, if any.
        """
        flag = str(enrolled).strip().lower()
        if flag not in ("true", "false"):
            raise OpticsError(Code.E0403, f"enrolled must be true or false, not '{enrolled}'")
        self.driver.enroll_biometric(flag == "true")
        if event_name:
            self.event_sdk.capture_event(event_name)

    def answer_biometric_prompt(self, result: str = "match", kind: Optional[str] = None, event_name: Optional[str] = None) -> None:
        """
        Answers the face or fingerprint prompt on screen, on an Android emulator or an iOS simulator.

        A real device's sensor cannot be driven, so there the step fails with E0105.

        :param result: ``match`` to pass the prompt, ``no_match`` to fail it as an unknown face or finger.
        :param kind: ``face`` or ``fingerprint``. Left out, iOS answers with Face ID and Android with a fingerprint,
            the only kind an Android emulator has.
        :param event_name: The event triggering the answer, if any.
        """
        answer = result.strip().lower().replace(" ", "_").replace("-", "_")
        if answer not in ("match", "no_match"):
            raise OpticsError(Code.E0403, f"result must be match or no_match, not '{result}'")
        chosen = kind.strip().lower() if kind else None
        if chosen not in (None, "face", "fingerprint"):
            raise OpticsError(Code.E0403, f"kind must be face or fingerprint, not '{kind}'")
        self.driver.answer_biometric(answer == "match", chosen)
        if event_name:
            self.event_sdk.capture_event(event_name)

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
            self.event_sdk.capture_event(event_name)
