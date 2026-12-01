"""Fuzz target for the locator helpers every keyword runs on an element string.

An element string comes straight from a test file, so classifying or rewriting it must never raise.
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
    from optics_framework.common.utils import determine_element_type, parse_text_only_prefix, resolve_locator

_ELEMENT_TYPES = {"Text", "XPath", "CSS", "Image", "Class"}


def fuzz_one(data: bytes) -> None:
    """Classify, strip and resolve an arbitrary element string, and check the results hold together."""
    element = data.decode("utf-8", errors="replace")
    stripped, text_only = parse_text_only_prefix(element)
    assert isinstance(stripped, str) and isinstance(text_only, bool)
    assert determine_element_type(element) in _ELEMENT_TYPES
    assert isinstance(resolve_locator(element), str)


def main() -> None:
    atheris.Setup(sys.argv, fuzz_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
