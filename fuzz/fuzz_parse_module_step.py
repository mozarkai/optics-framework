"""Fuzz target: split a YAML module step into a keyword and its params."""

import sys

import atheris

with atheris.instrument_imports():
    from optics_framework.common.runner.data_reader import parse_module_step


def test_one_input(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    step = fdp.ConsumeUnicodeNoSurrogates(256)
    names = {
        fdp.ConsumeUnicodeNoSurrogates(16) for _ in range(fdp.ConsumeIntInRange(0, 3))
    }
    keyword, params = parse_module_step(step, names)
    assert isinstance(keyword, str)  # nosec B101 - the assert is the fuzz oracle: a wrong type is the crash we want
    assert isinstance(params, list)  # nosec B101 - the assert is the fuzz oracle: a wrong type is the crash we want


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
