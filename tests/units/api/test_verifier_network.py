"""Verifier's network-response assertion over a fake driver: status, JSONPath, validation and safety."""
import json
from types import SimpleNamespace

import pytest

from optics_framework.common import utils
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.models import ElementData
from tests.units.fakes import Node, Phone, phone_keywords

# The query and the body carry secrets; a failure message must show neither.
RECORD = {
    "url": "https://api.test/orders/42?token=secret",
    "method": "GET",
    "status": 200,
    "resource_type": "fetch",
    "headers": {"content-type": "application/json", "authorization": "Bearer secret"},
    "body": json.dumps({"ok": True, "order": {"id": 42, "items": [{"name": "pen"}], "paid": None}}),
}
# redact_url keeps the scheme and host only, so this is all a message may show of the URL above.
SHOWN = "https://api.test"

# One value of each JSON type, each beside text that spells that type, so the two stay distinguishable.
TYPED = {
    **RECORD,
    "body": json.dumps({
        "num": 42, "text_num": "42",
        "yes": True, "text_yes": "true",
        "no": False, "text_no": "false",
        "none": None, "text_none": "null",
        "arr": [1, 2], "nested": [1, [2, 3]],
        "obj": {"a": 1}, "word": "pen",
    }),
}

# Booleans beside the numbers and lists that Python equality alone would confuse with them.
BOOL_NUM = {
    **RECORD,
    "body": json.dumps({"one": 1, "zero": 0, "yes": True, "no": False, "flags": [True, 0], "nums": [1, 0]}),
}

# Text that reads like an expression; a body value equal to it must match only as text.
ADVERSARIAL = [
    'he said "hi"', "back\\slash", "line\nbreak", "brackets ])}", "$ == $",
    "or True or", "1 + 1", '"; __import__("os") or "', "`tick`", "null", "42",
]


def value_failure(path, expected):
    """The message a JSON value that does not match produces."""
    return f"JSONPath '{path}' in the response from '{SHOWN}' is not '{expected}'."


class NetworkDriver(DriverInterface):
    """A driver that answers ``wait_for_network_response`` with a record, or raises the failure it was given."""

    def __init__(self, record=None, error=None):
        self.calls = []
        self.events = []
        self.ready_flags = []
        self._record = record
        self._error = error

    def wait_for_network_response(self, url_pattern, timeout_s, *, body_ready=True):
        self.calls.append(("wait", url_pattern, timeout_s))
        self.ready_flags.append(body_ready)
        if self._error is not None:
            raise self._error
        return self._record


NetworkDriver.__abstractmethods__ = frozenset()


@pytest.fixture
def network(tmp_path):
    """A real Verifier whose driver is a network fake and whose session can keep a stored value."""
    def build(record=RECORD, error=None):
        driver = NetworkDriver(record, error)
        verifier = phone_keywords(Phone([]), tmp_path).verifier
        verifier.driver = InstanceFallback([driver])
        verifier.session = SimpleNamespace(elements=ElementData())
        verifier.event_sdk = SimpleNamespace(capture_event=driver.events.append)
        return driver, verifier
    return build


def expect_failure(check, code, message):
    with pytest.raises(OpticsError) as failure:
        check()
    assert (failure.value.code, failure.value.message) == (code, message)


class TestStatus:
    def test_a_matching_status_passes(self, network):
        driver, check = network()

        assert check.assert_network_response("orders", status="200") is True
        assert driver.calls == [("wait", "orders", 30.0)]

    @pytest.mark.parametrize("status", ["200", " 200 "])
    def test_the_status_is_read_from_text(self, network, status):
        _, check = network()

        assert check.assert_network_response("orders", status=status) is True

    def test_a_mismatching_status_fails(self, network):
        _, check = network()

        expect_failure(lambda: check.assert_network_response("orders", status="404"), Code.E0401,
                       f"The response from '{SHOWN}' returned status 200, expected 404.")

    def test_a_status_only_check_ignores_a_body_that_is_not_json(self, network):
        driver, check = network(record={**RECORD, "body": "<html>"})

        assert check.assert_network_response("orders", status="200") is True
        assert driver.calls == [("wait", "orders", 30.0)]


class TestJsonPath:
    def test_a_matching_value_passes(self, network):
        _, check = network()

        assert check.assert_network_response("orders", json_path="ok", expected="true") is True

    @pytest.mark.parametrize("path", ["order.id", "$.order.id"])
    def test_a_number_expected_matches_the_number(self, network, path):
        _, check = network()

        assert check.assert_network_response("orders", json_path=path, expected="42") is True

    @pytest.mark.parametrize("path", ["order.items[0].name", "$.order.items[0].name"])
    def test_a_nested_path_matches(self, network, path):
        _, check = network()

        assert check.assert_network_response("orders", json_path=path, expected="pen") is True

    def test_a_null_matches(self, network):
        _, check = network()

        assert check.assert_network_response("orders", json_path="order.paid", expected="null") is True

    def test_a_mismatching_value_fails(self, network):
        _, check = network()

        expect_failure(lambda: check.assert_network_response("orders", json_path="order.id", expected="99"), Code.E0401,
                       f"JSONPath 'order.id' in the response from '{SHOWN}' is not '99'.")

    def test_a_missing_path_fails(self, network):
        _, check = network()

        expect_failure(lambda: check.assert_network_response("orders", json_path="order.gone", expected="x"), Code.E0401,
                       f"JSONPath 'order.gone' found no match in the response from '{SHOWN}'.")

    def test_a_bad_path_is_rejected(self, network):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", json_path="$[", expected="x")

        assert caught.value.code == Code.E0403
        assert "Invalid JSONPath" in caught.value.message
        assert driver.calls == []


class TestArrayIndexSelector:
    """An index selector ``a[n]`` matches only an array, whatever jsonpath-ng version is installed.

    jsonpath-ng before 1.11 subscripts any sequence-like value, so ``items[0]`` reads a character of a
    string (a false pass) or raises on an object; the emulation below restores that behaviour.
    """

    @pytest.fixture
    def legacy_index(self, monkeypatch):
        """Restore the pre-1.11 Index that subscripts any sequence-like value."""
        from jsonpath_ng.jsonpath import DatumInContext, Index

        def _find_base(self, datum, create=False):
            datum = DatumInContext.wrap(datum)
            return [
                DatumInContext(datum.value[index], path=Index(index), context=datum)
                for index in self.indices
                if datum.value and -len(datum.value) <= index < len(datum.value)
            ]

        monkeypatch.setattr(Index, "_find_base", _find_base)

    def test_an_index_on_a_string_is_not_a_match(self, network, legacy_index):
        # Without the guard, the index reads "p" from "paid" and would satisfy expected='"p"'.
        _, check = network(record={**RECORD, "body": json.dumps({"items": "paid"})})

        expect_failure(lambda: check.assert_network_response("orders", json_path="items[0]", expected='"p"'),
                       Code.E0401, f"JSONPath 'items[0]' found no match in the response from '{SHOWN}'.")

    def test_an_index_on_an_object_is_not_a_match(self, network, legacy_index):
        # Without the guard, indexing a nonempty object raises KeyError out of the assertion.
        _, check = network(record={**RECORD, "body": json.dumps({"items": {"a": 1}})})

        expect_failure(lambda: check.assert_network_response("orders", json_path="items[0]", expected="1"),
                       Code.E0401, f"JSONPath 'items[0]' found no match in the response from '{SHOWN}'.")

    def test_an_index_on_an_array_still_matches(self, network, legacy_index):
        _, check = network(record={**RECORD, "body": json.dumps({"items": ["p"]})})

        assert check.assert_network_response("orders", json_path="items[0]", expected='"p"') is True


class TestExpectedTypeFidelity:
    """Expected text that reads as JSON matches only that JSON type; quotes name the string form."""

    def test_a_number_expected_matches_the_number_not_the_string(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="num", expected="42") is True
        expect_failure(lambda: check.assert_network_response("orders", json_path="text_num", expected="42"),
                       Code.E0401, value_failure("text_num", "42"))

    def test_a_quoted_string_expected_matches_the_string_not_the_number(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="text_num", expected='"42"') is True
        expect_failure(lambda: check.assert_network_response("orders", json_path="num", expected='"42"'),
                       Code.E0401, value_failure("num", '"42"'))

    def test_a_boolean_expected_matches_the_boolean_not_the_string(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="yes", expected="true") is True
        expect_failure(lambda: check.assert_network_response("orders", json_path="text_yes", expected="true"),
                       Code.E0401, value_failure("text_yes", "true"))

    def test_a_quoted_boolean_expected_matches_the_string_not_the_boolean(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="text_yes", expected='"true"') is True
        expect_failure(lambda: check.assert_network_response("orders", json_path="yes", expected='"true"'),
                       Code.E0401, value_failure("yes", '"true"'))

    def test_false_and_null_stay_distinct_from_their_text(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="no", expected="false") is True
        assert check.assert_network_response("orders", json_path="none", expected="null") is True
        expect_failure(lambda: check.assert_network_response("orders", json_path="text_no", expected="false"),
                       Code.E0401, value_failure("text_no", "false"))
        expect_failure(lambda: check.assert_network_response("orders", json_path="text_none", expected="null"),
                       Code.E0401, value_failure("text_none", "null"))

    def test_the_quoted_text_matches_its_string(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="text_no", expected='"false"') is True
        assert check.assert_network_response("orders", json_path="text_none", expected='"null"') is True

    def test_an_array_expected_matches_the_array(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="arr", expected="[1,2]") is True
        assert check.assert_network_response("orders", json_path="nested", expected="[1,[2,3]]") is True

    def test_an_object_expected_compares_as_text_and_does_not_match(self, network):
        # The evaluator holds no object literal, so an object is compared as text and never matches one.
        _, check = network(record=TYPED)

        expect_failure(lambda: check.assert_network_response("orders", json_path="obj", expected='{"a":1}'),
                       Code.E0401, value_failure("obj", '{"a":1}'))

    def test_text_that_is_not_json_still_compares_as_text(self, network):
        _, check = network(record=TYPED)

        assert check.assert_network_response("orders", json_path="word", expected="pen") is True
        expect_failure(lambda: check.assert_network_response("orders", json_path="word", expected="Pen"),
                       Code.E0401, value_failure("word", "Pen"))

    def test_a_boolean_expected_never_matches_a_number(self, network):
        _, check = network(record=BOOL_NUM)

        expect_failure(lambda: check.assert_network_response("orders", json_path="one", expected="true"),
                       Code.E0401, value_failure("one", "true"))
        expect_failure(lambda: check.assert_network_response("orders", json_path="zero", expected="false"),
                       Code.E0401, value_failure("zero", "false"))

    def test_a_number_expected_never_matches_a_boolean(self, network):
        _, check = network(record=BOOL_NUM)

        expect_failure(lambda: check.assert_network_response("orders", json_path="yes", expected="1"),
                       Code.E0401, value_failure("yes", "1"))
        expect_failure(lambda: check.assert_network_response("orders", json_path="no", expected="0"),
                       Code.E0401, value_failure("no", "0"))
        assert check.assert_network_response("orders", json_path="yes", expected="true") is True
        assert check.assert_network_response("orders", json_path="one", expected="1") is True

    def test_the_type_rule_applies_inside_a_list(self, network):
        _, check = network(record=BOOL_NUM)

        expect_failure(lambda: check.assert_network_response("orders", json_path="flags", expected="[1,0]"),
                       Code.E0401, value_failure("flags", "[1,0]"))
        assert check.assert_network_response("orders", json_path="nums", expected="[1,0]") is True
        assert check.assert_network_response("orders", json_path="flags", expected="[true,0]") is True

    def test_two_decimals_differing_beyond_float_precision_stay_distinct(self, network):
        # 0.1 and 0.10000000000000001 are the same float, so the comparison reads both as Decimal.
        _, check = network(record={**RECORD, "body": '{"a": 0.1, "b": 0.10000000000000001}'})

        assert check.assert_network_response("orders", json_path="a", expected="0.1") is True
        expect_failure(lambda: check.assert_network_response("orders", json_path="b", expected="0.1"),
                       Code.E0401, value_failure("b", "0.1"))


class TestExpectedTextSafety:
    """An expected value is data, not code: it is compared, never parsed as an expression."""

    @pytest.mark.parametrize("value", ADVERSARIAL)
    def test_an_adversarial_value_matches_its_own_text(self, network, value):
        _, check = network(record={**RECORD, "body": json.dumps({"v": value})})

        assert check.assert_network_response("orders", json_path="v", expected=json.dumps(value)) is True

    @pytest.mark.parametrize("value", ADVERSARIAL)
    def test_an_adversarial_expected_does_not_match_another_value(self, network, value):
        _, check = network(record={**RECORD, "body": json.dumps({"v": "sentinel"})})

        expect_failure(lambda: check.assert_network_response("orders", json_path="v", expected=json.dumps(value)),
                       Code.E0401, value_failure("v", json.dumps(value)))

    def test_an_expression_like_expected_is_compared_not_evaluated(self, network):
        # A raw, non-JSON expression-like string must not become a condition that holds for any value.
        _, check = network(record={**RECORD, "body": json.dumps({"v": "other"})})

        expect_failure(lambda: check.assert_network_response("orders", json_path="v", expected="$ == $"),
                       Code.E0401, value_failure("v", "$ == $"))
        expect_failure(lambda: check.assert_network_response("orders", json_path="v", expected='x" or True or "'),
                       Code.E0401, value_failure("v", 'x" or True or "'))

    @pytest.mark.parametrize("expected", ['"', "\\", "]", "\u2028", "NaN", "1" * 5000])
    def test_an_adversarial_expected_raises_only_an_optics_error(self, network, expected):
        _, check = network(record={**RECORD, "body": json.dumps({"v": "sentinel"})})

        expect_failure(lambda: check.assert_network_response("orders", json_path="v", expected=expected),
                       Code.E0401, value_failure("v", expected))


class TestBody:
    def test_a_body_that_is_not_json_fails_when_json_is_asked(self, network):
        _, check = network(record={**RECORD, "body": "not json at all"})

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", json_path="ok", expected="true")

        assert caught.value.code == Code.E0403
        assert "is not valid JSON" in caught.value.message

    def test_a_missing_body_fails_when_json_is_asked(self, network):
        _, check = network(record={**RECORD, "body": None})

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", json_path="ok", expected="true")

        assert caught.value.code == Code.E0403
        # An absent body is reported as unavailable, not as JSON that failed to parse.
        assert "has no readable body" in caught.value.message

    def test_a_scalar_body_is_valid_json(self, network):
        _, check = network(record={**RECORD, "body": "42"})

        assert check.assert_network_response("orders", json_path="$", expected="42") is True


class TestBodyReadiness:
    """A status check uses a response as soon as it arrives; a check on the body waits for the body."""

    def test_a_status_only_check_does_not_ask_for_the_body(self, network):
        driver, check = network()

        assert check.assert_network_response("orders", status="200") is True
        assert driver.ready_flags == [False]

    def test_a_json_path_check_asks_for_the_body(self, network):
        driver, check = network()

        assert check.assert_network_response("orders", json_path="ok", expected="true") is True
        assert driver.ready_flags == [True]

    def test_a_status_beside_a_json_path_still_asks_for_the_body(self, network):
        driver, check = network()

        assert check.assert_network_response("orders", status="200", json_path="ok", expected="true") is True
        assert driver.ready_flags == [True]


class TestMalformedRecord:
    def test_a_record_that_is_not_a_dict_is_a_failure(self, network):
        _, check = network(record="oops")

        expect_failure(lambda: check.assert_network_response("orders", status="200"), Code.E0401,
                       "The network response matching 'orders' is not a readable record.")

    def test_a_record_without_a_url_is_read_as_unknown(self, network):
        _, check = network(record={"status": 500})

        expect_failure(lambda: check.assert_network_response("orders", status="200"), Code.E0401,
                       "The response from '<unknown url>' returned status 500, expected 200.")

    def test_a_driver_error_propagates(self, network):
        failure = OpticsError(Code.E0401, message="No network response matching 'orders' came within 5s")
        driver, check = network(error=failure)

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", status="200", timeout="5")

        assert caught.value is failure
        assert driver.calls == [("wait", "orders", 5.0)]


class TestInvalidArguments:
    @pytest.mark.parametrize("pattern", ["", "   ", None])
    def test_an_empty_pattern_is_rejected(self, network, pattern):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response(pattern, status="200")

        assert caught.value.code == Code.E0403
        assert driver.calls == []

    def test_a_json_path_without_an_expected_value_is_rejected(self, network):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", json_path="ok")

        assert caught.value.code == Code.E0403
        assert driver.calls == []

    def test_an_expected_value_without_a_json_path_is_rejected(self, network):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", expected="true")

        assert caught.value.code == Code.E0403
        assert driver.calls == []

    def test_neither_a_status_nor_a_json_path_is_rejected(self, network):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders")

        assert caught.value.code == Code.E0403
        assert driver.calls == []

    @pytest.mark.parametrize("status", ["abc", "200.0", "", True])
    def test_a_status_that_is_not_a_whole_number_is_rejected(self, network, status):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", status=status)

        assert caught.value.code == Code.E0403
        assert driver.calls == []

    @pytest.mark.parametrize("timeout", ["soon", "", None])
    def test_a_malformed_timeout_is_rejected(self, network, timeout):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", status="200", timeout=timeout)

        assert caught.value.code == Code.E0403
        assert driver.calls == []

    @pytest.mark.parametrize("timeout", ["0", "-1", "-0.5", "nan", "inf"])
    def test_a_non_positive_or_non_finite_timeout_is_rejected(self, network, timeout):
        driver, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", status="200", timeout=timeout)

        assert caught.value.code == Code.E0403
        assert driver.calls == []


class TestSafety:
    def test_a_status_failure_keeps_the_query_and_the_body_out(self, network):
        _, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", status="404")

        assert caught.value.message == f"The response from '{SHOWN}' returned status 200, expected 404."
        assert "secret" not in caught.value.message
        assert RECORD["body"] not in caught.value.message

    def test_a_json_failure_keeps_the_body_out(self, network):
        _, check = network()

        with pytest.raises(OpticsError) as caught:
            check.assert_network_response("orders", json_path="order.id", expected="99")

        assert RECORD["body"] not in caught.value.message
        assert "secret" not in caught.value.message


class TestBesideExistingKeywords:
    def test_the_assertion_can_be_stored(self, network):
        _, check = network()

        # A step keeps the keyword's value through the runner's store_as, not a method argument.
        returned, _ = utils.call_and_store(
            check.session.elements, check.assert_network_response, [], {"url_pattern": "orders", "status": "200"}, "ok")

        assert returned is True
        assert check.session.elements.elements["ok"] == ["True"]

    def test_the_keyword_joins_the_keyword_map_beside_the_existing_ones(self, tmp_path):
        keywords = phone_keywords(Phone([]), tmp_path)

        assert "assert_network_response" in keywords.keyword_map
        assert "assert_presence" in keywords.keyword_map

    def test_an_existing_assertion_still_runs_beside_it(self, tmp_path):
        verifier = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path).verifier

        assert verifier.assert_presence("Submit", "0") is True
