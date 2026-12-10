"""Regression coverage for numeric environment settings."""

import pytest

from optics_framework.common.utils import env_number


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 7.0),
        ("", 7.0),
        ("invalid", 7.0),
        ("NaN", 7.0),
        ("inf", 7.0),
        ("-inf", 7.0),
        ("1e999", 7.0),
        ("-2.5", 0.0),
        ("0", 0.0),
        ("2.5", 2.5),
    ],
)
def test_env_number_returns_finite_setting_or_default(monkeypatch, raw, expected):
    name = "OPTICS_TEST_NUMBER"
    if raw is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, raw)

    assert env_number(name, 7.0) == expected
