"""Fuzz target for the expression evaluator that Evaluate, Condition, JSONPath assertions and Read Data filters share.

Any expression a test author (or a remote caller of `optics serve`) writes lands here, so the only
acceptable outcomes are a value or an `OpticsError`. Any other exception, a hang or a crash is a finding.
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
    import pandas as pd

    from optics_framework.common.error import OpticsError
    from optics_framework.common.expression import (
        check_condition,
        evaluate,
        filter_rows,
    )

_NAMES = {"x": 3, "name": "optics", "items": [1, 2, 3], "flag": True}
_FUNCTIONS = {"len": len, "str": str, "int": int, "float": float}
_FRAME = pd.DataFrame(
    {
        "status": ["active", "idle", "active"],
        "count": [1, 2, 3],
        "my col": [0.5, 1.5, 2.5],
    }
)


def fuzz_one(data: bytes) -> None:
    """Feed `data` to each entry point of the evaluator; an `OpticsError` is the documented way to refuse it."""
    text = data.decode("utf-8", errors="replace")
    for call in (
        lambda: evaluate(text, _NAMES, _FUNCTIONS),
        lambda: check_condition(text, _NAMES["items"]),
        lambda: filter_rows(_FRAME, text),
    ):
        with contextlib.suppress(OpticsError):
            call()


def main() -> None:
    atheris.Setup(sys.argv, fuzz_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
