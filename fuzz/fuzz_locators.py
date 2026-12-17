"""Fuzz target for the locator helpers every keyword runs on an element string.

An element string comes straight from a test file, so classifying or rewriting it must return a value or raise an
`OpticsError`; anything else is a finding.
"""

import contextlib
import sys

try:
    import atheris

    _instrument = atheris.instrument_imports
except ImportError:  # the pytest smoke test runs this file without atheris
    atheris = None
    _instrument = contextlib.nullcontext

with _instrument():
    from optics_framework.common.error import OpticsError
    from optics_framework.common.utils import (
        determine_element_type,
        parse_text_only_prefix,
        resolve_locator,
    )

_ELEMENT_TYPES = {"Text", "XPath", "CSS", "Image", "Class"}


def fuzz_one(data: bytes) -> None:
    """Classify, strip and resolve an arbitrary element string, and check the results hold together."""
    element = data.decode("utf-8", errors="replace")
    stripped, text_only = parse_text_only_prefix(element)
    if not (isinstance(stripped, str) and isinstance(text_only, bool)):
        raise AssertionError("parse_text_only_prefix must return (str, bool)")
    if determine_element_type(element) not in _ELEMENT_TYPES:
        raise AssertionError("determine_element_type returned an unknown element type")
    with contextlib.suppress(OpticsError):
        if not isinstance(resolve_locator(element), str):
            raise AssertionError("resolve_locator must return a str")


def main() -> None:
    atheris.Setup(sys.argv, fuzz_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
