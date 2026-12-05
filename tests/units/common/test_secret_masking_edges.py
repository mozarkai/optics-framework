"""Edge-case tests for the secret-masking helpers.

The masking helpers in ``logging_config`` are the last line of defence between a
suite's secrets and its logs, reports and event payloads. These tests pin the
behaviour that keeps secrets from leaking, so a regression fails loudly here
rather than surfacing a secret in a customer log.
"""
import pytest

from optics_framework.common.logging_config import (
    is_secret_name,
    mask_secrets,
    redact_secret_values,
    use_secrets,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("GET https://user:hunter2@example.com/v1", "GET https://user:****@example.com/v1"),
        ("http://alice:secret@host:8080", "http://alice:****@host:8080"),
    ],
)
def test_url_userinfo_password_is_masked(text, expected):
    assert mask_secrets(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("?api_key=abc123&page=2", "?api_key=****&page=2"),
        ("?token=xyz&x=1", "?token=****&x=1"),
    ],
)
def test_secret_query_parameter_is_masked(text, expected):
    assert mask_secrets(text) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("password", True),
        ("Password", True),
        ("apiKey", True),
        ("api_token", True),
        ("monkey", False),
        ("hockey", False),
        ("keyboard", False),
        ("monitor", False),
    ],
)
def test_secret_name_matching_is_not_greedy(name, expected):
    # A word that merely contains a secret word (e.g. "monkey" -> "key") must not
    # be treated as a secret, so ordinary values are not over-masked.
    assert is_secret_name(name) is expected


def test_registered_secret_is_removed_wherever_it_appears():
    use_secrets({"hunter2secret"})
    assert "hunter2secret" not in mask_secrets(
        "token=hunter2secret&next=hunter2secret"
    )


def test_redaction_hides_secret_named_values_at_depth():
    payload = {"outer": {"password": "hunter2", "kept": "hunter2"}, "api_token": "hunter2"}

    redacted = redact_secret_values(payload)

    assert redacted["outer"]["password"] == "****"
    assert redacted["api_token"] == "****"
    assert redacted["outer"]["kept"] == "hunter2"


def test_env_var_names_are_not_redacted():
    # ``*_env`` keys hold the name of an environment variable, not a secret value.
    assert redact_secret_values({"api_key_env": "MY_API_KEY"}) == {
        "api_key_env": "MY_API_KEY"
    }
