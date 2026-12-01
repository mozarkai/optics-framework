"""The Wait For Network Response keyword: it checks the status and data of a response the driver saw."""
import json
from types import SimpleNamespace

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback

from optics_framework.common.models import ElementData

from tests.units.fakes import Phone, phone_keywords


def expect_failure(check, code, message):
    with pytest.raises(OpticsError) as failure:
        check()
    assert (failure.value.code, failure.value.message) == (code, message)


RESPONSE = {
    "url": "https://app.test/api/user",
    "method": "GET",
    "status_code": 200,
    "headers": {"content-type": "application/json"},
    "body": {"name": "Ada"},
}


class StubNetDriver:
    """A driver that saw one response; the keyword reaches it through the fallback."""

    def __init__(self, response=RESPONSE, failure=None):
        self.response, self.failure = response, failure
        self.calls = []

    def wait_for_network_response(self, url_pattern, timeout_s):
        self.calls.append((url_pattern, timeout_s))
        if self.failure is not None:
            raise self.failure
        return dict(self.response)


def verifier(tmp_path, driver):
    built = phone_keywords(Phone([]), tmp_path).verifier
    built.driver = InstanceFallback([driver])
    return built


def test_the_response_the_driver_saw_is_returned(tmp_path):
    driver = StubNetDriver()
    found = verifier(tmp_path, driver).wait_for_network_response("api/user")
    assert found["url"] == "https://app.test/api/user"
    assert found["body"] == {"name": "Ada"}
    assert driver.calls == [("api/user", 10.0)]


def test_a_matching_status_passes(tmp_path):
    assert verifier(tmp_path, StubNetDriver()).wait_for_network_response("api/user", status="200")["status_code"] == 200


def test_a_wrong_status_fails(tmp_path):
    expect_failure(
        lambda: verifier(tmp_path, StubNetDriver()).wait_for_network_response("api/user", status="201"),
        Code.E0401,
        "Response 'https://app.test/api/user' returned 200, expected 201.",
    )


def test_a_body_holding_the_text_passes(tmp_path):
    verifier(tmp_path, StubNetDriver()).wait_for_network_response("api/user", body_contains='"name": "Ada"')


def test_a_body_without_the_text_fails(tmp_path):
    expect_failure(
        lambda: verifier(tmp_path, StubNetDriver()).wait_for_network_response("api/user", body_contains="Grace"),
        Code.E0401,
        "Response 'https://app.test/api/user' body does not contain 'Grace'.",
    )


def test_the_kept_value_is_stored_under_its_name(tmp_path):
    built = phone_keywords(Phone([]), tmp_path).verifier
    built.driver = InstanceFallback([StubNetDriver()])
    built.session = SimpleNamespace(elements=ElementData())
    built.wait_for_network_response("api/user", store_as="user_response")
    assert built.session.elements.get_element("user_response") == [json.dumps(RESPONSE)]


def test_a_driver_that_cannot_watch_fails_the_step(tmp_path):
    failure = OpticsError(Code.E0105, message="'wait_for_network_response' is not supported by the PhoneDriver driver.")
    expect_failure(
        lambda: verifier(tmp_path, StubNetDriver(failure=failure)).wait_for_network_response("api/user"),
        Code.E0105,
        "'wait_for_network_response' is not supported by the PhoneDriver driver.",
    )
