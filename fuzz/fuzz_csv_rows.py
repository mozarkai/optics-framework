"""Fuzz target: read CSV text into rows keyed by lower-cased headers."""

import csv
import sys

import atheris

with atheris.instrument_imports():
    from optics_framework.common.runner.data_reader import csv_rows


def test_one_input(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    text = fdp.ConsumeUnicodeNoSurrogates(1024)
    try:
        rows = csv_rows(text.splitlines())
    except csv.Error:
        # Malformed CSV (e.g. a NUL byte) is rejected with csv.Error. That is expected.
        return
    for row in rows:
        assert isinstance(row, dict)  # nosec B101 - the assert is the fuzz oracle: a wrong row type is the crash we want


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
