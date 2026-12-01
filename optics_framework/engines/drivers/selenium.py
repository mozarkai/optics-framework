import json
import time

from selenium import webdriver
from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException, WebDriverException
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.remote.file_detector import LocalFileDetector, UselessFileDetector
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select
from typing import Any, Dict, Optional
from optics_framework.common.utils import TEXT_OR_VALUE_JS, SpecialKey, strip_sensitive_prefix, url_matches
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.session_liveness import is_webdriver_server_unreachable
from optics_framework.common.logging_config import internal_logger, redact_secret_values
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.error import Code, OpticsError


class SeleniumDriver(DriverInterface):
    DEPENDENCY_TYPE = "driver_sources"
    NAME = "selenium"
    ACTION_NOT_SUPPORTED = "Action not supported in Selenium."
    SETUP_NOT_INITIALIZED = "Selenium setup not initialized. Call start_session() first."
    DEFAULT_ELEMENT_TIMEOUT_MS = 10000
    _OPTICS_CAPABILITIES = frozenset({"browserURL", "element_timeout_ms", "network_capture"})
    RESPONSE_POLL_S = 0.1
    _RESPONSE_RECORDER_JS = """
if (window.__opticsResponses === undefined) {
  window.__opticsResponses = [];
  window.__opticsResponseId = 0;
  const LIMIT = 1000000;
  const keep = (entry) => {
    entry.id = window.__opticsResponseId++;
    window.__opticsResponses.push(entry);
    if (window.__opticsResponses.length > 100) window.__opticsResponses.shift();
  };
  const text = (body) => body && body.length > LIMIT ? body.slice(0, LIMIT) : (body || '');
  const readBody = async (clone) => {
    // Read the clone in chunks that stop at LIMIT, so a long body never fills the memory.
    if (!clone.body) { try { return await clone.text(); } catch (e) { return ''; } }
    const reader = clone.body.getReader();
    let body = '';
    try {
      while (body.length <= LIMIT) {
        const chunk = await reader.read();
        if (chunk.done) break;
        body += new TextDecoder().decode(chunk.value, { stream: true });
      }
    } catch (e) {}
    try { reader.releaseLock(); } catch (e) {}
    return body.slice(0, LIMIT);
  };
  const headersOf = (raw) => {
    const headers = {};
    (raw || '').trim().split(/[\\r\\n]+/).forEach((line) => {
      const at = line.indexOf(':');
      if (at > 0) headers[line.slice(0, at).trim().toLowerCase()] = line.slice(at + 1).trim();
    });
    return headers;
  };
  const fetch = window.fetch;
  if (fetch) {
    window.fetch = function (input, init) {
      const method = (init && init.method) || (input && input.method) || 'GET';
      return fetch.apply(this, arguments).then((response) => {
        let copy;
        try { copy = response.clone(); } catch (e) { return response; }
        readBody(copy).then((body) => {
          const headers = {};
          response.headers.forEach((value, name) => { headers[name.toLowerCase()] = value; });
          keep({
            url: response.url,
            method: method,
            status: response.status,
            headers: headers,
            body: body,
          });
        }).catch(() => {});
        return response;
      });
    };
  }
  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__opticsMethod = method;
    // One listener per XHR object, so a reused XHR records each response once.
    if (!this.__opticsRecord) {
      this.__opticsRecord = true;
      this.addEventListener('load', () => {
        let body = '';
        try {
          if (this.responseType === 'json') body = JSON.stringify(this.response);
          else if (this.responseType === '' || this.responseType === 'text') body = this.responseText;
        } catch (e) {}
        keep({
          url: this.responseURL,
          method: this.__opticsMethod || 'GET',
          status: this.status,
          headers: headersOf(this.getAllResponseHeaders()),
          body: text(body),
        });
      });
    }
    return open.apply(this, arguments);
  };
  return true;
}
return false;
"""

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        return isinstance(exc, InvalidSessionIdException) or is_webdriver_server_unreachable(exc)

    def __init__(self, config: Optional[Dict[str, Any]] = None, event_sdk: Optional[EventSDK] = None):
        self.driver: Optional[webdriver.Remote] = None
        if event_sdk is None:
            internal_logger.error("No EventSDK instance provided to Selenium driver.")
            raise ValueError("Selenium driver requires an EventSDK instance.")
        self.event_sdk: EventSDK = event_sdk
        if config is None:
            internal_logger.error(
                f"No configuration found for {self.DEPENDENCY_TYPE}: {self.NAME}"
            )
            raise ValueError("Selenium driver not enabled in config")

        self.selenium_server_url: str = config.get("url", "http://localhost:4444/wd/hub")
        self.capabilities = config.get("capabilities", {})
        if not self.capabilities:
            internal_logger.error("No capabilities found in config")
            raise ValueError("Selenium capabilities not found in config")

        self.browser_url: str = str(self.capabilities.get("browserURL", "about:blank"))
        self.element_timeout_s: float = int(self.capabilities.get("element_timeout_ms", self.DEFAULT_ELEMENT_TIMEOUT_MS)) / 1000
        self.network_capture: bool = bool(self.capabilities.get("network_capture", False))
        self.initialized = True

    def start_session(
        self,
        browser_url: str | None = None,
        browser_name: str | None = None,
        event_name: str | None = None,
    ) -> webdriver.Remote:
        """
        Start a new Selenium session with the specified browser.
        Optionally override browser_url and browser_name.
        """
        if self.driver is not None:
            return self.driver

        all_caps = {key: value for key, value in self.capabilities.items() if key not in self._OPTICS_CAPABILITIES}
        browser_name_val = self._get_browser_name(all_caps, browser_name)
        options = self._get_browser_options(browser_name_val)
        if browser_url:
            self.browser_url = browser_url
        internal_logger.debug(f"Final capabilities being applied: {redact_secret_values(all_caps)}")

        self._set_options_capabilities(options, all_caps)

        try:
            self.driver = webdriver.Remote(
                command_executor=self.selenium_server_url,
                options=options
            )
            if event_name:
                internal_logger.debug(
                    f"Starting Selenium session with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(
                f"Started Selenium session at {self.selenium_server_url} with browser: {browser_name_val}")
        except Exception as e:
            internal_logger.error(f"Failed to start Selenium session: {e}")
            raise
        return self.driver

    def _get_browser_name(self, all_caps: dict, browser_name: str | None) -> str:
        if browser_name:
            all_caps["browserName"] = browser_name
        browser_name_val = all_caps.get("browserName")
        if not browser_name_val:
            raise ValueError("'browserName' capability is required.")
        return browser_name_val.lower()

    def _get_browser_options(self, browser_name_val: str):
        if browser_name_val == "chrome":
            options = ChromeOptions()
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_experimental_option("excludeSwitches", ["enable-automation"])
        elif browser_name_val == "firefox":
            options = FirefoxOptions()
        else:
            raise ValueError(f"Unsupported browser: {browser_name_val}")
        return options

    def _set_options_capabilities(self, options: Any, final_caps: dict):
        for key, value in final_caps.items():
            if isinstance(options, ChromeOptions) and key == options.KEY:
                self._add_chrome_options(options, value)
            else:
                options.set_capability(key, value)

    @staticmethod
    def _add_chrome_options(options: ChromeOptions, chrome_options: dict):
        # to_capabilities() rebuilds goog:chromeOptions from the options object, so a capability set directly is dropped.
        for arg in chrome_options.get("args", []):
            options.add_argument(arg)
        for name, value in chrome_options.items():
            if name == "excludeSwitches":
                value = list(dict.fromkeys([*options.experimental_options.get(name, []), *value]))
            if name != "args":
                options.add_experimental_option(name, value)

    def require_webdriver(self) -> webdriver.Remote:
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        return self.driver

    def terminate(self, event_name: str | None = None) -> None:
        """End the current Selenium session."""
        if self.driver is not None:
            try:
                self.driver.quit()
                internal_logger.debug("Selenium session ended")
                if event_name:
                    internal_logger.debug(
                        f"Ending Selenium session with event: {event_name}")
                    self.event_sdk.capture_event(event_name)
            except Exception as e:
                internal_logger.error(f"Failed to end Selenium session: {e}")
            finally:
                self.driver = None
                self.event_sdk.send_all_events()

    def wait_for_response(self, url: str, status: Optional[int], timeout_s: float) -> dict[str, Any]:
        if not self.network_capture:
            raise OpticsError(
                Code.E0501,
                message="Wait For Response needs capabilities.network_capture: true on the selenium driver.",
            )
        driver = self.require_webdriver()
        self._install_response_recorder()
        deadline = time.monotonic() + timeout_s
        seen_statuses: list[int] = []
        while True:
            response = self._matching_response(driver, url, status, seen_statuses)
            if response is not None:
                return response
            if time.monotonic() >= deadline:
                raise OpticsError(
                    Code.E0401,
                    message=self._missing_response_message(url, status, timeout_s, seen_statuses),
                )
            time.sleep(self.RESPONSE_POLL_S)

    def _matching_response(
        self, driver: webdriver.Remote, url: str, status: Optional[int], seen_statuses: list[int],
    ) -> Optional[dict[str, Any]]:
        for record in self._recorded_responses(driver):
            response_id = record.get("id")
            if not url_matches(url, record.get("url", "")):
                continue
            if status is not None and record.get("status") != status:
                seen_statuses.append(record.get("status"))
                continue
            self._mark_consumed(driver, response_id)
            return {
                "url": record.get("url", ""),
                "method": record.get("method", ""),
                "status_code": record.get("status"),
                "headers": record.get("headers") or {},
                "body": self._response_body(record),
            }
        return None

    def _recorded_responses(self, driver: webdriver.Remote) -> list[dict[str, Any]]:
        try:
            # The consumed marks live in the page too, so each document keeps its own.
            return driver.execute_script(
                "return (window.__opticsResponses || []).filter((r) => !((window.__opticsConsumed || {})[r.id]));"
            )
        except WebDriverException as e:
            internal_logger.debug("Could not read the recorded responses: %s", e)
            return []

    def _mark_consumed(self, driver: webdriver.Remote, response_id: Any) -> None:
        try:
            driver.execute_script(
                "window.__opticsConsumed = window.__opticsConsumed || {}; window.__opticsConsumed[arguments[0]] = true;",
                response_id,
            )
        except WebDriverException as e:
            internal_logger.debug("Could not mark the response as consumed: %s", e)

    @staticmethod
    def _missing_response_message(url: str, status: Optional[int], timeout_s: float, seen_statuses: list[int]) -> str:
        seen = list(dict.fromkeys(seen_statuses))
        if seen:
            return f"Responses to '{url}' came with status {', '.join(map(str, seen))}, not {status}, within {timeout_s:g}s."
        return f"No response whose URL holds '{url}' came within {timeout_s:g}s."

    def _install_response_recorder(self) -> None:
        if not self.network_capture:
            return
        try:
            installed = self.require_webdriver().execute_script(self._RESPONSE_RECORDER_JS)
        except WebDriverException as e:
            internal_logger.debug("Could not install the response recorder: %s", e)
            return
        if installed:
            internal_logger.debug("Installed the response recorder in the page.")

    @staticmethod
    def _response_body(record: dict[str, Any]) -> Any:
        body = record.get("body", "")
        if "json" in (record.get("headers") or {}).get("content-type", "").lower():
            try:
                return json.loads(body)
            except ValueError:
                pass
        return body

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        """
        Forcefully terminates the specified application.
        :param app_name: The name of the application to terminate.
        :param event_name: The event triggering the forced termination, if any.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        try:
            self.driver.close()
            internal_logger.debug(f"Forcefully terminated app: {app_name}")
            if event_name:
                self.event_sdk.capture_event(event_name)
        except Exception as e:
            internal_logger.error(f"Failed to force terminate app {app_name}: {e}")
            raise RuntimeError(f"Selenium failed to force terminate app: {e}")

    def launch_app(
        self,
        app_identifier: str | None = None,
        app_activity: str | None = None,
        event_name: str | None = None,
    ) -> None:
        """Launch the web application by navigating to the browser URL."""
        if self.driver is None:
            self.start_session(
                browser_url=app_identifier,
                browser_name=app_activity,
                event_name=event_name,
            )
        try:
            self.driver.get(self.browser_url)
            self._install_response_recorder()
            if event_name:
                internal_logger.debug(
                    f"Launching app at {self.browser_url} with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(
                f"Launched web app at {self.browser_url} with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to launch app at {self.browser_url}: {e}")
            raise

    def launch_other_app(self, app_name: str, event_name):
        try:
            if self.driver is None:
                raise RuntimeError(self.SETUP_NOT_INITIALIZED)
            self.driver.get(app_name)
            self._install_response_recorder()
            if event_name:
                internal_logger.debug(
                    f"Launching other app at {app_name} with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(f"Launched other app at {app_name} with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to launch other app at {app_name}: {e}")
            raise RuntimeError(f"Selenium failed to launch other app: {e}")

    def window_titles(self) -> list[str]:
        return [title for _, title in self._titled_windows()]

    def switch_window(self, title: str) -> None:
        self.require_webdriver().switch_to.window(self._handle_titled(title))

    def close_window(self, title: str | None = None) -> None:
        driver = self.require_webdriver()
        current = self._current_handle()
        closing = self._handle_titled(title) if title else current
        if closing is None:
            raise OpticsError(Code.E0201, "The window in use is already closed")
        driver.switch_to.window(closing)
        driver.close()
        if remaining := driver.window_handles:
            driver.switch_to.window(current if current in remaining else remaining[-1])

    def _current_handle(self) -> str | None:
        try:
            return self.require_webdriver().current_window_handle
        except NoSuchWindowException:
            return None

    def _titled_windows(self) -> list[tuple[str, str]]:
        """Each window handle with its title, the one in use first; reading a title switches to its window and back."""
        driver = self.require_webdriver()
        current = self._current_handle()
        titled = []
        try:
            for handle in [*([current] if current else []), *(h for h in driver.window_handles if h != current)]:
                driver.switch_to.window(handle)
                titled.append((handle, driver.title))
        finally:
            if current:
                driver.switch_to.window(current)
        return titled

    def _handle_titled(self, title: str) -> str:
        handle = next((handle for handle, t in self._titled_windows() if t == title), None)
        if handle is None:
            raise OpticsError(Code.E0201, f"No window is titled '{title}'")
        return handle

    def select_option(self, element, option: str, event_name: str | None = None) -> bool:
        if element.tag_name.lower() != "select":
            return False
        timestamp = self.event_sdk.get_current_time_for_events()
        Select(element).select_by_visible_text(option)
        if event_name:
            self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        return True

    def upload_files(self, element: Any, paths: list[str]) -> None:
        field = None if isinstance(element, tuple) else self.require_webdriver().execute_script(
            "const el = arguments[0]; return el.type === 'file' ? el : el.control || null;", element,
        )
        if field is None or field.get_attribute("type") != "file":
            raise OpticsError(Code.E0105, "Selenium cannot answer a file chooser: name the file field or its label")
        driver = self.require_webdriver()
        try:
            with driver.file_detector_context(LocalFileDetector):
                field.send_keys("\n".join(paths))
        except WebDriverException as e:
            # A Grid takes the files uploaded; a lone driver server has no upload command and reads the paths itself.
            if "unknown command" not in (e.msg or ""):
                raise
            with driver.file_detector_context(UselessFileDetector):
                field.send_keys("\n".join(paths))

    def press_element(self, element, repeat: int = 1, event_name: str | None = None) -> None:
        """
            Press (click) a located Selenium WebElement a specified number of times.

            Args:
                element: The WebElement to click (can be XPath string or WebElement)
                repeat: Number of times to click the element (default: 1)
                event_name: Optional name of the event for logging
            """
        try:
            timestamp = None
            for _ in range(repeat):
                timestamp = self.event_sdk.get_current_time_for_events()
                element.click()
            internal_logger.debug(
                f"Pressed element {repeat} times with event: {event_name}")
            if event_name and timestamp is not None:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to press element: {e}")
            raise


    # Placeholder implementations for remaining abstract methods
    def get_app_version(self) -> str:
        raise NotImplementedError

    def press_coordinates(self, coor_x: int, coor_y: int, event_name: str | None = None) -> None:
        """Click at specific screen coordinates using JavaScript (limited support)."""
        try:
            script = f"""
            var element = document.elementFromPoint({coor_x}, {coor_y});
            if (element) element.click();
            """
            timestamp = self.event_sdk.get_current_time_for_events()
            self.driver.execute_script(script)
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
            internal_logger.debug(f"Clicked at coordinates ({coor_x}, {coor_y}) with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to click at coordinates: {e}")
            raise

    def press_percentage_coordinates(self, percentage_x: float, percentage_y: float, repeat: int = 1, event_name: str | None = None) -> None:
        """Click based on screen percentage coordinates."""
        try:
            size = self.driver.get_window_size()
            abs_x = int(size['width'] * percentage_x / 100)
            abs_y = int(size['height'] * percentage_y / 100)
            self.press_coordinates(abs_x, abs_y, event_name=event_name)
        except Exception as e:
            internal_logger.error(f"Failed to click using percentage coordinates: {e}")
            raise


    def enter_text(self, text: str, event_name: str | None = None) -> None:
        """Selenium needs a focused element to type into."""
        if self.driver is None:
            raise RuntimeError(
                "Selenium session not started. Call start_session() first.")

        active_element = self.driver.switch_to.active_element
        if active_element:
            if text == "KEYS.ENTER":
                timestamp = self.event_sdk.get_current_time_for_events()
                active_element.send_keys(Keys.ENTER)
            else:
                timestamp = self.event_sdk.get_current_time_for_events()
                active_element.send_keys(strip_sensitive_prefix(text))
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
            internal_logger.debug(f"Typed '{text}' into active element with event: {event_name}")
        else:
            internal_logger.error("No active element to type into.")
            raise RuntimeError("No active element to type into.")

    def enter_text_element(self, element, text: str, event_name: str | None = None) -> None:
        """Enter text into a specific Selenium WebElement."""
        if self.driver is None:
            raise RuntimeError(
                "Selenium session not started. Call start_session() first.")
        try:
            element.clear()  # Clear existing text first
            timestamp = self.event_sdk.get_current_time_for_events()
            element.send_keys(strip_sensitive_prefix(text))
            internal_logger.debug(
                f"Entered text '{text}' into element with event: {event_name}")
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to enter text into element: {e}")
            raise

    def press_keycode(self, keycode: str, event_name: str | None = None) -> None:
        """Selenium does not support raw keycodes. Log a warning."""
        self._raise_action_not_supported()

    def enter_text_using_keyboard(self, text: str | SpecialKey, event_name: Optional[str] = None):
        key_map = {
            SpecialKey.ENTER: Keys.ENTER,
            SpecialKey.TAB: Keys.TAB,
            SpecialKey.BACKSPACE: Keys.BACKSPACE,
            SpecialKey.SPACE: Keys.SPACE,
            SpecialKey.ESCAPE: Keys.ESCAPE,
        }

        try:
            active_element = self.driver.switch_to.active_element
            timestamp = self.event_sdk.get_current_time_for_events()
            if isinstance(text, SpecialKey):
                active_element.send_keys(key_map[text])
            else:
                active_element.send_keys(strip_sensitive_prefix(text))
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to enter input using keyboard: {e}")
            raise RuntimeError(f"Selenium failed to enter input: {e}")

    def clear_text(self, event_name: str | None = None) -> None:
        """Clear the active element (if possible)."""
        try:
            active_element = self.driver.switch_to.active_element
            if event_name:
                self.event_sdk.capture_event(event_name)
            active_element.clear()
            internal_logger.debug(f"Cleared text in active element with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to clear active element: {e}")
            raise


    def clear_text_element(self, element, event_name: str | None = None) -> None:
        try:
            if event_name:
                self.event_sdk.capture_event(event_name)
            element.clear()
            internal_logger.debug(f"Cleared text in specified element with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to clear element: {e}")
            raise


    def swipe(self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: str | None = None) -> None:
        self._raise_action_not_supported()

    def swipe_percentage(self, x_percentage: int, y_percentage: int, direction: str, swipe_length_percentage: int, event_name: str | None = None) -> None:
        self._raise_action_not_supported()

    def swipe_element(self, element, direction: str, swipe_length: int, event_name: str | None = None) -> None:
        self._raise_action_not_supported()

    def scroll(self, direction: str, duration: int = 1000, event_name: str | None = None) -> None:
        try:
            if event_name:
                self.event_sdk.capture_event(event_name)
            if direction == "down":
                self.driver.execute_script("window.scrollBy(0, window.innerHeight);")
            elif direction == "up":
                self.driver.execute_script("window.scrollBy(0, -window.innerHeight);")
            elif direction == "right":
                self.driver.execute_script("window.scrollBy(window.innerWidth, 0);")
            elif direction == "left":
                self.driver.execute_script("window.scrollBy(-window.innerWidth, 0);")
            internal_logger.debug(f"Scrolled {direction} with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to scroll {direction}: {e}")
            raise

    def is_element_enabled(self, element) -> bool:
        return element.get_attribute("aria-disabled") != "true" and element.is_enabled()

    def is_element_checked(self, element) -> bool:
        aria = element.get_attribute("aria-checked")
        return aria == "true" if aria in ("true", "false") else element.is_selected()

    def go_back(self, event_name: Optional[str] = None) -> None:
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        if event_name:
            self.event_sdk.capture_event(event_name)
        self.driver.back()

    def get_text_element(self, element) -> str:
        return element.parent.execute_script(f"return ({TEXT_OR_VALUE_JS})(arguments[0]);", element)

    def _raise_action_not_supported(self) -> None:
        internal_logger.warning(self.ACTION_NOT_SUPPORTED)
        raise NotImplementedError(self.ACTION_NOT_SUPPORTED)

    def get_driver_session_id(self) -> Optional[str]:
        """Not applicable for Selenium; raise NotImplementedError."""
        raise NotImplementedError("Driver session id is not yet implemented for Selenium driver")

    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        """
        Execute JavaScript in the current browser context.

        :param script: The JavaScript code to execute.
        :type script: str
        :param *args: Optional arguments to pass to the script.
        :param event_name: The event triggering the script execution, if any.
        :type event_name: Optional[str]
        :return: The result of the script execution.
        :rtype: Any
        """
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)

        if event_name:
            self.event_sdk.capture_event(event_name)

        try:
            result = self.driver.execute_script(script, *args)
            internal_logger.debug(f"Executed script: {script[:100]}...")  # Log first 100 chars
            internal_logger.debug(f"Script execution result: {result}")
            return result
        except Exception as e:
            internal_logger.error(f"Failed to execute script: {e}")
            raise
