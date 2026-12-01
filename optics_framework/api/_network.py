"""Shared helpers for network response keywords and assertions."""

import json
import math
from typing import Any, Callable, Optional

from jsonpath_ng import parse as jsonpath_parse

from optics_framework.common import expression, utils
from optics_framework.common.driver_interface import CapturedNetworkResponse
from optics_framework.common.error import Code, OpticsError, plain
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import mask_secrets


def parse_timeout(timeout: str | float | int) -> float:
    """Parse and validate a finite, strictly positive timeout in seconds."""
    if isinstance(timeout, bool):
        raise OpticsError(Code.E0403, message=f"timeout must be a number, not '{timeout}'")
    try:
        value = float(timeout)
    except (OverflowError, TypeError, ValueError) as e:
        raise OpticsError(Code.E0403, message=f"timeout must be a number, not '{timeout}'") from e
    if not math.isfinite(value) or value <= 0:
        raise OpticsError(Code.E0403, message=f"timeout must be a finite positive number, not '{timeout}'")
    return value


def parse_optional_status(expected_status: Optional[str | int | float]) -> Optional[int]:
    """Parse an optional HTTP status code (100-599), rejecting booleans and non-integral floats."""
    if expected_status is None or str(expected_status).strip() == "":
        return None
    if isinstance(expected_status, bool):
        raise OpticsError(Code.E0403, message=f"expected_status must be an integer, not '{expected_status}'")
    if isinstance(expected_status, float) and (not math.isfinite(expected_status) or not expected_status.is_integer()):
        raise OpticsError(Code.E0403, message=f"expected_status must be an integer, not '{expected_status}'")
    try:
        status = int(expected_status)
    except (OverflowError, TypeError, ValueError) as e:
        raise OpticsError(
            Code.E0403, message=f"expected_status must be an integer, not '{expected_status}'"
        ) from e
    if not 100 <= status <= 599:
        raise OpticsError(
            Code.E0403,
            message=f"expected_status must be a valid HTTP status code (100-599), not '{expected_status}'",
        )
    return status


def parse_optional_since(since: Optional[str | float | int]) -> Optional[float]:
    """Parse an optional finite freshness timestamp boundary."""
    if since is None or str(since).strip() == "":
        return None
    if isinstance(since, bool):
        raise OpticsError(Code.E0403, message=f"since must be a number, not '{since}'")
    try:
        value = float(since)
    except (OverflowError, TypeError, ValueError) as e:
        raise OpticsError(Code.E0403, message=f"since must be a number, not '{since}'") from e
    if not math.isfinite(value):
        raise OpticsError(Code.E0403, message=f"since must be a finite number, not '{since}'")
    return value


def call_network_driver(driver: InstanceFallback, capability: str, fn: Callable[[], Any]) -> Any:
    """Invoke a network capability across capable drivers, preferring ``current_instance`` if capable."""
    instances = getattr(driver, "instances", None) or []
    if not instances:
        return fn()
    capable = [d for d in instances if d.supports(capability)]
    if not capable:
        raise OpticsError(
            Code.E0105,
            message=f"'{capability}' is not supported by the configured driver.",
        )
    current = getattr(driver, "current_instance", None)
    ordered = [current, *(d for d in capable if d is not current)] if any(d is current for d in capable) else capable
    last_error: Optional[Exception] = None
    for candidate in ordered:
        try:
            with driver.routed_to(candidate):
                return fn()
        except OpticsError as e:
            if e.code not in (Code.E0102, Code.E0105):
                raise
            if not (isinstance(last_error, OpticsError) and last_error.code == Code.E0105 and e.code == Code.E0102):
                last_error = e
    if last_error is not None:
        raise last_error
    raise OpticsError(Code.E0105, message=f"'{capability}' is not supported by the configured driver.")


def serialize_captured_response(record: CapturedNetworkResponse) -> dict[str, Any]:
    """Convert a ``CapturedNetworkResponse`` into a JSON-serializable dict for ``store_as`` and SDK callers."""
    body_value: Any = record.body
    if isinstance(record.body, str) and record.body != "":
        try:
            body_value = json.loads(record.body)
        except (json.JSONDecodeError, TypeError):
            body_value = record.body
    return {
        "url": utils.redact_url_secrets(record.url),
        "method": record.method,
        "status": record.status,
        "headers": utils.redact_headers(record.headers),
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


_ENVELOPE_KEYS = frozenset({
    "url",
    "method",
    "status",
    "headers",
    "content_type",
    "body",
    "body_ok",
    "body_error",
    "body_truncated",
    "timestamp",
})


def _normalize_jsonpath(jsonpath: str) -> str:
    return jsonpath if jsonpath.lstrip().startswith("$") else f"$.{jsonpath}"


def _envelope_root_key(expr: str) -> Optional[str]:
    if not expr.startswith("$."):
        return None
    return expr.split(".", 2)[1].split("[", 1)[0]


def _targets_envelope(expr: str, payload: dict[str, Any]) -> bool:
    root_key = _envelope_root_key(expr)
    return root_key is not None and root_key in _ENVELOPE_KEYS and root_key in payload


def validate_assertion_params(
    jsonpath: Optional[str],
    expected_value: Optional[str],
    condition: Optional[str],
) -> Any:
    """Validate assertion parameter combinations and pre-compile JSONPath before waiting."""
    if (expected_value is not None or condition is not None) and jsonpath is None:
        raise OpticsError(
            Code.E0403,
            message="expected_value and condition require jsonpath to be specified.",
        )
    if condition is not None:
        expression.validate_condition(condition)
    if jsonpath is None:
        return None
    expr = _normalize_jsonpath(jsonpath)
    try:
        return jsonpath_parse(expr)
    except Exception as e:  # noqa: BLE001 - user-supplied JSONPath expression
        raise OpticsError(Code.E0403, message=f"Invalid JSONPath '{jsonpath}': {plain(e)}", cause=e) from e


def _assert_expected_status(payload: dict[str, Any], safe_url: str, expected_status: Optional[int]) -> None:
    if expected_status is not None and payload.get("status") != expected_status:
        raise OpticsError(
            Code.E0401,
            message=(
                f"Network response from '{safe_url}' returned status {payload.get('status')}, "
                f"expected {expected_status}."
            ),
        )


def _resolve_body_text(payload: dict[str, Any], raw_body: Optional[str]) -> str:
    if raw_body is not None:
        return raw_body
    body_obj = payload.get("body")
    if isinstance(body_obj, str):
        return body_obj
    return json.dumps(body_obj)


def assert_network_payload(
    payload: dict[str, Any],
    *,
    raw_body: Optional[str],
    expected_status: Optional[int],
    contains_text: Optional[str],
    jsonpath: Optional[str],
    expected_value: Optional[str],
    condition: Optional[str],
    compiled_jsonpath: Any = None,
    allow_envelope_query: bool = False,
) -> dict[str, Any]:
    """Run status, substring, and JSONPath assertions on a captured or stored response dict."""
    compiled = (
        compiled_jsonpath
        if compiled_jsonpath is not None
        else validate_assertion_params(jsonpath, expected_value, condition)
    )

    safe_url = utils.redact_url(str(payload.get("url", "")))
    _assert_expected_status(payload, safe_url, expected_status)

    expr = _normalize_jsonpath(jsonpath) if jsonpath is not None else ""
    envelope_only = allow_envelope_query and contains_text is None and jsonpath is not None and _targets_envelope(expr, payload)

    targets_body = contains_text is not None or (
        jsonpath is not None and (not envelope_only or _envelope_root_key(expr) == "body")
    )
    if not targets_body and not envelope_only:
        return payload

    if targets_body:
        _require_usable_body(payload, safe_url, jsonpath)

    body_text = _resolve_body_text(payload, raw_body)

    if contains_text is not None and contains_text not in body_text:
        raise OpticsError(
            Code.E0401,
            message=mask_secrets(f"Response from '{safe_url}' did not contain '{contains_text}'."),
        )

    if jsonpath is not None:
        _assert_jsonpath(
            payload, safe_url, body_text, jsonpath, compiled, expr, expected_value, condition, allow_envelope_query
        )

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
    compiled: Any,
    expr: str,
    expected_value: Optional[str],
    condition: Optional[str],
    allow_envelope_query: bool,
) -> None:
    body_obj = payload.get("body")
    body_usable = payload.get("body_ok") is not False and not payload.get("body_truncated")
    matches: list[Any] = []
    if allow_envelope_query and _targets_envelope(expr, payload) and not body_usable:
        matches = compiled.find(payload)
    elif isinstance(body_obj, (dict, list)):
        matches = compiled.find(body_obj)
    elif not (allow_envelope_query and _targets_envelope(expr, payload)):
        try:
            target_data = json.loads(body_text)
        except (json.JSONDecodeError, TypeError) as e:
            raise OpticsError(
                Code.E0403,
                message=f"Network response from '{safe_url}' is not valid JSON: {plain(e)}",
                cause=e,
            ) from e
        matches = compiled.find(target_data)

    if not matches and allow_envelope_query and _targets_envelope(expr, payload):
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
