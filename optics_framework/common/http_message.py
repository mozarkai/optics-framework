"""How an HTTP message's headers and body read: one reading for every caller that builds, records or checks one."""
import json
from collections.abc import Mapping
from typing import Any

# Subtypes that hold several JSON texts, one per line or record, so the body as a whole is not one JSON text.
JSON_SEQUENCE_SUBTYPES = frozenset({"x-ndjson", "ndjson", "jsonl", "json-seq"})


def header(headers: Mapping[str, str], name: str) -> str:
    """The value of the header ``name``, whatever the case either is written in; empty when it is absent."""
    return next((value for key, value in headers.items() if key.lower() == name.lower()), "")


def media_type(content_type: str) -> str:
    """A Content-Type's type/subtype in lower case without its parameters; empty when it is blank."""
    return content_type.partition(";")[0].strip().lower()


def json_or_text(text: str) -> tuple[Any, bool]:
    """What ``text`` holds and whether it is JSON: its JSON when it is, else the text."""
    try:
        return json.loads(text), True
    except ValueError:
        return text, False
