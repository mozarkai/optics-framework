"""ActionKeyword's network keywords over a fake driver: delegation, parameter validation and store_as."""
import json
from types import SimpleNamespace

import pytest

from optics_framework.common import utils
from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from tests.units.fakes import Node, Phone, phone_keywords

RECORD = {"url": "https://api.test/orders", "method": "GET", "status": 200,
          "resource_type": "fetch", "headers": {"content-type": "application/json"}, "body": '{"ok":true}'}


class NetworkDriver(DriverInterface):
    """A driver that records the network calls it gets and answers with the records it was given."""

    def __init__(self, records=(), waited=None, error=None):
        self.calls = []
        self._records = list(records)
        self._waited = waited
        self._error = error

    def start_network_capture(self):
        self.calls.append(("start",))

    def stop_network_capture(self):
        self.calls.append(("stop",))

    def network_responses(self, url_pattern=None):
        self.calls.append(("read", url_pattern))
        return [r for r in self._records if not url_pattern or url_pattern.casefold() in r["url"].casefold()]

    def wait_for_network_response(self, url_pattern, timeout_s, *, body_ready=True):
        self.calls.append(("wait", url_pattern, timeout_s, body_ready))
        if self._error is not None:
            raise self._error
        return self._waited


NetworkDriver.__abstractmethods__ = frozenset()


@pytest.fixture
def network(tmp_path):
    """A real ActionKeyword whose driver is a network fake and whose session can keep a stored value."""
    def build(**kwargs):
        driver = NetworkDriver(**kwargs)
        action = phone_keywords(Phone([]), tmp_path).action_keyword
        action.driver = InstanceFallback([driver])
        action.session = SimpleNamespace(elements=ElementData())
        return driver, action
    return build


def test_start_network_capture_delegates(network):
    driver, action = network()

    action.start_network_capture()

    assert driver.calls == [("start",)]


def test_stop_network_capture_delegates(network):
    driver, action = network()

    action.stop_network_capture()

    assert driver.calls == [("stop",)]


def test_get_network_responses_returns_them_all(network):
    records = [RECORD, {**RECORD, "url": "https://api.test/users"}]
    driver, action = network(records=records)

    assert action.get_network_responses() == records
    assert driver.calls == [("read", None)]


def test_get_network_responses_filters_by_url(network):
    driver, action = network(records=[RECORD, {**RECORD, "url": "https://api.test/users"}])

    assert action.get_network_responses("orders") == [RECORD]
    assert driver.calls == [("read", "orders")]


def test_get_network_responses_can_be_stored(network):
    records = [RECORD, {**RECORD, "url": "https://api.test/users"}]
    _, action = network(records=records)

    # A step keeps the keyword's value through the runner's store_as, not a method argument.
    returned, _ = utils.call_and_store(
        action.session.elements, action.get_network_responses, [], {}, "all_responses")

    assert returned == records
    assert action.session.elements.elements["all_responses"] == [json.dumps(records)]


def test_wait_for_network_response_returns_the_record_and_converts_the_timeout(network):
    driver, action = network(waited=RECORD)

    assert action.wait_for_network_response("orders", "5") == RECORD
    assert driver.calls == [("wait", "orders", 5.0, True)]


def test_the_timeout_defaults_to_thirty_seconds(network):
    driver, action = network(waited=RECORD)

    action.wait_for_network_response("orders")

    assert driver.calls == [("wait", "orders", 30.0, True)]


def test_wait_for_network_response_can_skip_waiting_for_the_body(network):
    driver, action = network(waited=RECORD)

    assert action.wait_for_network_response("orders", "5", wait_for_body=False) == RECORD
    assert driver.calls == [("wait", "orders", 5.0, False)]


@pytest.mark.parametrize("value, expected", [("false", False), ("0", False), ("no", False), ("true", True), ("yes", True)])
def test_a_textual_wait_for_body_flag_is_read_as_a_boolean(network, value, expected):
    driver, action = network(waited=RECORD)

    # A step passes keyword parameters as text, so "false" must opt out rather than read as truthy.
    action.wait_for_network_response("orders", "5", wait_for_body=value)

    assert driver.calls == [("wait", "orders", 5.0, expected)]


def test_wait_for_network_response_can_be_stored(network):
    _, action = network(waited=RECORD)

    # A step keeps the keyword's value through the runner's store_as, not a method argument.
    returned, _ = utils.call_and_store(
        action.session.elements, action.wait_for_network_response, ["orders"], {}, "response")

    assert returned == RECORD
    assert action.session.elements.elements["response"] == [json.dumps(RECORD)]


@pytest.mark.parametrize("pattern", ["", "   "])
def test_an_empty_pattern_is_rejected(network, pattern):
    driver, action = network(waited=RECORD)

    with pytest.raises(OpticsError) as caught:
        action.wait_for_network_response(pattern)

    assert caught.value.code == Code.E0403
    assert driver.calls == []


@pytest.mark.parametrize("timeout", ["soon", "", None])
def test_a_malformed_timeout_is_rejected(network, timeout):
    driver, action = network(waited=RECORD)

    with pytest.raises(OpticsError) as caught:
        action.wait_for_network_response("orders", timeout)

    assert caught.value.code == Code.E0403
    assert driver.calls == []


@pytest.mark.parametrize("timeout", ["0", "-1", "-0.5", "nan", "inf"])
def test_a_non_positive_or_non_finite_timeout_is_rejected(network, timeout):
    driver, action = network(waited=RECORD)

    with pytest.raises(OpticsError) as caught:
        action.wait_for_network_response("orders", timeout)

    assert caught.value.code == Code.E0403
    assert driver.calls == []


def test_a_driver_error_propagates(network):
    failure = OpticsError(Code.E0401, message="No network response matching 'orders' came within 5s; URLs seen: none")
    driver, action = network(error=failure)

    with pytest.raises(OpticsError) as caught:
        action.wait_for_network_response("orders", "5")

    assert caught.value is failure
    assert driver.calls == [("wait", "orders", 5.0, True)]


def test_the_new_keywords_join_the_keyword_map_beside_the_existing_ones(tmp_path):
    keywords = phone_keywords(Phone([]), tmp_path)

    assert {"start_network_capture", "stop_network_capture",
            "get_network_responses", "wait_for_network_response"} <= set(keywords.keyword_map)
    assert {"press_element", "get_text"} <= set(keywords.keyword_map)


def test_an_existing_keyword_still_runs_beside_the_new_ones(tmp_path):
    phone = Phone([Node("Pay", (60, 80))])
    keywords = phone_keywords(phone, tmp_path)

    keywords.action_keyword.press_element("Pay")

    assert phone.taps == [(60, 80)]
