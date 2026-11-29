from typing import Optional
from optics_framework.common import utils
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.caller_policy import refuse_local_resource
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.strategies import StrategyManager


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
        self.session = builder.session
        self._config = builder.session_config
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

    @utils.stores_result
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

    @utils.stores_result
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

    @utils.stores_result
    def get_app_version(self, app_package: Optional[str] = None) -> Optional[str]:
        """
        Gets the version of the application.

        :param app_package: The app package/bundle ID to check, or the current app if None.
        :return: The version of the application, or None if not available.
        """
        return self.driver.get_app_version(app_package=app_package) if app_package else self.driver.get_app_version()
