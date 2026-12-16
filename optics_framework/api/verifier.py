import time
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Callable, Optional, Any, List, Tuple

from optics_framework.common.error import ElementNotFound, OpticsError, Code, is_element_not_found
from optics_framework.common.logging_config import SENSITIVE_PREFIX, internal_logger, mask_secrets
from optics_framework.common import fallback, poll_wait, utils
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.popup_guard import STOPS as POPUP_STOPS
from optics_framework.common.runner.step_params import renamed_params, resolve_scalar_param
from optics_framework.common.strategies import LocateResult, StrategyManager, _is_vision, checked_rule
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.session_liveness import raise_if_session_dead

# E0601: a popup rule names a module this session does not have, so the screen was never checked.
_POPUP_ENDS = (*POPUP_STOPS, Code.E0601)
_GONE_POLL_S = 0.5


def _one_line_ending(text: str) -> str:
    """A Windows field reports CRLF where a suite writes \\n."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_miss(error: OpticsError) -> bool:
    return is_element_not_found(error.code) and error.code not in (*_POPUP_ENDS, Code.E0205)


def _says_why(error: Optional[OpticsError]) -> bool:
    """A failed lookup to raise as it is: a miss that names the element, or a locator the source refused."""
    return isinstance(error, ElementNotFound) or getattr(error, "code", None) == Code.E0205


class Verifier:
    """
    Provides methods to verify elements, screens, and data integrity.
    """

    _ELEMENT_STATES = {
        "enabled": ("enabled", True, "disabled"),
        "disabled": ("enabled", False, "enabled"),
        "checked": ("checked", True, "unchecked"),
        "unchecked": ("checked", False, "checked"),
    }
    _TEXT_POLL_INTERVAL_S = 0.5
    # The assertion loop gives each strategy whole seconds, so a shorter lookup would check nothing.
    _TEXT_MIN_LOOKUP_S = 1.0

    def __init__(self, builder: OpticsBuilder):
        self.driver: InstanceFallback = builder.get_driver()
        self.element_source: InstanceFallback = builder.get_element_source()
        self.image_detection: Optional[InstanceFallback] = builder.get_image_detection()
        self.text_detection: Optional[InstanceFallback] = builder.get_text_detection()
        self.capture_policy = builder.session_config.capture_policy
        self.strategy_manager = StrategyManager(
            self.element_source, self.text_detection, self.image_detection,
            annotate_assertions=self.capture_policy != "off",
        )
        self.event_sdk: EventSDK = builder.event_sdk
        self.capture_output_dir = builder.session_config.capture_dir
        self._held_assert_frame: Optional[tuple[Any, str]] = None
        self._assert_lookup = "element"
        self.session = builder.session
        self._popup_step: Callable[..., Any] = lambda keyword, element, look, begin=True: look()

    def validate_element(
        self,
        element: str,
        timeout: str = "10",
        rule: str = "all",
        event_name: Optional[str] = None,
    ) -> None:
        """
        Verifies the specified element.

        :param element: The element to be verified (Image template, OCR template, or XPath).
        :param timeout: The time to wait for verification in seconds.
        :param rule: The rule used for verification ("all" or "any").
        :param event_name: The name of the event associated with the verification, if any.
        """
        internal_logger.debug(f"Validating element: {element}")
        internal_logger.debug(f"Timeout: {timeout} and Rule: {rule}")
        seconds, rule = int(timeout), checked_rule(rule)
        self._popup_step("validate_element", element, lambda: self._assert_common(
            element, seconds, rule, event_name, True, method_name="assert_presence"))

    def is_element(
        self,
        element: str,
        element_state: str,
        timeout: int,
        event_name: Optional[str] = None,
    ) -> None:
        """
        Checks if the specified element is in a given state, failing the step if it is not.

        :param element: The element to be checked (Image template, OCR template, or XPath).
        :param element_state: The state to verify (visible, invisible, enabled, disabled, checked, unchecked).
            On the web, an element marked ``aria-disabled="true"`` counts as disabled and
            ``aria-checked`` counts for checked.
        :param timeout: Seconds to wait for the element to show (visible) or to go (invisible).
        :param event_name: The name of the event associated with the check, if any.
        """
        state = element_state.strip().lower()
        if state in ("visible", "invisible"):
            self._check_visibility(element, state, timeout)
        elif state in self._ELEMENT_STATES:
            self._popup_step("is_element", element, lambda: self._check_state(element, state))
        else:
            raise OpticsError(
                Code.E0403,
                message=f"Unknown element_state '{element_state}'. "
                        "Expected: visible, invisible, enabled, disabled, checked, unchecked."
            )
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _present(
        self, element: str, seconds: float, begin: bool = True, reraise_miss: bool = False, absent: bool = False
    ) -> bool:
        def look() -> bool:
            with utils.absence_check() if absent else nullcontext():
                return self._assert_common(element, seconds, "any", None, False, method_name="assert_presence")
        try:
            return self._popup_step("is_element", element, look, begin=begin)
        except OpticsError as e:
            if e.code in (*_POPUP_ENDS, Code.E0205) or (reraise_miss and _is_miss(e) and fallback.more_to_try()):
                raise
            return False

    def _check_visibility(self, element: str, state: str, timeout: int) -> None:
        seconds = int(timeout)
        if state == "visible":
            present = self._present(element, seconds, reraise_miss=True)
            if not present:
                if fallback.more_to_try():
                    raise ElementNotFound(element)
                raise OpticsError(Code.E0401, message=f"Element '{element}' is not visible.")
            return
        locators = fallback.alternatives(element)
        # One guarded step around the whole wait, so a popup that comes back counts against max_per_step.
        try:
            found = self._popup_step("is_element", element, lambda: self._wait_gone(locators, seconds))
        except OpticsError:
            if len(locators) > 1:
                fallback.stop_advancing()
            raise
        if found:
            raise OpticsError(Code.E0401, message=f"Element '{found}' is visible but expected invisible.")

    def _any_present(self, locators: Sequence[str]) -> Optional[str]:
        """The first locator still on the screen, or None when none is."""
        for locator in locators:
            if self._present(locator, 0, begin=False, absent=True):
                return locator
        return None

    def _wait_gone(self, locators: Sequence[str], seconds: int) -> Optional[str]:
        """Look again every 0.5 s until every locator is gone or the timeout ends; a screen that is still scrolling or
        changing shows the element for a moment. Each look is one pass of the open step, so the popup rules run again."""
        deadline = time.monotonic() + seconds
        while (found := self._any_present(locators)) and time.monotonic() < deadline:
            time.sleep(min(_GONE_POLL_S, max(0.0, deadline - time.monotonic())))
        return found

    def _check_state(self, element: str, state: str) -> None:
        try:
            result = next(iter(self.strategy_manager.locate(element)), None)
        except OpticsError as e:
            result, missed = None, e
        else:
            missed = None
        if result is None or result.value is None:
            raise missed if _says_why(missed) else ElementNotFound(element, cause=missed)
        located = result.value
        check, positive, opposite = self._ELEMENT_STATES[state]
        if isinstance(located, tuple):
            actual = getattr(located, check, None)
            if actual is None:
                raise OpticsError(Code.E0401, message=f"Cannot check the {state} state of '{element}': it was found only by OCR or image.")
        elif check == "enabled":
            actual = self.driver.is_element_enabled(located)
        else:
            actual = self.driver.is_element_checked(located)
        if actual != positive:
            raise OpticsError(Code.E0401, message=f"Element '{element}' is {opposite} but expected {state}.{self._match_count(element, result)}")

    @staticmethod
    def _match_count(element: str, result: LocateResult) -> str:
        """Why a check on the first match can fail while another match would pass; empty when one node matches."""
        try:
            count = result.strategy.element_source.count(element)
        except Exception as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"Counting the matches of '{element}' failed: {e}")
            return ""
        return f" The locator matches {count} elements; only the first was checked." if count and count > 1 else ""

    def assert_text(self, element: str, expected: str, timeout: str = "10", event_name: Optional[str] = None) -> None:
        """
        Waits until the element's text, or a field's value, equals ``expected``, failing the step if it never does.

        :param element: The element to read (Text, XPath or CSS locator).
        :param expected: The text to expect. Surrounding spaces are ignored on both sides; with an ``@:``
            prefix it is compared without the prefix and both texts are masked in the error.
        :param timeout: The time to wait for the text in seconds.
        :param event_name: The name of the event associated with the check, if any.
        """
        expected, seconds = str(expected).strip(), float(timeout)
        self._popup_step("assert_text", element, lambda: self._wait_for_text(element, expected, seconds))
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _wait_for_text(self, element: str, expected: str, timeout: float) -> None:
        sensitive = expected.startswith(SENSITIVE_PREFIX)
        written = utils.strip_sensitive_prefix(expected).strip()
        want = _one_line_ending(written)
        deadline = time.monotonic() + timeout
        while True:
            actual, result, miss = self._read_text(element, max(deadline - time.monotonic(), self._TEXT_MIN_LOOKUP_S))
            if actual is not None and _one_line_ending(actual.strip()) == want:
                return
            if time.monotonic() >= deadline:
                raise self._text_failure(element, written, sensitive, actual, result, miss)
            # A shown field with the old text never misses an assertion round, so this round counts as one.
            poll_wait.round_missed()
            time.sleep(self._TEXT_POLL_INTERVAL_S)

    def _text_failure(
        self, element: str, want: str, sensitive: bool,
        actual: Optional[str], result: Optional[LocateResult], miss: Optional[OpticsError],
    ) -> OpticsError:
        if actual is None or result is None:
            return miss or ElementNotFound(element)
        shown, want = ("****", "****") if sensitive else (actual.strip(), want)
        message = f"Element '{element}' shows '{shown}' but expected '{want}'.{self._match_count(element, result)}"
        return OpticsError(Code.E0401, message=mask_secrets(message))

    def _read_text(
        self, element: str, timeout: float
    ) -> Tuple[Optional[str], Optional[LocateResult], Optional[OpticsError]]:
        """The element's text and where it was found, or the miss that kept it from being read."""
        try:
            # Wait through the assertion loop, which keeps to the timeout; a locate waits as long as the driver does.
            self.strategy_manager.assert_presence([element], utils.determine_element_type(element), timeout=timeout)
            result = next(iter(self.strategy_manager.locate(element)), None)
        except OpticsError as e:
            if not is_element_not_found(e.code):
                raise
            return None, None, e
        if result is None:
            return None, None, None
        if isinstance(result.value, tuple):
            text = getattr(result.value, "text", None)
            if text is None:
                raise OpticsError(Code.E0401, message=f"Cannot read the text of '{element}': it was found only by OCR or image.")
            return text, result, None
        try:
            return self.driver.get_text_element(result.value), result, None
        except Exception as e:
            if isinstance(e, OpticsError):
                raise
            raise_if_session_dead(e)
            internal_logger.debug(f"Reading the text of '{element}' failed: {e}")
            return None, result, None

    def _resolve_param(self, param: str) -> str:
        """Resolve a `${variable}` reference from session elements, returning its first value."""
        return resolve_scalar_param(self.session, param)

    def assert_equality(self, output: Any, expression: Any, event_name: Optional[str] = None) -> bool:
        """
        Compares two values for equality. Both values are resolved from session
        elements if they are ``${variable}`` references before comparison.

        :param output: The actual value or ``${variable}`` reference.
        :param expression: The expected value or ``${variable}`` reference.
        :param event_name: The name of the event associated with the comparison, if any.
        :return: True when the values are equal; otherwise the step fails.
        """
        actual = self._resolve_param(str(output)).strip()
        expected = self._resolve_param(str(expression)).strip()
        if actual != expected:
            raise OpticsError(Code.E0401, message=mask_secrets(f"Expected '{expected}', got '{actual}'."))
        if event_name:
            self.event_sdk.capture_event(event_name)
        return True

    @renamed_params(timeout_str="timeout")
    def assert_presence(self, elements: str, timeout: str = "30", rule: str = 'any', event_name: Optional[str] = None, fail: bool | str = True) -> bool:
        """
        Asserts the presence of elements -- anywhere in the page/DOM, visible or not.

        :param elements: Elements separated by "|" to check (Image templates, OCR templates, or XPaths);
            in an XPath or CSS locator, a "|" inside quotes, brackets or parentheses belongs to it.
        :param timeout: The time to wait for the elements in seconds.
        :param rule: The rule for verification ("any" or "all").
        :param event_name: The name of the event associated with the assertion, if any.
        :param fail: If True, raise on failure; if False, return False instead. A suite writes
            this as text, and ``False`` is read case-insensitively.
        :return: True if the rule is satisfied, False otherwise.
        """
        return self._soft_assert("assert_presence", elements, timeout, rule, event_name, fail)

    @renamed_params(timeout_str="timeout")
    def assert_visibility(self, elements: str, timeout: str = "30", rule: str = 'any', event_name: Optional[str] = None, fail: bool | str = True) -> bool:
        """
        Asserts that elements are actually rendered/visible on screen right now -- distinct
        from :meth:`assert_presence`, which reports found even for elements that exist in
        the page/DOM but are off-screen (e.g. not yet scrolled into view).

        :param elements: Elements separated by "|" to check (Image templates, OCR templates, or XPaths);
            in an XPath or CSS locator, a "|" inside quotes, brackets or parentheses belongs to it.
        :param timeout: The time to wait for the elements to become visible, in seconds.
        :param rule: The rule for verification ("any" or "all").
        :param event_name: The name of the event associated with the assertion, if any.
        :param fail: If True, raise on failure; if False, return False instead. A suite writes
            this as text, and ``False`` is read case-insensitively.
        :return: True if the rule is satisfied, False otherwise.
        """
        return self._soft_assert("assert_visibility", elements, timeout, rule, event_name, fail)

    def _soft_assert(self, keyword: str, elements: str, timeout: str, rule: str, event_name: Optional[str], fail: bool | str) -> bool:
        seconds, checked = int(timeout), checked_rule(rule)
        try:
            return self._popup_step(keyword, elements, lambda: self._assert_common(elements, seconds, checked, event_name, fail, method_name=keyword))
        except OpticsError as e:
            if str(fail).strip().lower() != "false" or not _is_miss(e) or fallback.more_to_try():
                raise
            internal_logger.info(f"{keyword}: {e.summary}")
            return False

    def _assert_common(
        self, elements: str, timeout: int, rule: str,
        event_name: Optional[str], fail: bool | str, method_name: str,
    ) -> bool:
        fail = str(fail).strip().lower() != "false"
        elements_list = utils.split_locators(elements)

        grouped_elements = self._group_elements_by_type(elements_list)
        result_parts, timestamps = self._element_groups_with_evidence(grouped_elements, timeout, rule, method_name)

        if not result_parts:
            internal_logger.warning("No valid elements provided for assertion.")
            self._settle_assert_frame(False)
            return False

        result = self._evaluate_rule(result_parts, rule)
        self._settle_assert_frame(result)
        self._handle_result(result, timestamps, event_name, fail, rule, method_name)
        return result

    def _element_groups_with_evidence(self, grouped_elements: dict, timeout: int, rule: str, method_name: str) -> tuple:
        """Look for the groups, keeping the frame of an assertion that fails instead of losing it to the raise."""
        try:
            return self._process_element_groups(grouped_elements, timeout, rule, method_name)
        except Exception:
            self._settle_assert_frame(False)
            raise

    def _keep_assert_frame(self, status: bool, frame: Any, found_by: Any) -> None:
        """Write an assertion's annotated frame under ``always``, or hold it for a failing assertion under ``on_failure``."""
        if frame is None or self.capture_output_dir is None:
            return
        lookup = "image" if _is_vision(found_by) else "element"
        if self.capture_policy == "always":
            utils.save_screenshot(frame, f"assert_elements_{lookup}_detection_result", self.capture_output_dir)
        elif not status:
            self._held_assert_frame = (frame, f"assert_elements_{lookup}_detection_result")

    def _settle_assert_frame(self, passed: bool) -> None:
        """Write the frame a failed assertion held, and drop the one a passing assertion held."""
        if not passed:
            self._write_held_assert_frame()
        self._held_assert_frame = None

    def _write_held_assert_frame(self) -> None:
        """Write the frame the failed assertion held, taking one now when the lookup drew none."""
        if self.capture_output_dir is None:
            return
        if self._held_assert_frame is None:
            if self.capture_policy != "on_failure":
                return
            frame = self._capture_assert_frame()
            if frame is None:
                return
            self._held_assert_frame = (frame, f"assert_elements_{self._assert_lookup}_detection_result")
        frame, name = self._held_assert_frame
        self._held_assert_frame = None
        utils.save_screenshot(frame, name, self.capture_output_dir)

    def _capture_assert_frame(self) -> Optional[Any]:
        """The screen as it is now, for the evidence of an assertion that failed."""
        try:
            return self.strategy_manager.capture_screenshot()
        except Exception as e:
            internal_logger.warning(f"Failed to capture a screenshot for a failed assertion: {e}")
            return None

    def _group_elements_by_type(self, elements_list: list) -> dict:
        """Group elements by their type (Text, XPath, Image, Class).

        A group's key is the element type the strategies are chosen by, so CSS joins Text (one source
        lookup for both, and OCR skips a selector) while Class keeps its own: only a source's own class
        lookup answers it, and OCR must not read a class name as text on the screen.
        """
        types = {el: utils.determine_element_type(el) for el in elements_list}
        return {
            'Text': [el for el in elements_list if types[el] in ('Text', 'CSS')],
            'XPath': [el for el in elements_list if types[el] == 'XPath'],
            'Image': [el for el in elements_list if types[el] == 'Image'],
            'Class': [el for el in elements_list if types[el] == 'Class'],
        }

    def _process_element_groups(self, grouped_elements: dict, timeout: int, rule: str, method_name: str = "assert_presence") -> tuple:
        """Look for each group within one shared deadline; under ``any`` a group's miss lets the next group look."""
        result_parts, timestamps, misses = [], [], []
        deadline = time.monotonic() + timeout

        for elem_type, elem_group in grouped_elements.items():
            if not elem_group:
                continue
            try:
                status = self._look_for_group(elem_group, elem_type, deadline, rule, method_name, timestamps)
            except OpticsError as e:
                if rule != "any" or not _is_miss(e):
                    raise
                misses.append(e)
                continue
            result_parts.append(status)
            if rule == "any" and status:
                break

        if misses and not any(result_parts):
            raise misses[0]
        return result_parts, timestamps

    def _look_for_group(self, elements: list, element_type: str, deadline: float, rule: str, method_name: str, timestamps: list) -> bool:
        self._assert_lookup = "image" if element_type == "Image" else "element"
        status, timestamp, annotated_frame, found_by = getattr(self.strategy_manager, method_name)(
            elements, element_type, max(0.0, deadline - time.monotonic()), rule)
        if timestamp:
            timestamps.append(timestamp)
        self._keep_assert_frame(status, annotated_frame, found_by)
        return status

    def _evaluate_rule(self, result_parts: list, rule: str) -> bool:
        """Evaluate the rule against the result parts."""
        return any(result_parts) if rule == 'any' else all(result_parts)

    def _handle_result(self, result: bool, timestamps: list, event_name: Optional[str], fail: bool, rule: str, method_name: str):
        """Handle the final result, including event capture and error raising."""
        if result:
            self._capture_success_event(timestamps, event_name=event_name)
        elif fail:
            assertion_label = method_name.replace("assert_", "").capitalize()
            raise AssertionError(f"{assertion_label} assertion failed based on rule: {rule}")

    def _capture_success_event(self, timestamps: list, event_name: Optional[str]):
        """Capture success event with the earliest timestamp."""
        if event_name and timestamps:
            earliest_timestamp = min(timestamps)
            self.event_sdk.capture_event_with_time_input(event_name, earliest_timestamp)


    def validate_screen(self, elements: str, timeout: str = "30", rule: str = 'any', event_name: Optional[str] = None) -> bool:
        """
        Waits for elements and returns whether they appeared, without failing the step.

        Use ``assert_presence`` when a missing element must fail the test.

        :param elements: Elements separated by "|" to verify (Image templates, OCR templates, or XPaths).
        :param timeout: The time to wait for verification in seconds.
        :param rule: The rule for verification ("any" or "all").
        :param event_name: The name of the event associated with the verification, if any.
        """
        internal_logger.debug(f"Validating screen for elements: {elements}")
        internal_logger.debug(f"Timeout: {timeout} and Rule: {rule}")
        try:
            seconds, rule = int(timeout), checked_rule(rule)
            found = self._popup_step("validate_screen", elements, lambda: self._assert_common(
                elements, seconds, rule, event_name, False, method_name="assert_presence"))
        except OpticsError as e:
            if e.code in _POPUP_ENDS or (fallback.advances(e) and fallback.more_to_try()):
                raise
            internal_logger.info(f"Validate Screen: Elements not found. Error: {e}")
            return False
        except Exception as e:
            internal_logger.error(f"Failed to Validate Screen: {e}")
            return False
        if not found and fallback.more_to_try():
            raise ElementNotFound(elements)
        return found

    def capture_screenshot(self, event_name: Optional[str] = None) -> str:
        """
        Captures a screenshot of the current screen.

        :param event_name: The name of the event associated with the screenshot capture, if any.
        :return: The path to the captured screenshot.
        """
        internal_logger.debug("Capturing screenshot")
        screenshot = self.strategy_manager.capture_screenshot()
        if screenshot is not None:
            internal_logger.debug("Screenshot captured successfully")
            utils.save_screenshot(screenshot, "capture_screenshot", output_dir=self.capture_output_dir)
            screenshot = utils.encode_numpy_to_base64(screenshot)
        else:
            internal_logger.warning("Screenshot capture returned None.")
            screenshot = ""
        if event_name:
            self.event_sdk.capture_event(event_name)
        return screenshot


    def capture_pagesource(self, event_name: Optional[str] = None) -> dict:
        """
        Captures the page source and timestamp of the current screen.

        :param event_name: The name of the event associated with the page source capture, if any.
        :return: Dict with "page_source" and "timestamp" keys.
        """
        internal_logger.debug("Capturing page source")
        result = self.strategy_manager.capture_pagesource()
        if result is not None:
            page_source, timestamp = result
            internal_logger.debug(f"Page source captured at timestamp: {timestamp}")
            utils.save_page_source(page_source, timestamp, self.capture_output_dir)
            if event_name:
                self.event_sdk.capture_event(event_name)
            return {"page_source": page_source, "timestamp": timestamp}
        raise ValueError("Page source capture returned None.")

    def _safe_capture_screenshot_np(self) -> Optional[Any]:
        """Capture a screenshot as a NumPy frame, returning None on failure.

        Bounds scaling and the API image are both derived from this frame; a capture
        failure must degrade to unscaled bounds rather than break element retrieval.
        """
        try:
            return self.strategy_manager.capture_screenshot()
        except Exception as e:
            internal_logger.warning("Failed to capture screenshot for element bounds scaling: %s", e)
            return None

    def _bounds_need_screenshot(self) -> bool:
        """Whether bounds scaling needs a screenshot for the current element source.

        Only Appium sources are rescaled (see ``utils.scale_interactive_element_bounds``),
        so for any other backend we skip the screenshot capture entirely rather than pay
        for a capture whose result would be discarded by a no-op scale.
        """
        source = self.element_source.active_instance
        return utils.is_appium_source(source)

    @staticmethod
    def _to_compact_shape(elements: list) -> list:
        # Project compact dicts to {i, label, cls, bounds:[x1,y1,x2,y2], act, rid?, rid_attr?, loc?, offscreen?}.
        # A payload without an "act" key (a source that does not implement compact)
        # passes through.
        if not elements or not isinstance(elements[0], dict) or "act" not in elements[0]:
            return elements
        return [Verifier._compact_entry(i, el) for i, el in enumerate(elements)]

    @staticmethod
    def _compact_entry(i: int, el: dict) -> dict:
        extra = el.get("extra") or {}
        bounds = el.get("bounds") or {}
        entry = {
            "i": i,
            "label": el.get("text") or "",
            "cls": extra.get("class") or "",
            "bounds": [bounds.get("x1"), bounds.get("y1"), bounds.get("x2"), bounds.get("y2")],
            "act": el.get("act") or [],
            **Verifier._compact_id(extra),
        }
        if el.get("loc"):
            entry["loc"] = el["loc"]
        if el.get("locators"):
            entry["locators"] = el["locators"]
        if el.get("offscreen"):
            entry["offscreen"] = True
        return entry

    @staticmethod
    def _compact_id(extra: dict) -> dict:
        """The element's id as ``rid``; ``rid_attr`` names the attribute when it is not ``resource-id``."""
        if extra.get("resource-id"):
            return {"rid": extra["resource-id"]}
        return {"rid": extra["id"], "rid_attr": "id"} if extra.get("id") else {}

    def _collect_interactive_elements(
        self, filter_config: Optional[List[str]], screenshot_np: Optional[Any], compact: bool = False
    ) -> list:
        """Fetch interactive elements, CSV-escape their text/xpath, and scale their
        bounds into the given screenshot's pixel space.

        Shared by ``get_interactive_elements``, ``get_screen_elements``, and the serve
        workspace stream so all three return consistent, screenshot-aligned bounds from
        a single capture. Does not persist anything — callers decide whether to save.
        """
        elements = self.strategy_manager.get_interactive_elements(filter_config, compact=compact)
        for el in elements:
            if isinstance(el, dict):
                if "xpath" in el and el["xpath"] is not None:
                    el["xpath"] = utils.escape_csv_value(str(el["xpath"]))
                if el.get("locators"):
                    el["locators"] = [utils.escape_csv_value(str(locator)) for locator in el["locators"]]
                if "text" in el and el["text"] is not None:
                    el["text"] = utils.escape_csv_value(str(el["text"]))
        # Bounds come from the page source in the driver's window coordinate space;
        # scale them to the screenshot's pixel space so consumers can overlay them
        # directly (no-op on Android / non-Appium / when sizes already match).
        utils.scale_interactive_element_bounds(elements, self.element_source, screenshot_np)
        return elements

    def get_interactive_elements(self, filter_config: List[str] | str | None = None, compact: bool = False) -> list:
        """
        Retrieves a list of interactive elements on the current screen.

        XPath and text fields are converted to one-line, CSV-friendly form (newlines
        as \\n, tabs as \\t, etc.) so output can be pasted into elements.csv or similar.
        On Appium sources, element bounds are returned in the screenshot's pixel space.

        :param filter_config: Optional list of filter types (e.g., ["buttons", "inputs"]), or one string
            naming them, comma-separated (e.g., "buttons,inputs").
        :param compact: When True, return only actionable elements (labels folded in,
            with an ``act`` list) plus standalone visible text (``act: []``), as
            ``{i, label, cls, bounds:[x1,y1,x2,y2], act, rid?, rid_attr?, loc?, offscreen?}`` (``loc``: a web
            locator matching only that element; ``offscreen``: in the page but scrolled out of
            view). Implemented by the Appium, Appium web and Playwright page sources; sources
            without it return their full list.
        :return: A list of interactive elements.
        """
        compact = utils.to_bool(compact)
        if isinstance(filter_config, str):
            # A test step or MCP call passes a string, which the sources would read one letter at a time.
            filter_config = [name.strip() for name in filter_config.split(",") if name.strip()]
        screenshot_np = self._safe_capture_screenshot_np() if self._bounds_need_screenshot() else None
        elements = self._collect_interactive_elements(filter_config, screenshot_np, compact=compact)
        if compact:
            elements = self._to_compact_shape(elements)
        utils.save_interactable_elements(elements, output_dir=self.capture_output_dir)
        return elements

    def get_screen_elements(self) -> dict:
        """
        Captures a screenshot and retrieves interactive elements for API response.

        Bounds are scaled to the returned screenshot's pixel space using a single
        capture shared between the image and the bounds, so callers can overlay the
        bounds on the screenshot without any scaling of their own.

        :return: Dict with base64-encoded screenshot and list of elements.
        """
        screenshot_np = self._safe_capture_screenshot_np()
        elements = self._collect_interactive_elements(None, screenshot_np)
        utils.save_interactable_elements(elements, output_dir=self.capture_output_dir)
        if screenshot_np is not None and self.capture_output_dir is not None:
            utils.save_screenshot(screenshot_np, "capture_screenshot", output_dir=self.capture_output_dir)
        base64_screenshot = (
            utils.encode_numpy_to_base64(screenshot_np) if screenshot_np is not None else ""
        )
        return {
            "screenshot": base64_screenshot,
            "elements": elements
        }
