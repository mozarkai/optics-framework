"""Which values of an HTTP exchange are credentials, and how api_details.log and api_details.har write the exchange:
one set of rules for every caller that reads a request or a response.

Those files mask a value in two ways:

- **By name**, where it stands. A header or form field whose name makes it a secret (``names_a_secret``: a secret word
  that no later word turns into a description, as ``otp_length`` and ``token_expires_in`` are) is written ``MASK``
  whole, as are the Cookie and Set-Cookie headers. In JSON, so is a text or a number under such a key, however short,
  unless the key's whole name is token, key or auth and the value is plain words (``"key": "environment"``); a name
  with more words (``api_key``, ``access_token``) always masks. An object under a secret name whose own keys name no
  secret is masked whole, as ``named_texts`` reads it, and a body of one JSON text per line or record is masked record
  by record.
- **By learned value**, everywhere else: ``mask_secrets`` masks each value the session learned, and every secret-named
  URL parameter, in the URL, the status text, each header, form field, JSON key and text, and any other body as one
  text. A JSON number is masked only when it is a learned value whole. JSON is judged on what it decodes to, so a
  secret the server escapes its own way (``\\/``, ``\\u0026``) is found too, and is written anew from it when anything
  in it is masked.
"""
import json
import re
from collections.abc import Iterator, Mapping
from typing import Any, NamedTuple, Optional
from urllib.parse import parse_qsl, unquote_plus, urlsplit

import requests

from optics_framework.common import http_message
from optics_framework.common.logging_config import (
    SENSITIVE_PREFIX, describes_a_secret, is_secret_name, is_secret_value, mask_secrets, names_a_secret, secrets_in,
)

# For a value guessed from its key: a shorter one the server chooses, such as "true", would mask every later "true".
LEARNED_SECRET_MIN_LENGTH = 8
FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"
AUTH_SCHEMES = frozenset({"bearer", "basic", "token", "digest"})
_WORD_SEPARATOR = re.compile(r"[ ._-]")
MASK = "****"
# A key named by one of these alone often holds a word that names a thing ("key": "environment").
_BROAD_NAMES = frozenset({"token", "key", "auth"})
# Headers that carry credentials, also under a name that names no secret.
SECRET_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key", "x-auth-token", "x-zosmf-csrf-header",
})
_RECORD_BREAKS = re.compile(r"([\x1e\r\n]+)")


def _plain_words(text: str) -> bool:
    """A word or phrase under a secret-looking key ("key": "environment") names a thing; a credential mixes in digits,
    symbols or case."""
    return all(
        word.isascii() and word.isalpha() and (word.islower() or word.isupper() or word.istitle())
        for word in _WORD_SEPARATOR.split(text)
    )


def scalar_text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def secret_texts(value: Any, key: str | None = None) -> set[str]:
    """Each value whose own key names a secret, unless it is plain words; a ``Bearer <token>`` under any secret-looking
    key, and the token. A key that only describes a secret (``token_type``, ``refresh_token_expires_at``) names none."""
    if isinstance(value, dict):
        return {text for name, item in value.items() for text in secret_texts(item, str(name))}
    if isinstance(value, list):
        return {text for item in value for text in secret_texts(item, key)}
    text = scalar_text(value)
    if text is None or not is_secret_name(key):
        return set()
    scheme, _, credential = text.strip().partition(" ")
    # After a scheme, a value is a credential however it reads, all letters included, and whatever its key says of it.
    if scheme.lower() in AUTH_SCHEMES:
        return {text, credential.strip()} if credential.strip() else set()
    return {text} if names_a_secret(key) and not _plain_words(text.strip()) else set()


def _under_secret_keys(value: Any) -> list[Any]:
    """What the outermost keys in ``value`` that name a secret hold, at any depth, and each item of a list whose items
    name secrets, since such an item that names none is one whole. A key that describes a secret (``token_type``,
    ``key_expires_in``) names none."""
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in ([item] if names_a_secret(str(key)) else _under_secret_keys(item))]
    if isinstance(value, list):
        return list(value) if any(_under_secret_keys(item) for item in value) else []
    return []


def named_texts(value: Any) -> set[str]:
    """Every text and number in a value the test stores under a secret name.

    Each item of a list, as each match of an extract, is a value of its own. An object that names its secrets gives only
    what its keys that name a secret hold, so ``{"token": ..., "expires_in": 3600}`` leaves ``3600`` readable; one that names
    none, such as ``{"value": ..., "token_type": "Bearer"}``, is a secret whole but for what its keys that describe a
    secret hold. Inside an object, a list counts as a list of secrets when one of its items names one, and each of its
    items is then judged the same way.
    """
    if not isinstance(value, (list, dict)):
        text = scalar_text(value)
        return set() if text is None else {text}
    if isinstance(value, list):
        return {text for item in value for text in named_texts(item)}
    # Keys that name a secret but hold no text ({"refresh_token": null}) name none, so the object stays a secret whole.
    if found := _texts_under_secret_keys(value):
        return found
    return {text for key, item in value.items() if not describes_a_secret(str(key)) for text in named_texts(item)}


def _texts_under_secret_keys(value: Any) -> set[str]:
    """What the secret-looking keys in ``value``, or in each of its items, hold, judged as ``named_texts`` judges them,
    and nothing of an object that names no secret."""
    if isinstance(value, list):
        return {text for item in value for text in _texts_under_secret_keys(item)}
    return {text for item in _under_secret_keys(value) for text in named_texts(item)}


def extracted_texts(matches: list[Any], accepted: bool) -> set[str]:
    """What a secret-named extract's ``matches`` hold that is to be masked: every text and number when the response has
    the status the definition expects (``accepted``). Any other status fails the step, and api_details.log is where its
    body is read, so a match that is an object or a list gives only what its secret-looking keys hold, and a text or a
    number the extract matches exactly only when it reads as a credential, so an "error" status is not masked in every
    later log."""
    if accepted:
        return named_texts(matches)
    found: set[str] = set()
    for match in matches:
        text = scalar_text(match)
        if text is None:
            found |= _texts_under_secret_keys(match)
        elif len(text) >= LEARNED_SECRET_MIN_LENGTH and not _plain_words(text.strip()):
            found.add(text)
    return found


def _form_fields(text: str) -> Iterator[tuple[str, str, str]]:
    """Each field of a form body as written: its name, its ``=`` (empty for a bare name) and its value."""
    return (field.partition("=") for field in text.split("&"))


def _form_view(body: Any, headers: Mapping[str, str]) -> Any:
    """A form body's fields, each value as sent and decoded, since the body keeps the encoded text; any other body as it is."""
    if not isinstance(body, str) or http_message.media_type(http_message.header(headers, "content-type")) != FORM_MEDIA_TYPE:
        return body
    fields: dict[str, list[str]] = {}
    for name, _, value in _form_fields(body):
        fields.setdefault(unquote_plus(name), []).extend({value, unquote_plus(value)})
    return fields


def sent_secrets(headers: Mapping[str, str], body: Any) -> set[str]:
    """What a request sends under a secret-looking key, and its cookies; ``body`` is what the request's body holds."""
    found = {*secret_texts(headers), *secret_texts(_form_view(body, headers))}
    for pair in http_message.header(headers, "cookie").split(";"):
        found |= cookie_value(pair)
    return found


def cookie_value(pair: str) -> set[str]:
    """A cookie's value as sent, and without the quotes RFC 6265 allows."""
    value = pair.partition("=")[2].strip()
    return {value, value.strip('"')}


def received_secrets(response: requests.Response, body: Any) -> set[str]:
    """What a response holds under a secret-looking key, and each cookie it sets; ``body`` is the response's JSON or text."""
    found = {*secret_texts(dict(response.headers)), *secret_texts(_form_view(body, response.headers))}
    # The raw headers, since the cookie jar drops a cookie it refuses while its header still reaches the logs.
    for answer in (*getattr(response, "history", ()), response):
        raw = getattr(getattr(answer, "raw", None), "headers", None)
        set_cookies = raw.getlist("Set-Cookie") if hasattr(raw, "getlist") else [answer.headers.get("Set-Cookie", "")]
        # A folded line holds several cookies; an Expires date's comma yields a piece with no value.
        for piece in (piece for header in set_cookies for piece in header.split(",")):
            found |= cookie_value(piece.split(";", 1)[0])
    return found


class MaskedCall(NamedTuple):
    """One API call as api_details.log and api_details.har write it, masked once."""

    url: str
    query: list[tuple[str, str]]
    request_headers: dict[str, str]
    request_body: str | None
    status_text: str
    response_headers: dict[str, str]
    response_body: Any
    response_text: str


def masked_call(
    url: str, headers: Mapping[str, str], body: str | None, response: requests.Response, received: tuple[Any, bool],
) -> MaskedCall:
    """The call as its reports write it. ``body`` is the request's text, and ``received`` the response's JSON and True,
    or its text and False."""
    shown_url = mask_secrets(url)
    # From the masked URL, since decoding first turns a "+" in a secret into a space no learned form matches.
    query = [(mask_secrets(name), mask_secrets(value)) for name, value in parse_qsl(urlsplit(shown_url).query, keep_blank_values=True)]
    request_body = None if body is None else _masked_body(body, *http_message.json_or_text(body), headers)[1]
    response_body, response_text = _masked_body(response.text, *received, response.headers)
    return MaskedCall(
        url=shown_url, query=query, request_headers=_masked_headers(headers), request_body=request_body,
        status_text=mask_secrets(response.reason or ""), response_headers=_masked_headers(response.headers),
        response_body=response_body, response_text=response_text,
    )


def _masked_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name: MASK if name.lower() in SECRET_HEADERS or names_a_secret(name) else mask_secrets(str(value))
        for name, value in headers.items()
    }


def _masked_body(text: str, held: Any, is_json: bool, headers: Mapping[str, str]) -> tuple[Any, str]:
    """A body as the reports write it: what it holds and its text. ``held`` is its JSON when ``is_json``, else
    ``text``."""
    if is_json:
        # What the JSON decodes to, so a secret the server escapes its own way is found too.
        seen = json.dumps(held, ensure_ascii=False)
        if SENSITIVE_PREFIX not in seen and mask_secrets(seen) == seen and mask_secrets(text) == text and not any(map(names_a_secret, _key_names(held))):
            return held, text
        # Written anew from the masked JSON, so a value a duplicate key replaced, which only the text holds, is gone.
        masked = _masked_json(held, secrets_in(seen))
        return masked, json.dumps(masked, ensure_ascii=False)
    kind = http_message.media_type(http_message.header(headers, "content-type"))
    if kind == FORM_MEDIA_TYPE:
        shown = "&".join(_masked_field(*field) for field in _form_fields(text))
    elif kind.partition("/")[2] in http_message.JSON_SEQUENCE_SUBTYPES:
        # The split keeps each run of breaks, at an odd index.
        shown = "".join(
            piece if at % 2 else _masked_body(piece, *http_message.json_or_text(piece), {})[1]
            for at, piece in enumerate(_RECORD_BREAKS.split(text))
        )
    else:
        shown = mask_secrets(text)
    return shown, shown


def _masked_field(name: str, equals: str, value: str) -> str:
    """A form field as written, masked whole when its name makes it a secret or its decoded value holds one."""
    decoded = unquote_plus(value)
    hidden = bool(equals) and (names_a_secret(unquote_plus(name)) or mask_secrets(decoded) != decoded)
    return f"{mask_secrets(name)}{equals}{MASK if hidden else mask_secrets(value)}"


def _key_names(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _key_names(item)
    elif isinstance(value, list):
        for item in value:
            yield from _key_names(item)


def _masked_json(value: Any, found: frozenset[str]) -> Any:
    """A copy of JSON ``value`` with its keys and scalars masked by the rules above; ``found`` is every learned secret
    it holds (``secrets_in``), which each of its texts looks for alone, so a session that learned many masks a large
    body fast."""

    def masked(item: Any, name: str | None, whole: bool = False) -> Any:
        if isinstance(item, dict):
            # An object under a secret name whose own keys name no secret is a secret whole but for what its keys that
            # describe a secret hold, as named_texts reads it.
            whole = whole or (names_a_secret(name) and not _under_secret_keys(item))
            return {_masked_text(str(key), found): masked(child, str(key), whole and not describes_a_secret(str(key))) for key, child in item.items()}
        if isinstance(item, list):
            return [masked(child, name, whole) for child in item]
        return MASK if whole and scalar_text(item) is not None else _masked_scalar(name, item, found)

    return masked(value, None)


def _masked_text(text: str, found: frozenset[str]) -> str:
    if text.startswith(SENSITIVE_PREFIX):
        return f"{SENSITIVE_PREFIX}{MASK}"
    # With no learned secret to look for, only a URL's password or secret-named parameter is left to mask.
    return mask_secrets(text, among=found) if found or "=" in text or "@" in text else text


def _masked_scalar(name: str | None, value: Any, found: frozenset[str]) -> Any:
    text = scalar_text(value)
    if text is None:
        return value
    if names_a_secret(name) and not (str(name).strip().lower() in _BROAD_NAMES and _plain_words(text.strip())):
        return MASK
    if isinstance(value, str):
        return _masked_text(value, found)
    return MASK if is_secret_value(text) else value
