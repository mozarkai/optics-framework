import json

from optics_framework.common.logging_config import (
    is_http_secret_name,
    is_secret_name,
    mask_secrets,
    redact_har_body,
    redact_http_headers,
    redact_http_value,
    register_secret,
    sanitize_http_text,
    sanitize_query_pairs,
    sanitize_url,
)
from optics_framework.common.models import ElementData


def test_a_marked_element_stays_masked_after_the_first_stored_value():
    elements = ElementData()
    elements.add_element("pin", "@:5555")
    register_secret(elements.secrets, "title", "Backpack")

    assert mask_secrets("PIN 5555") == "PIN ****"


def test_http_secret_names_remain_scoped_without_broadening_global_names():
    for name in ("Cookie", "Set-Cookie", "X-Signature", "sig", "Authorization", "X-API-Key"):
        assert is_http_secret_name(name)
    assert not is_secret_name("Cookie")
    assert not is_secret_name("sig")
    assert not is_secret_name("session_id")
    assert not is_http_secret_name("X-Correlation-Id")
    assert not is_http_secret_name("Content-Type")


def test_sanitize_url_masks_userinfo_and_sensitive_query_preserving_path_and_safe_params():
    elements = ElementData()
    register_secret(elements.secrets, "token", "REG_PATH_SECRET")

    raw = "https://svc:PASS_123@api.example.test:8443/v1/REG_PATH_SECRET/items?api_key=KEY_1&sig=SIG_2&page=2&tag=ok"
    sanitized = sanitize_url(raw)

    assert sanitized == "https://svc:****@api.example.test:8443/v1/****/items?api_key=****&sig=****&page=2&tag=ok"
    assert sanitize_query_pairs("api_key=KEY_1&sig=SIG_2&page=2") == [
        {"name": "api_key", "value": "****"},
        {"name": "sig", "value": "****"},
        {"name": "page", "value": "2"},
    ]


def test_redact_http_headers_and_values_do_not_mutate_originals():
    elements = ElementData()
    register_secret(elements.secrets, "bearer_val", "SYNTH_REG_VAL")

    headers = {
        "Authorization": "Bearer SYNTH_BEARER",
        "Cookie": "sid=SYNTH_COOKIE",
        "X-Note": "uses SYNTH_REG_VAL",
        "X-Correlation-Id": "corr-42",
    }
    body = {
        "username": "alice",
        "password": "SYNTH_PASSWORD",
        "pin": 9876,
        "oauth": {"client_secret": "SYNTH_CLIENT_SEC", "grant_type": "password"},
        "tags": ["public", "SYNTH_REG_VAL"],
    }

    redacted_headers = redact_http_headers(headers)
    redacted_body = redact_http_value(body)

    assert redacted_headers == {
        "Authorization": "****",
        "Cookie": "****",
        "X-Note": "uses ****",
        "X-Correlation-Id": "corr-42",
    }
    assert redacted_body == {
        "username": "alice",
        "password": "****",
        "pin": "****",
        "oauth": {"client_secret": "****", "grant_type": "password"},
        "tags": ["public", "****"],
    }
    assert headers["Authorization"] == "Bearer SYNTH_BEARER"
    assert body["oauth"]["client_secret"] == "SYNTH_CLIENT_SEC"


def test_redact_har_body_handles_json_and_plaintext():
    elements = ElementData()
    register_secret(elements.secrets, "secret", "PLAIN_TEXT_TOK")

    json_body = json.dumps({"access_token": "JWT_123", "status": "ok"})
    assert json.loads(redact_har_body(json_body)) == {"access_token": "****", "status": "ok"}
    assert redact_har_body("token was PLAIN_TEXT_TOK in body") == "token was **** in body"
    assert (
        sanitize_http_text(
            "Connect failed: https://u:PWD@api.test/v1?sig=SIG_VAL&page=1 with PLAIN_TEXT_TOK"
        )
        == "Connect failed: https://u:****@api.test/v1?sig=****&page=1 with ****"
    )
    assert (
        sanitize_http_text(
            "HTTPSConnectionPool(host='api.test', port=8443): Max retries exceeded with url: /v1/auth?api_key=K1&sig=S1&page=1"
        )
        == "HTTPSConnectionPool(host='api.test', port=8443): Max retries exceeded with url: /v1/auth?api_key=****&sig=****&page=1"
    )


def test_sanitize_url_redacts_oauth_fragments_and_preserves_ordinary_fragments():
    oauth_cb = "https://app.example.test/cb#access_token=SYNTH_ACC&refresh_token=SYNTH_REF&state=xyz&tab=home"
    assert sanitize_url(oauth_cb) == "https://app.example.test/cb#access_token=****&refresh_token=****&state=xyz&tab=home"
    assert sanitize_url("https://docs.example.test/guide#section-2") == "https://docs.example.test/guide#section-2"
    assert sanitize_url("https://app.example.test/view#tab=profile&page=3") == "https://app.example.test/view#tab=profile&page=3"


def test_plural_http_secret_names_redact_strings_and_arrays_without_changing_global_words():
    for plural in ("tokens", "secrets", "keys", "passwords", "credentials"):
        assert is_http_secret_name(plural)
        assert not is_secret_name(plural)

    payload = {
        "tokens": ["SYNTH_T1", "SYNTH_T2"],
        "secrets": "SYNTH_SEC_STR",
        "keys": ["SYNTH_K1", "SYNTH_K2"],
        "passwords": ["SYNTH_P1"],
        "credentials": ["SYNTH_C1"],
        "labels": ["public", "safe"],
    }
    assert redact_http_value(payload) == {
        "tokens": ["****", "****"],
        "secrets": "****",
        "keys": ["****", "****"],
        "passwords": ["****"],
        "credentials": ["****"],
        "labels": ["public", "safe"],
    }


def test_redact_http_value_masks_nested_credentials_and_preserves_env_and_registered_secrets():
    elements = ElementData()
    register_secret(elements.secrets, "secret", "SYNTH_REG_NESTED")

    payload = {
        "credentials": {"value": "PRIVATE_VALUE"},
        "auth": {
            "items": ["SYNTH_A", "SYNTH_B"],
            "deep": {"level2": [{"raw": "SYNTH_DEEP"}]},
        },
        "profile": {"display": "alice", "api_key": "SYNTH_CHILD_KEY"},
        "pin": 1234,
        "token_enabled": True,
        "empty_token": None,
        "auth_env": {"env_var": "MY_AUTH_ENV", "nested_secret": "SYNTH_INNER"},
        "notes": ["ok", "contains SYNTH_REG_NESTED"],
    }

    redacted = redact_http_value(payload)

    assert redacted == {
        "credentials": {"value": "****"},
        "auth": {
            "items": ["****", "****"],
            "deep": {"level2": [{"raw": "****"}]},
        },
        "profile": {"display": "alice", "api_key": "****"},
        "pin": "****",
        "token_enabled": "****",
        "empty_token": None,
        "auth_env": {"env_var": "MY_AUTH_ENV", "nested_secret": "****"},
        "notes": ["ok", "contains ****"],
    }
    assert payload["credentials"]["value"] == "PRIVATE_VALUE"
    assert payload["auth"]["deep"]["level2"][0]["raw"] == "SYNTH_DEEP"


def test_redact_http_headers_sanitizes_signed_urls_without_mutating_originals():
    elements = ElementData()
    register_secret(elements.secrets, "token", "SYNTH_HDR_REG")

    headers = {
        "Authorization": "Bearer SYNTH_BEARER",
        "Location": "https://auth.test/cb?sig=PRIVATE_VALUE&state=xyz",
        "X-Webhook-Callback": "https://hook.test/notify?signature=SYNTH_SIG&id=42",
        "X-Blob-Url": "https://acct.blob.core.windows.net/c/b?sv=2022-11-02&sig=SYNTH_SAS&sas=SYNTH_SAS_TOK",
        "Referer": "https://docs.example.test/guide?page=2#sec",
        "X-Note": "uses SYNTH_HDR_REG",
    }

    redacted = redact_http_headers(headers)

    assert redacted == {
        "Authorization": "****",
        "Location": "https://auth.test/cb?sig=****&state=xyz",
        "X-Webhook-Callback": "https://hook.test/notify?signature=****&id=42",
        "X-Blob-Url": "https://acct.blob.core.windows.net/c/b?sv=2022-11-02&sig=****&sas=****",
        "Referer": "https://docs.example.test/guide?page=2#sec",
        "X-Note": "uses ****",
    }
    assert headers["Location"] == "https://auth.test/cb?sig=PRIVATE_VALUE&state=xyz"


def test_sanitize_url_and_query_pairs_handle_semicolons_mixed_separators_encoded_names_and_blanks():
    url = "https://api.example.test/v1/items?page=1;sig=PRIVATE_VALUE&api%5Fkey=KEY_1;api%5Fkey=KEY_2&flag=&empty;tag=ok"
    sanitized_url = sanitize_url(url)
    assert sanitized_url == (
        "https://api.example.test/v1/items?page=1;sig=****&api%5Fkey=****;api%5Fkey=****&flag=&empty;tag=ok"
    )

    query = "page=1;sig=PRIVATE_VALUE&api%5Fkey=KEY_1;api%5Fkey=KEY_2&flag=&empty;tag=ok"
    assert sanitize_query_pairs(query) == [
        {"name": "page", "value": "1"},
        {"name": "sig", "value": "****"},
        {"name": "api_key", "value": "****"},
        {"name": "api_key", "value": "****"},
        {"name": "flag", "value": ""},
        {"name": "empty", "value": ""},
        {"name": "tag", "value": "ok"},
    ]
