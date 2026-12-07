"""Which values of an HTTP exchange are credentials, and how a report writes the exchange: one set of rules for every
caller that reads a request or a response.

A report masks a value in two ways:

- **By name**, where it stands. A value is a secret by its name when the name holds a secret word and no word after the
  last one says the value describes the secret, such as its length, count, type, expiry or time (``otp_length``,
  ``token_expires_in``; ``logging_config.names_a_secret``). Such a header or form field is written ``MASK`` whole, as
  are the Cookie and Set-Cookie headers. In JSON, so is a text or a number under such a key, however short, unless the
  key's only secret words are token, key or auth and the value is plain words (``"key": "environment"``). An object
  under a secret-named key is judged by its own keys, or masked whole when they name no secret (``"credentials":
  [{"type": "password", "value": ...}]``), a list by the key it is under, and a body of one JSON text per line or
  record (``http_message.JSON_SEQUENCE_SUBTYPES``) record by record. A URL query parameter is masked as every log masks
  one, whenever its name holds a secret word (``is_secret_name``), since a URL also carries tokens under names such as
  ``id_token_hint``.
- **By learned value**, everywhere: ``mask_secrets`` masks each value the session learned, as written and as escaped or
  encoded, in the URL, every header and query value, each JSON key and text, and any other body as one text, so an
  XML or plain text body is masked by learned value only. A form field whose decoded value holds one is masked whole.
  A JSON number is masked only when it is a learned value whole, never in part. JSON is judged on what it decodes to,
  a value a duplicate key replaces included, so a secret the server escapes its own way (``\\/``, ``\\u0026``) is
  found too.

Values are learned from what a request sends and a response returns under secret-looking keys (``sent_secrets``,
``received_secrets``: at least ``LEARNED_SECRET_MIN_LENGTH`` characters, not plain words, and each cookie), and from
what the test names secret: a secret-named ``${name}`` or extract (``named_texts``, and ``extracted_texts`` for a
response whose status the definition does not expect).
"""
import json
import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any, NamedTuple, Optional
from urllib.parse import parse_qsl, unquote_plus, urlsplit

import requests

from optics_framework.common import http_message
from optics_framework.common.logging_config import (
    MASK, SENSITIVE_PREFIX, is_secret_name, is_secret_value, mask_named, mask_secrets, names_a_secret, secret_name_words,
    secrets_in,
)

# For a value guessed from its key: a shorter one the server chooses, such as "true", would mask every later "true".
LEARNED_SECRET_MIN_LENGTH = 8
AUTH_SCHEMES = frozenset({"bearer", "basic", "token", "digest"})
# A word or phrase under a secret-looking key ("key": "environment") names a thing; a credential mixes in digits, symbols or case.
PLAIN_WORDS = re.compile(r"(?:[A-Z]?[a-z]+|[A-Z]+)(?:[ ._-](?:[A-Z]?[a-z]+|[A-Z]+))*")
_FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"
# A key named only by these, such as "key", often holds a word that names a thing.
_BROAD_NAME_WORDS = frozenset({"token", "key", "auth"})
# Headers that carry credentials under a name that names no secret.
_SECRET_HEADERS = frozenset({"cookie", "set-cookie"})
_RECORD_BREAKS = re.compile(r"([\x1e\r\n]+)")


def _form_fields(text: str) -> Iterator[tuple[str, str, str]]:
    """Each field of a form body as written: its name, its ``=`` (empty for a bare name) and its value."""
    return (field.partition("=") for field in text.split("&"))


def _form_view(body: Any, headers: Mapping[str, str]) -> Any:
    """A form body's fields, each value as written and decoded, since a report keeps the encoded text; any other body
    as it is."""
    if not isinstance(body, str) or http_message.media_type(http_message.header(headers, "content-type")) != _FORM_MEDIA_TYPE:
        return body
    fields: dict[str, list[str]] = {}
    for name, _, value in _form_fields(body):
        fields.setdefault(unquote_plus(name), []).extend({value, unquote_plus(value)})
    return fields


def scalar_text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def secret_texts(value: Any, secret: bool = False) -> set[str]:
    """Each value whose own key reads as a secret, unless it is plain words; a ``Bearer <token>`` also yields the token."""
    if isinstance(value, dict):
        return {text for key, item in value.items() for text in secret_texts(item, is_secret_name(str(key)))}
    if isinstance(value, list):
        return {text for item in value for text in secret_texts(item, secret)}
    text = scalar_text(value)
    if not secret or text is None:
        return set()
    scheme, _, credential = text.strip().partition(" ")
    # After a scheme, a value is a credential however it reads, all letters included.
    if scheme.lower() in AUTH_SCHEMES:
        return {text, credential.strip()} if credential.strip() else set()
    return set() if PLAIN_WORDS.fullmatch(text.strip()) else {text}


def _under_secret_keys(value: Any) -> list[Any]:
    """What the outermost secret-looking keys in ``value`` hold, at any depth, and each item of a list whose items name
    secrets, since such an item that names none is one whole."""
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in ([item] if is_secret_name(str(key)) else _under_secret_keys(item))]
    if isinstance(value, list):
        return list(value) if any(_under_secret_keys(item) for item in value) else []
    return []


def named_texts(value: Any) -> set[str]:
    """Every text and number in a value the test stores under a secret name.

    Each item of a list, as each match of an extract, is a value of its own. An object that names its secrets gives only
    what its secret-looking keys hold, so ``{"token": ..., "expires_in": 3600}`` leaves ``3600`` readable; one that names
    none, such as ``{"value": ...}``, is a secret whole. Inside an object, a list counts as a list of secrets when one of
    its items names one, and each of its items is then judged the same way.
    """
    if isinstance(value, list):
        return {text for item in value for text in named_texts(item)}
    keyed = _under_secret_keys(value)
    if keyed:
        return {text for item in keyed for text in named_texts(item)}
    if isinstance(value, dict):
        return {text for item in value.values() for text in named_texts(item)}
    text = scalar_text(value)
    return set() if text is None else {text}


def _texts_under_secret_keys(value: Any) -> set[str]:
    """What the secret-looking keys in ``value``, or in each of its items, hold, judged as ``named_texts`` judges them,
    and nothing of an object that names no secret."""
    if isinstance(value, list):
        return {text for item in value for text in _texts_under_secret_keys(item)}
    return {text for item in _under_secret_keys(value) for text in named_texts(item)}


def extracted_texts(matches: list[Any], accepted: bool) -> set[str]:
    """What a secret-named extract's ``matches`` hold that is to be masked: every text and number when the response has
    the status the definition expects (``accepted``). Any other status fails the step, and api_details.log is where its
    body is read, so a match that is an object or a list gives only what its secret-looking keys hold, while a text or
    a number the extract matches exactly is still masked."""
    if accepted:
        return named_texts(matches)
    return {text for match in matches for text in (named_texts if scalar_text(match) is not None else _texts_under_secret_keys)(match)}


def sent_secrets(headers: dict, body: Any) -> set[str]:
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
    """One API call as every report writes it, masked once."""

    url: str
    query: list[tuple[str, str]]
    request_headers: dict[str, str]
    request_body: str | None
    response_headers: dict[str, str]
    response_body: Any
    response_text: str


def mask_json(value: Any) -> Any:
    """``value``, as JSON holds it, with its secrets masked by the rules above; ``value`` itself when none is."""
    found = _secrets_shown(set(_key_names(value)), json.dumps(value, ensure_ascii=False, default=str))
    return value if found is None else _masked_tree(value, found)


def masked_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """``headers`` as a report writes them, by the rules above."""
    return {
        name: MASK if name.lower() in _SECRET_HEADERS else mask_named(name, mask_secrets(str(value)))
        for name, value in headers.items()
    }


def masked_request_body(headers: Mapping[str, str], payload: bytes | None, held: Any, is_json: bool) -> str | None:
    """The bytes a request sends, as a report writes them; ``held`` is their JSON when ``is_json``, else their text."""
    return None if payload is None else _masked_body(payload.decode("utf-8"), held, is_json, headers)[1]


def masked_call(
    url: str, headers: Mapping[str, str], payload: bytes | None, sent: tuple[Any, bool],
    response: requests.Response, received: tuple[Any, bool],
) -> MaskedCall:
    """The call as its reports write it. ``sent`` and ``received`` are what the request's and the response's bodies
    hold and whether that is JSON, as ``http_message.json_or_text`` gives them."""
    shown_url = mask_secrets(url)
    # From the masked URL, since decoding first turns a "+" in a secret into a space no learned form matches.
    query = [
        (mask_secrets(name), MASK if is_secret_name(name) else mask_secrets(value))
        for name, value in parse_qsl(urlsplit(shown_url).query, keep_blank_values=True)
    ]
    return MaskedCall(
        shown_url, query, masked_headers(headers), masked_request_body(headers, payload, *sent),
        masked_headers(response.headers), *_masked_body(response.text, *received, response.headers),
    )


def _masked_body(text: str, held: Any, is_json: bool, headers: Mapping[str, str]) -> tuple[Any, str]:
    """A body as a report writes it: what it holds and its text. ``held`` is its JSON when ``is_json``, else
    ``text``."""
    if is_json:
        return _masked_json(text, held)
    kind = http_message.media_type(http_message.header(headers, "content-type"))
    if kind == _FORM_MEDIA_TYPE:
        shown = "&".join(_masked_field(*field) for field in _form_fields(text))
    elif kind.partition("/")[2] in http_message.JSON_SEQUENCE_SUBTYPES:
        shown = _masked_records(text)
    else:
        shown = mask_secrets(text)
    return shown, shown


def _masked_records(text: str) -> str:
    """A body of one JSON text per line or record, each record masked as a body of its own."""
    # The split keeps each run of breaks, at an odd index.
    pieces = _RECORD_BREAKS.split(text)
    return "".join(
        piece if at % 2 else _masked_body(piece, *http_message.json_or_text(piece), {})[1] for at, piece in enumerate(pieces)
    )


def _masked_field(name: str, equals: str, value: str) -> str:
    """A form field as written, masked whole when its name makes it a secret or its decoded value holds one."""
    decoded = unquote_plus(value)
    hidden = bool(equals) and (names_a_secret(unquote_plus(name)) or mask_secrets(decoded) != decoded)
    return f"{mask_secrets(name)}{equals}{MASK if hidden else mask_secrets(value)}"


def _masked_json(text: str, held: Any) -> tuple[Any, str]:
    """JSON ``text``, which holds ``held``, as a report writes it: as it came when nothing in it is masked, and written
    anew from the masked JSON otherwise."""
    names: set[str] = set()
    # Text with no backslash holds no escape, so it is read as it is; any other is read as JSON writes it anew.
    escaped = "\\" in text

    # Each object as the list of its pairs, so a value a duplicate key replaces is judged too.
    def pairs(items: list[tuple[str, Any]]) -> list[tuple[str, Any]] | None:
        names.update(key for key, _ in items)
        return items if escaped else None

    try:
        decoded = json.loads(text, object_pairs_hook=pairs)
    except ValueError:
        # response.text guesses an encoding that response.json() may not have used: write the body from its JSON.
        masked = mask_json(held)
    else:
        found = _secrets_shown(names, json.dumps(decoded, ensure_ascii=False) if escaped else text)
        if found is None:
            return held, text
        masked = _masked_tree(held, found)
    return masked, json.dumps(masked, ensure_ascii=False)


def _key_names(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _key_names(item)
    elif isinstance(value, list):
        for item in value:
            yield from _key_names(item)


def _secrets_shown(names: set[str], seen: str) -> frozenset[str] | None:
    """The learned secrets JSON holds, given its key ``names`` and its text ``seen`` with no escape but JSON's own; None
    when nothing in it is masked."""
    if any(map(names_a_secret, names)) or SENSITIVE_PREFIX in seen or mask_secrets(seen) != seen:
        return secrets_in(seen)
    # JSON's escape adds one more to a secret a text holds escaped, which mask_secrets does not look for.
    return (secrets_in(seen) or None) if "\\" in seen else None


def _masked_tree(value: Any, found: frozenset[str]) -> Any:
    """A copy of JSON ``value`` with its keys and scalars masked by the rules above; ``found`` is every learned
    secret it holds."""
    shown: dict[str, str] = {}

    def text_of(text: str) -> str:
        if text not in shown:
            shown[text] = f"{SENSITIVE_PREFIX}{MASK}" if text.startswith(SENSITIVE_PREFIX) else mask_secrets(text, among=found)
        return shown[text]

    def masked(item: Any, name: str | None, whole: bool = False) -> Any:
        if isinstance(item, dict):
            # An object under a secret name whose own keys name no secret is a secret whole, as named_texts reads it.
            whole = whole or (names_a_secret(name) and not _under_secret_keys(item))
            return {text_of(str(key)): masked(child, str(key), whole) for key, child in item.items()}
        if isinstance(item, list):
            return [masked(child, name, whole) for child in item]
        return MASK if whole and scalar_text(item) is not None else _masked_scalar(name, item, text_of)

    return masked(value, None)


def _masked_scalar(name: str | None, value: Any, text_of: Callable[[str], str]) -> Any:
    text = scalar_text(value)
    if text is None:
        return value
    if names_a_secret(name) and not (secret_name_words(name) <= _BROAD_NAME_WORDS and PLAIN_WORDS.fullmatch(text.strip())):
        return MASK
    if isinstance(value, str):
        return text_of(value)
    return MASK if is_secret_value(text) else value
