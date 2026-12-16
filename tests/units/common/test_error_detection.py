from optics_framework.common.error_detection import detect_errors_in_text


def test_a_code_defined_by_a_single_dict_is_still_detected():
    definitions = {"PAY": {"match_string": "payment failed", "description": "Payment", "severity": "high"}}
    found = detect_errors_in_text("Payment failed", definitions)
    assert [(entry["error_code"], entry["match_string"]) for entry in found] == [("PAY", "payment failed")]
