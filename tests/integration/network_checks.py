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

# A page that cancels its own request and then leaves.
CANCELLED_EARLY = (
    "fetch('/api/slow', {signal: stop.signal}).catch(() => 0); setTimeout(() => { stop.abort(); leave(); }, 50);", "/api/slow",
)
# A page that leaves while a stream is still coming.
OPEN_STREAM = "fetch('/api/stream').then(leave);", "/api/stream"
unclaimed_requests = pytest.mark.parametrize("script,url", [
    CANCELLED_EARLY,
    ("fetch('/api/stream', {signal: stop.signal}).then(() => { stop.abort(); leave(); });", "/api/stream"),
    OPEN_STREAM,
], ids=["cancelled before its answer", "cancelled after its answer", "a stream"])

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


def check_a_response_is_claimed_when_the_page_leaves_on_it(sdk):
    sdk.execute_script("fetch('/api/fail').then(() => { location.href = '/network.html?welcome'; }); null")
    response = sdk.wait_for_response("/api/fail", status="500", timeout="5")
    # Chromium drops a body that the page had not read when it left; Firefox and WebKit still hand it over.
    assert response.get("reason", response["body"]) in ("unavailable", {"error": "boom"})
    assert sdk.wait_for_response("/api/orders", timeout="5")["body"]["items"] == ["tea", "milk", "rice"]


def check_a_cancelled_request_or_a_stream_is_not_claimed_when_the_page_leaves(sdk, script, url):
    sdk.execute_script(
        f"const stop = new AbortController(), leave = () => {{ location.href = '/network.html?welcome'; }}; {script} null"
    )
    # The next page's own request says that the page has left.
    sdk.wait_for_response("/api/orders", timeout="5")
    with pytest.raises(OpticsError, match=f"No response to '{url}'"):
        sdk.wait_for_response(url, timeout="0.5")


def check_a_new_url_on_the_same_page_keeps_the_body(sdk):
    sdk.execute_script("fetch('/api/orders?routed').then(() => { history.pushState({}, '', '/orders'); }); null")
    assert sdk.wait_for_response("/api/orders?routed", timeout="5")["body"]["items"] == ["tea", "milk", "rice"]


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
