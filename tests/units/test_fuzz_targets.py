"""Run each fuzz target on a few fixed inputs so the targets stay importable and green in CI."""

import importlib.util
import pathlib
from unittest import mock

import pytest

FUZZ_DIR = pathlib.Path(__file__).resolve().parents[2] / "fuzz"
SEEDS = [
    b"",
    b"a",
    b"//div[@id='x']",
    b"text:Login",
    b"a,b\n1,2\n",
    b"\x00\xff\xfe",
    b"${x} + 1",
    b"\n" * 20,
]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, FUZZ_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "target", ["fuzz_expression", "fuzz_locators", "fuzz_data_files"]
)
@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_target_accepts_seed(target, seed):
    assert _load(target).fuzz_one(seed) is None


def test_locator_target_flags_a_broken_invariant():
    module = _load("fuzz_locators")
    with mock.patch.object(module, "determine_element_type", return_value="Bogus"):
        with pytest.raises(AssertionError, match="unknown element type"):
            module.fuzz_one(b"//div")
