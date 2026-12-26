import pytest

from optics_framework.common.error_detection import detect_errors_in_text, extract_visible_text


def _xml(*nodes):
    return "<hierarchy>" + "".join(f"<node {node}/>" for node in nodes) + "</hierarchy>"


def _html(body, head=""):
    return f"<!doctype html><html><head>{head}</head><body>{body}</body></html>"


@pytest.mark.parametrize("page, code, match_string, matched_on", [
    pytest.param(_xml('text="Payment failed: card declined"'), "PAY", "payment failed", "match_string", id="the words in a longer text"),
    pytest.param(_xml('text="Something went&#10;wrong."'), "ERR", "Something went wrong", "match_string", id="a text of two lines"),
    pytest.param(_xml('text="支付失败，请重试"'), "ERR", "支付失败", "match_string", id="a script without spaces"),
    pytest.param(_xml('text="Unknown fault ORA-00942"'), "ORA-00942", "table or view does not exist", "code", id="the code alone"),
    pytest.param(_xml('text="HTTP 404"'), "404", "", "code", id="a number with no match string"),
    pytest.param(_html("<p><b>Session</b> expired</p>"), "ERR", "session expired", "match_string", id="words in inline markup"),
    pytest.param(_html("<p>Session<br>expired</p>"), "ERR", "session expired", "match_string", id="words on two lines of a text"),
    pytest.param(_html("<div style='visibility: visible'>Session expired</div>"), "ERR", "session expired", "match_string", id="a style that shows"),
    pytest.param(_html("<div style='visibility: hidden'>Session <p style='visibility: visible'>Session expired</p></div>"),
                 "ERR", "session expired", "match_string", id="a part that shows of a hidden one"),
    pytest.param(_html("<div style='display:none; display:block; visibility:visible !important; visibility:hidden'>Session expired</div>"),
                 "ERR", "session expired", "match_string", id="a style whose last word shows"),
    pytest.param(_html("<select size='3'><option>All</option><option>Session expired</option></select>"),
                 "ERR", "session expired", "match_string", id="an option of a list box"),
    pytest.param(_html("<select><option>All</option><option>Session expired</option></select>"),
                 "ERR", "session expired", None, id="an option of a closed list"),
    pytest.param(_xml('text="IBAN DE12 3456"'), "E12", "Card declined", None, id="a code inside a word"),
    pytest.param(_xml('text="Order 404 shipped"'), "404", "Page not found", None, id="a number that is the code"),
    pytest.param(_xml('text="Balance ₹1,500.00"'), "500", "", None, id="a number inside an amount"),
    pytest.param(_html("<p>Order 1<b>404</b></p>"), "404", "", None, id="a number in two pieces"),
    pytest.param(_xml('text="View abendoned carts"'), "ERR", "ABEND", None, id="a word inside a word"),
    pytest.param(_xml('text="Last payment"', 'text="Failed logins: 0"'), "ERR", "payment failed", None, id="words of two labels"),
    pytest.param(_html("<td>Last payment</td><td>Failed logins</td>"), "ERR", "payment failed", None, id="words of two cells"),
    pytest.param(_xml('text="Session expired" displayed="false"'), "ERR", "session expired", None, id="an Android node not displayed"),
    pytest.param(_xml('label="Session expired" visible="false"'), "ERR", "session expired", None, id="an iOS node not visible"),
    pytest.param('<app><box displayed="false"><node text="Session expired"/></box></app>', "ERR", "session expired", None,
                 id="a node that does not say, in one that does not show"),
    pytest.param('<app><box visible="false"><node label="Session expired" visible="true"/></box></app>', "ERR", "session expired",
                 "match_string", id="an iOS node that shows, in a container that does not"),
    pytest.param(_html("<p hidden>Session expired</p>"), "ERR", "session expired", None, id="a hidden attribute"),
    pytest.param(_html("<div style='color: red; display:none'><p style='display: block'>Session expired</p></div>"),
                 "ERR", "session expired", None, id="a style that hides"),
    pytest.param(_html("<div style='visibility:hidden'><p>Session expired</p></div>"), "ERR", "session expired", None, id="a style that makes invisible"),
    pytest.param(_html("<p>Welcome</p>", "<title>Session expired</title>"), "ERR", "session expired", None, id="the page title"),
])
def test_an_error_is_found_only_as_whole_words_of_one_text_the_screen_shows(page, code, match_string, matched_on):
    found = detect_errors_in_text(extract_visible_text(page), {code: [{"match_string": match_string}]})
    assert [(entry["error_code"], entry["matched_on"]) for entry in found] == ([(code, matched_on)] if matched_on else [])


def test_a_code_defined_by_a_single_dict_is_still_detected():
    definitions = {"PAY": {"match_string": "payment failed", "description": "Payment", "severity": "high"}}
    found = detect_errors_in_text("Payment failed", definitions)
    assert [(entry["error_code"], entry["match_string"]) for entry in found] == [("PAY", "payment failed")]
