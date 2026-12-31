"""Which values of an HTTP exchange are credentials: one set of rules for every caller that reads a request or a response."""
import re
from collections.abc import Mapping
from typing import Any, Optional
from urllib.parse import unquote_plus

import requests

from optics_framework.common.logging_config import describes_a_secret, is_secret_name, names_a_secret, secret_word

# For a value guessed from its key: a shorter one the server chooses, such as "true", would mask every later "true".
LEARNED_SECRET_MIN_LENGTH = 8
FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"
AUTH_SCHEMES = frozenset({"bearer", "basic", "token", "digest"})
_WORD_SEPARATOR = re.compile(r"[ ._-]")
# These name only a credential, so what they hold is one even as plain words ("secret_sauce", a passphrase); "key" or
# "token" may also name a thing ("key": "environment").
_CREDENTIAL_WORDS = frozenset({"pass", "password", "passwd", "passcode", "passphrase", "pwd", "secret", "credential"})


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
    """Each value whose own key names a secret, unless it is plain words under a key that may also name a thing (``key``,
    ``token``); a ``Bearer <token>`` under any secret-looking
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
    credential = secret_word(key) in _CREDENTIAL_WORDS or not _plain_words(text.strip())
    return {text} if names_a_secret(key) and credential else set()


def named_texts(value: Any) -> set[str]:
    """Every text and number in a value the test stores under a secret name.

    Each item of a list, as each match of an extract, is a value of its own. An object that names its secrets gives only
    what its keys that name a secret hold, so ``{"token": ..., "expires_in": 3600}`` leaves ``3600`` readable; one that names
    none, such as ``{"value": ..., "token_type": "Bearer"}``, is a secret whole but for what its keys that describe a
    secret hold. Inside an object, a list counts as a list of secrets when one of its items names one, and each of its
    items is then judged the same way.
    """
    return _named_texts(value)[0]


def _named_texts(value: Any) -> tuple[set[str], set[str], bool]:
    """What ``named_texts`` gives for ``value``, the part of it that keys naming a secret hold, at any depth, and whether
    ``value`` has such a key. One pass gives all three, since asking a child for each apart doubles the work at every level.

    A key that describes a secret (``token_type``, ``key_expires_in``) names none; ``value`` beside a key that holds one
    (``{"value": ..., "passphrase": ...}``) does. Each item of a list whose items name secrets counts as held by such a key,
    since an item that names none is one whole.
    """
    if isinstance(value, list):
        texts, names_one = set(), False
        for item in value:
            whole, _, names = _named_texts(item)
            texts |= whole
            names_one = names_one or names
        return texts, texts if names_one else set(), names_one
    if not isinstance(value, dict):
        text = scalar_text(value)
        return set() if text is None else {text}, set(), False
    children = {str(key): _named_texts(item) for key, item in value.items()}
    # A passphrase opens another secret, whose own key may not say so ("recovery_code"), so it narrows nothing.
    named = {key for key in children if names_a_secret(key) and secret_word(key) != "passphrase"}
    if any(children[key][0] for key in named):
        named |= {key for key in children if key.lower() == "value"}
    held = {text for key, (whole, under, _) in children.items() for text in (whole if key in named else under)}
    names_one = bool(named) or any(names for _, _, names in children.values())
    # Keys that name a secret but hold no text ({"refresh_token": null}) name none, so the object stays a secret whole.
    texts = held or {text for key, (whole, _, _) in children.items() if not describes_a_secret(key) for text in whole}
    return texts, held, names_one


def _form_view(body: Any, content_type: str) -> Any:
    """A form body's fields, each value as sent and decoded, since the body keeps the encoded text; any other body as it is."""
    if not isinstance(body, str) or content_type.split(";", 1)[0].strip().lower() != FORM_MEDIA_TYPE:
        return body
    fields: dict[str, list[str]] = {}
    for name, _, value in (pair.partition("=") for pair in body.split("&")):
        fields.setdefault(unquote_plus(name), []).extend({value, unquote_plus(value)})
    return fields


def sent_secrets(headers: Mapping[str, str], body: Any) -> set[str]:
    """What a request sends under a secret-looking key, and its cookies; ``body`` is what the request's body holds."""
    content_type = next((value for name, value in headers.items() if name.lower() == "content-type"), "")
    found = {*secret_texts(headers), *secret_texts(_form_view(body, content_type))}
    for name, value in headers.items():
        if name.lower() == "cookie":
            for pair in str(value).split(";"):
                found |= cookie_value(pair)
    return found


def cookie_value(pair: str) -> set[str]:
    """A cookie's value as sent, and without the quotes RFC 6265 allows."""
    value = pair.partition("=")[2].strip()
    return {value, value.strip('"')}


def received_secrets(response: requests.Response, body: Any) -> set[str]:
    """What a response holds under a secret-looking key, and each cookie it sets; ``body`` is the response's JSON or text."""
    found = {*secret_texts(dict(response.headers)), *secret_texts(_form_view(body, response.headers.get("Content-Type", "")))}
    # The raw headers, since the cookie jar drops a cookie it refuses while its header still reaches the logs.
    for answer in (*getattr(response, "history", ()), response):
        raw = getattr(getattr(answer, "raw", None), "headers", None)
        set_cookies = raw.getlist("Set-Cookie") if hasattr(raw, "getlist") else [answer.headers.get("Set-Cookie", "")]
        # A folded line holds several cookies; an Expires date's comma yields a piece with no value.
        for piece in (piece for header in set_cookies for piece in header.split(",")):
            found |= cookie_value(piece.split(";", 1)[0])
    return found
