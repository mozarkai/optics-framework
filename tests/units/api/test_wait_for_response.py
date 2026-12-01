"""Wait For Response: the parameter checks and the body extraction, over a stub driver."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Phone, phone_keywords


class _StubDriver:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def wait_for_response(self, url, status, timeout_s):
        self.calls.append((url, status, timeout_s))
        return self.response


RESPONSE = {
    "url": "https://site.test/api/orders.json",
    "method": "GET",
    "status_code": 200,
    "headers": {"content-type": "application/json"},
    "body": {"items": [{"id": 7, "name": "Shoes"}], "deleted_at": None},
}


@pytest.fixture
def action(tmp_path, fake_time):
    keywords = phone_keywords(Phone([]), tmp_path)
    return keywords.action_keyword


@pytest.fixture
def driver(action):
    def with_response(response):
        stub = _StubDriver(response)
        action.driver = stub
        return stub
    return with_response


class TestWaitForResponse:
    @pytest.mark.parametrize("status", [None, "any", "200"])
    def test_the_driver_gets_the_status_and_the_timeout(self, action, driver, status):
        stub = driver(RESPONSE)
        kwargs = {} if status is None else {"status": status}
        assert action.wait_for_response("orders", timeout="5", **kwargs) == RESPONSE
        expected_status = None if status in (None, "any") else 200
        assert stub.calls == [("orders", expected_status, 5.0)]

    @pytest.mark.parametrize("timeout", ["abc", "-1", "0", "nan", "inf"])
    def test_a_timeout_that_is_not_a_finite_number_above_zero(self, action, driver, timeout):
        driver(RESPONSE)
        with pytest.raises(OpticsError) as caught:
            action.wait_for_response("orders", timeout=timeout)
        assert caught.value.code == Code.E0403

    def test_an_expected_without_a_json_path(self, action, driver):
        driver(RESPONSE)
        with pytest.raises(OpticsError) as caught:
            action.wait_for_response("orders", expected="7")
        assert caught.value.code == Code.E0403

    def test_the_value_a_json_path_names(self, action, driver):
        driver(RESPONSE)
        assert action.wait_for_response("orders", json_path="$.items[0].id") == 7

    def test_a_json_null_is_a_value_not_a_miss(self, action, driver):
        driver(RESPONSE)
        assert action.wait_for_response("orders", json_path="$.deleted_at") is None

    def test_a_path_the_body_does_not_have(self, action, driver):
        driver(RESPONSE)
        with pytest.raises(OpticsError) as caught:
            action.wait_for_response("orders", json_path="$.items[9].id")
        assert caught.value.code == Code.E0401

    def test_an_expected_the_value_does_not_hold(self, action, driver):
        driver(RESPONSE)
        with pytest.raises(OpticsError) as caught:
            action.wait_for_response("orders", json_path="$.items[0].id", expected="9")
        assert caught.value.code == Code.E0401

    def test_an_expected_the_value_holds(self, action, driver):
        driver(RESPONSE)
        assert action.wait_for_response("orders", json_path="$.items[0].id", expected="7") == 7
