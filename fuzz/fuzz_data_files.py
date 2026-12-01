"""Fuzz target for the readers that turn a project's CSV files into test cases, modules and elements."""

import contextlib
import os
import sys
import tempfile

try:
    import atheris

    _instrument = atheris.instrument_imports
except ImportError:  # the pytest smoke test runs this file without atheris
    atheris = None
    _instrument = contextlib.nullcontext

with _instrument():
    from optics_framework.common.error import OpticsError
    from optics_framework.common.runner.data_reader import (
        CSVDataReader,
        csv_rows,
        parse_module_step,
    )


def _read_all(reader, path: str) -> None:
    for read in (reader.read_test_cases, reader.read_modules, reader.read_elements):
        with contextlib.suppress(OpticsError):
            read(path)


def fuzz_one(data: bytes) -> None:
    """Read `data` as a step, as CSV text and as a CSV file; an `OpticsError` is a refusal, not a bug."""
    text = data.decode("utf-8", errors="replace")
    parse_module_step(text)
    with contextlib.suppress(OpticsError):
        csv_rows(text.splitlines())
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "case.csv")
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        _read_all(CSVDataReader(), path)


def main() -> None:
    atheris.Setup(sys.argv, fuzz_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
