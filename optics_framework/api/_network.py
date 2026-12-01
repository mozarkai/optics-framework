"""Shared helpers for network response keywords and assertions."""

import json
from typing import Any, Callable, Optional

from jsonpath_ng import parse as jsonpath_parse

from optics_framework.common import expression, utils
from optics_framework.common.driver_interface import CapturedNetworkResponse
from optics_framework.common.error import Code, OpticsError, plain
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import mask_secrets


def parse_timeout(timeout: str | float | int) -> float:
    """Parse and validate a positive timeout in seconds."""
    try:
        value = float(timeout)
    except (TypeError, ValueError) as e:
        raise OpticsError(Code.E0403, message=f"timeout must be a number, not '{timeout}'") from e
    if value <= 0:
        raise OpticsError(Code.E0403, message=f"timeout must be positive, not '{timeout}'")
    return value


def parse_optional_status(expected_status: Optional[str | int]) -> Optional[int]:
    """Parse an optional HTTP status code."""
    if expected_status is None or str(expected_status).strip() == "":
        return None
    try:
        return int(expected_status)
    except (TypeError, ValueError) as e:
        raise OpticsError(
            Code.E0403, message=f"expected_status must be an integer, not '{expected_status}'"
        ) from e


def parse_optional_since(since: Optional[str | float | int]) -> Optional[float]:
    """Parse an optional freshness timestamp boundary."""
    if since is None or str(since).strip() == "":
        return None
    try:
        return float(since)
    except (TypeError, ValueError) as e:
        raise OpticsError(Code.E0403, message=f"since must be a number, not '{since}'") from e


def call_network_driver(driver: InstanceFallback, capability: str, fn: Callable[[], Any]) -> Any:
    """Invoke a network capability, preserving E0105 when the active or all drivers lack support."""
    instances = getattr(driver, "instances", None) or []
    if instances and not any(d.supports(capability) for d in instances):
        raise OpticsError(
            Code.E0105,
            message=f"'{capability}' is not supported by the configured driver.",
        )
    current = getattr(driver, "current_instance", None)
    if current is not None and not current.supports(capability):
        with driver.routed_to(current):
            return fn()
    return fn()


def serialize_captured_response(record: CapturedNetworkResponse) -> dict[str, Any]:
    """Convert a ``CapturedNetworkResponse`` into a JSON-serializable dict for ``store_as`` and SDK callers."""
    body_value: Any = record.body
    if isinstance(record.body, str) and record.body != "":
        try:
            body_value = json.loads(record.body)
        except (json.JSONDecodeError, TypeError):
            body_value = record.body
    return {
        "url": record.url,
        "method": record.method,
        "status": record.status,
        "headers": dict(record.headers),
        "content_type": record.content_type,
        "body": body_value,
        "body_ok": record.body_ok,
        "body_error": record.body_error,
        "body_truncated": record.body_truncated,
        "timestamp": record.timestamp,
    }


def parse_stored_response(response_json: str) -> dict[str, Any]:
    """Parse a stored JSON response string from ``store_as`` into a response dict."""
    try:
        parsed = json.loads(response_json)
    except (json.JSONDecodeError, TypeError) as e:
        raise OpticsError(
            Code.E0403,
            message=f"response must be a valid JSON response object: {plain(e)}",
            cause=e,
        ) from e
    if not isinstance(parsed, dict) or "status" not in parsed or "url" not in parsed:
        raise OpticsError(
            Code.E0403,
            message="response must be a stored network response object with 'url' and 'status'.",
        )
    return parsed


def assert_network_payload(
    payload: dict[str, Any],
    *,
    raw_body: Optional[str],
    expected_status: Optional[int],
    contains_text: Optional[str],
    jsonpath: Optional[str],
    expected_value: Optional[str],
    condition: Optional[str],
) -> dict[str, Any]:
    """Run status, substring, and JSONPath assertions on a captured or stored response dict."""
    if (expected_value is not None or condition is not None) and jsonpath is None:
        raise OpticsError(
            Code.E0403,
            message="expected_value and condition require jsonpath to be specified.",
        )

    safe_url = utils.redact_url(str(payload.get("url", "")))
    if expected_status is not None and payload.get("status") != expected_status:
        raise OpticsError(
            Code.E0401,
            message=(
                f"Network response from '{safe_url}' returned status {payload.get('status')}, "
                f"expected {expected_status}."
            ),
        )

    needs_body = contains_text is not None or jsonpath is not None
    if not needs_body:
        return payload

    _require_usable_body(payload, safe_url, jsonpath)

    body_obj = payload.get("body")
    body_text = raw_body if raw_body is not None else (
        body_obj if isinstance(body_obj, str) else json.dumps(body_obj)
    )

    if contains_text is not None and contains_text not in body_text:
        raise OpticsError(
            Code.E0401,
            message=mask_secrets(f"Response from '{safe_url}' did not contain '{contains_text}'."),
        )

    if jsonpath is not None:
        _assert_jsonpath(payload, safe_url, body_text, jsonpath, expected_value, condition)

    return payload


def _require_usable_body(payload: dict[str, Any], safe_url: str, jsonpath: Optional[str]) -> None:
    if payload.get("body_ok") is False:
        reason = payload.get("body_error") or "response body could not be read"
        raise OpticsError(
            Code.E0401,
            message=f"Cannot assert body of response from '{safe_url}': {reason}",
        )
    if payload.get("body_truncated") and jsonpath is not None:
        raise OpticsError(
            Code.E0401,
            message=f"Cannot evaluate JSONPath '{jsonpath}' on truncated response body from '{safe_url}'.",
        )
    if payload.get("body") is None:
        raise OpticsError(
            Code.E0401,
            message=f"Response from '{safe_url}' has no body to assert on (status {payload.get('status')}).",
        )


def _assert_jsonpath(
    payload: dict[str, Any],
    safe_url: str,
    body_text: str,
    jsonpath: str,
    expected_value: Optional[str],
    condition: Optional[str],
) -> None:
    expr = jsonpath if jsonpath.lstrip().startswith("$") else f"$.{jsonpath}"
    try:
        compiled = jsonpath_parse(expr)
    except Exception as e:  # noqa: BLE001 - user-supplied JSONPath expression
        raise OpticsError(Code.E0403, message=f"Invalid JSONPath '{jsonpath}': {plain(e)}", cause=e) from e

    # Allow $.status / $.url / $.body.* when asserting on a stored response dict, or JSON body directly.
    target_data: Any
    body_obj = payload.get("body")
    if isinstance(body_obj, (dict, list)):
        target_data = body_obj
    else:
        try:
            target_data = json.loads(body_text)
        except (json.JSONDecodeError, TypeError) as e:
            raise OpticsError(
                Code.E0403,
                message=f"Network response from '{safe_url}' is not valid JSON: {plain(e)}",
                cause=e,
            ) from e

    matches = compiled.find(target_data)
    if not matches and isinstance(body_obj, (dict, list)) and expr.startswith("$.") and expr.split(".", 2)[1].split("[", 1)[0] in payload:
        matches = compiled.find(payload)
    if not matches:
        raise OpticsError(
            Code.E0401,
            message=f"JSONPath '{jsonpath}' matched nothing in response from '{safe_url}'.",
        )

    matched_value = matches[0].value
    if expected_value is not None and str(matched_value) != str(expected_value):
        raise OpticsError(
            Code.E0401,
            message=mask_secrets(
                f"JSONPath '{jsonpath}' on '{safe_url}' returned {matched_value!r}, "
                f"expected {expected_value!r}."
            ),
        )
    if condition is not None and not expression.check_condition(condition, matched_value):
        raise OpticsError(
            Code.E0401,
            message=mask_secrets(
                f"JSONPath '{jsonpath}' on '{safe_url}' returned {matched_value!r}, "
                f"failed condition '{condition}'."
            ),
        )
