"""Wait For Response checks that the Playwright and Selenium journeys share.

Each check takes an Optics SDK whose page is the shop's network page. A script fires its request
without waiting for it, so the same script works on either driver.
"""
import traceback

import pytest

from optics_framework.common.error import Code, OpticsError

invalid_waits = pytest.mark.parametrize("url,path,condition,code", [
    ("  ", "$", None, Code.E0403),
    ("/api/fail", "$.", None, Code.E0403),
    ("/api/fail", "$", "$ ==", Code.E0403),
    ("/api/fail", "$", "unknown > 0", Code.E0403),
    ("/api/fail", "$", "len()", Code.E0403),
    ("/api/fail", "$", "$.upper()", Code.E0406),
])

decoded_sizes = pytest.mark.parametrize("route,expected", [
    ("/api/gzip-json", {"n": 1}),
    ("/api/chunked-json", {"n": 1}),
    ("/api/no-length", "small"),
])


def check_root_body_check_distinguishes_json_null_from_an_omitted_body(sdk):
    sdk.execute_script("fetch('/api/null')")
    captured = sdk.wait_for_response("/api/null", path="$")
    assert captured["body"] is None
    assert "reason" not in captured

    sdk.execute_script("fetch('/api/null')")
    assert sdk.wait_for_response("/api/null", path="$", condition="$ == null")["body"] is None

    sdk.execute_script("fetch('/api/compressed')")
    with pytest.raises(OpticsError, match="too large") as caught:
        sdk.wait_for_response("/api/compressed", path="$")
    assert caught.value.code == Code.E0401


def _assert_private_error(error, code, secret):
    assert error.code == code
    assert secret not in str(error)
    assert secret not in "".join(traceback.format_exception(error))
    for chained in (error.__cause__, error.__context__):
        if chained is not None:
            assert secret not in str(chained)


def check_invalid_jsonpath_keeps_the_registered_operator_private(sdk, search_field):
    secret = "privateOperator"
    sdk.enter_text(search_field, "@:" + secret)
    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        sdk.wait_for_response("/api/fail", path=f"`{secret}`")
    _assert_private_error(caught.value, Code.E0403, secret)


def check_failed_conversion_keeps_the_matched_value_private(sdk, search_field):
    secret = "boom"
    sdk.enter_text(search_field, "@:" + secret)
    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        sdk.wait_for_response("/api/fail", path="$.error", condition="int($) > 0")
    _assert_private_error(caught.value, Code.E0403, secret)

    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as refused:
        sdk.wait_for_response("/api/fail", path="$.error", condition="$.upper()")
    _assert_private_error(refused.value, Code.E0406, secret)


def check_invalid_wait_leaves_matching_response_available(sdk, url, path, condition, code):
    sdk.press_element("Load broken")
    with pytest.raises(OpticsError) as caught:
        sdk.wait_for_response(url, path=path, condition=condition)
    assert caught.value.code == code
    assert sdk.wait_for_response("/api/fail", path="$.error")["body"] == {"error": "boom"}


def check_binary_media_type_ignores_filename_parameter(sdk):
    sdk.execute_script("fetch('/api/binary')")
    assert sdk.wait_for_response("/api/binary")["reason"] == "binary"


def check_decoded_size_controls_response_capture(sdk, route, expected):
    sdk.execute_script(f"fetch('{route}').then(r => r.arrayBuffer()).then(() => true)")
    response = sdk.wait_for_response(route)
    assert response["status"] == 200
    assert response.get("reason", response["body"]) == expected


def check_a_mock_answers_a_request_until_the_mocks_are_cleared(sdk):
    sdk.mock_response("**/api/*", "200", "late")
    sdk.mock_response("/api/orders", "503", '{"error": "down"}')
    sdk.mock_response("/api/orders", "503", '{"error": "newest"}')
    sdk.launch_app(sdk.execute_script("return location.href"))
    sdk.execute_script("fetch('/api/orders')")
    mocked = sdk.wait_for_response("/api/orders")
    assert (mocked["status"], mocked["body"]) == (503, {"error": "newest"})
    sdk.execute_script("fetch('/api/fail')")
    by_glob = sdk.wait_for_response("/api/fail")
    assert (by_glob["status"], by_glob["body"]) == (200, "late")

    # Cross-origin JSON POST sends a CORS preflight OPTIONS request that the fixture server refuses with 501.
    other_origin = sdk.execute_script("return location.origin.replace('127.0.0.1', 'localhost')")
    sdk.mock_response("**/api/cross", "201", '{"ok": true}')
    cross = sdk.execute_script(
        f"return fetch('{other_origin}/api/cross', "
        "{method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'})"
        ".then(async r => [r.status, await r.json()])"
    )
    assert cross == [201, {"ok": True}]

    sdk.clear_mocks()
    sdk.execute_script("fetch('/api/orders')")
    served = sdk.wait_for_response("/api/orders")
    assert (served["status"], served["body"]["items"]) == (200, ["tea", "milk", "rice"])


def check_network_calls_lists_what_the_page_did_since_the_last_action(sdk):
    origin = sdk.execute_script("return location.origin")
    sdk.execute_script("fetch('/api/orders?ticket=private-word').then(() => fetch('/api/fail'))")
    sdk.wait_for_response("/api/fail")
    json_type = "application/json"
    # The failed call is listed although the wait has claimed it, and listing the other one does not claim it.
    assert sdk.get_network_calls() == [
        {"method": "GET", "status": 200, "url": f"{origin}/api/orders", "type": json_type},
        {"method": "GET", "status": 500, "url": f"{origin}/api/fail", "type": json_type},
    ]
    assert sdk.wait_for_response("/api/orders")["status"] == 200

    sdk.execute_script("document.title = 'Next step'")
    assert sdk.get_network_calls() == []


def check_network_calls_leaves_out_the_calls_of_another_tab(sdk):
    sdk.execute_script("document.title = 'Active orders'; window.other = window.open('/network.html?background'); null")
    sdk.switch_window("Orders feed")
    sdk.switch_window("Active orders")
    sdk.execute_script("window.other.fetch('/api/tab').then(() => fetch('/api/fail')); null")
    sdk.wait_for_response("/api/fail")
    assert [call["status"] for call in sdk.get_network_calls()] == [500]
