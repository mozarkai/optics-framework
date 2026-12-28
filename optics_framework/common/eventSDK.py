import json
import time
from datetime import datetime, timezone, timedelta

import requests

from optics_framework.common.config_handler import ConfigHandler
from optics_framework.common.logging_config import (
    execution_logger, internal_logger, is_secret_name, register_config_secret,
)
from optics_framework.common.runner.printers import TreeResultPrinter
from optics_framework.common import test_context

_EVENT_URL = "eventUrl"
_BEARER = "testParameters_bearer"
_EVENT_TIMEZONE = timezone(timedelta(hours=5, minutes=30))
_SEND_ATTEMPTS = 3
_RETRY_DELAY_S = 2


class EventSDK:
    def __init__(self, config_handler: ConfigHandler):
        self.config_handler = config_handler
        self.event_attributes_json_path = self.config_handler.config.event_attributes_json
        data = self._load_event_attributes_json()
        self.event_url = data.get(_EVENT_URL)
        self.bearer = data.get(_BEARER)
        if isinstance(self.bearer, str):
            register_config_secret(_BEARER, self.bearer)
        # Event metadata is printed and sent with every event, so delivery settings and credentials stay out of it.
        self.event_attributes_data = {
            key: value for key, value in data.items() if key != _EVENT_URL and not is_secret_name(key)
        }
        self.all_events: list[dict] = []

    def _load_event_attributes_json(self) -> dict:
        if not self.event_attributes_json_path:
            execution_logger.info("Event attributes JSON file path is not set")
            return {}
        try:
            with open(self.event_attributes_json_path, 'r', encoding='utf-8-sig') as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError) as e:
            execution_logger.error(f"Failed to load event attributes JSON from {self.event_attributes_json_path}: {e}")
            return {}
        if not isinstance(data, dict):
            execution_logger.error(f"Event attributes JSON in {self.event_attributes_json_path} is not an object")
            return {}
        return data

    def get_current_time_for_events(self) -> str:
        return datetime.now(_EVENT_TIMEZONE).isoformat(timespec="microseconds")

    def _attribute(self, key: str):
        if not self.event_attributes_data:
            internal_logger.warning("Event attributes JSON data not loaded")
            return None
        value = self.event_attributes_data.get(key)
        if value is None:
            internal_logger.warning(f"Attribute '{key}' not found in event attributes JSON")
        return value

    def capture_event(self, event_name, **event_attributes) -> None:
        """Record an event that happened now, or at ``timestamp`` when given; ``send_all_events`` delivers it."""
        self._capture(event_name, event_attributes)

    def capture_event_with_time_input(self, event_name, current_time, **event_attributes) -> None:
        """Record an event that happened at ``current_time``; ``send_all_events`` delivers it."""
        self._capture(event_name, event_attributes, timestamp=current_time)

    def _capture(self, event_name, event_attributes, **time_input) -> None:
        try:
            event = self._event(event_name, **time_input, **event_attributes)
            try:
                TreeResultPrinter.get_instance().print_event_log(event)
            except Exception as e:
                internal_logger.error("Unable to print event using printer", exc_info=e)
                execution_logger.info(f"Event data: {event}")
            execution_logger.debug(f"Captured event: {event}")
            self.all_events.append(event)
        except Exception as e:
            execution_logger.error("Unable to capture events", exc_info=e)

    def _event(self, event_name, timestamp=None, **event_attributes) -> dict:
        event_attributes['dateTime'] = self.get_current_time_for_events() if timestamp is None else timestamp
        event_attributes['testCaseName'] = test_context.current_test_case.get()
        event_attributes['applicationName'] = self._attribute("applicationName")
        event_attributes['applicationVersion'] = self._attribute("appVersion")
        if not self.event_attributes_json_path:
            raise ValueError("Event attributes JSON file path is not set.")
        return {
            'eventName': event_name,
            'eventAttributes': event_attributes,
            'mozarkEventAttributes': {**self.event_attributes_data, "applicationName": self._attribute("applicationName")},
        }

    def send_batch_events(self, event_data) -> bool | None:
        if not event_data:
            execution_logger.info("No events to send.")
            return None
        if not self.event_url:
            execution_logger.error("eventUrl not found in configuration")
            return None
        if not self.bearer:
            execution_logger.error("testParameters_bearer not found in configuration")
            return None
        url = f"{self.event_url}/v1/event/batchevent"
        headers = {'Authorization': f'Bearer {self.bearer}', 'Content-Type': 'application/json'}
        try:
            payload = json.dumps(event_data)
            execution_logger.debug(f"Sending event to {url}: {payload}")
            response = requests.post(url, headers=headers, data=payload, timeout=10)
            response.raise_for_status()
            execution_logger.info(f"Event API response: {response.text}")
            return True
        except requests.exceptions.RequestException as e:
            execution_logger.error(f"HTTP request failed: {e}")
            return False
        except Exception as e:
            execution_logger.error("Unable to send batch events", exc_info=e)
            return False

    def send_all_events(self) -> bool | None:
        if not self.all_events:
            execution_logger.info("No events to send.")
            return None
        execution_logger.debug(f"Sending {len(self.all_events)} captured events...")
        events_to_send = self.all_events.copy()
        for attempt in range(_SEND_ATTEMPTS):
            if attempt > 0:
                execution_logger.info(f"Retry attempt {attempt}/{_SEND_ATTEMPTS}")
                time.sleep(_RETRY_DELAY_S * attempt)
            if self.send_batch_events(events_to_send):
                self.all_events.clear()
                execution_logger.info("Events successfully sent and cleared from buffer")
                return True
            execution_logger.warning(f"Failed to send events (attempt {attempt + 1}/{_SEND_ATTEMPTS})")
        self.all_events.clear()
        execution_logger.info(f"Failed to send {len(events_to_send)} events after {_SEND_ATTEMPTS} attempts.")
        return False
