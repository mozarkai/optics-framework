"""Which values of an HTTP exchange are credentials: one set of rules for every caller that reads a request or a response."""
import re
from collections.abc import Mapping
from typing import Any, Optional
from urllib.parse import unquote_plus

import requests

from optics_framework.common import http_message
from optics_framework.common.logging_config import describes_a_secret, is_secret_name, names_a_secret

# For a value guessed from its key: a shorter one the server chooses, such as "true", would mask every later "true".
LEARNED_SECRET_MIN_LENGTH = 8
FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"
AUTH_SCHEMES = frozenset({"bearer", "basic", "token", "digest"})
_WORD_SEPARATOR = re.compile(r"[ ._-]")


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


def _form_view(body: Any, headers: Mapping[str, str]) -> Any:
    """A form body's fields, each value as sent and decoded, since the body keeps the encoded text; any other body as it is."""
    if not isinstance(body, str) or http_message.media_type(http_message.header(headers, "content-type")) != FORM_MEDIA_TYPE:
        return body
    fields: dict[str, list[str]] = {}
    for name, _, value in (pair.partition("=") for pair in body.split("&")):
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
