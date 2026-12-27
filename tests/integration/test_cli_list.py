"""optics list: the keywords a suite can call, and one keyword's parameters in CSV column order."""
import pytest

pytestmark = pytest.mark.black_box


@pytest.fixture
def optics_list(cli):
    return lambda *args: cli("list", *args)


def test_one_keyword_shows_its_parameters_in_column_order(optics_list):
    result = optics_list("Assert Presence")
    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[0] == "Assert Presence"
    assert lines[1].split() == ["param_1", "elements"]
    assert lines[2].split() == ["param_2", "timeout", "=", "30"]
    assert "Asserts the presence of elements" in result.stdout


def test_a_keyword_that_gives_a_value_back_names_the_column_that_keeps_it(optics_list):
    lines = optics_list("Get Text").stdout.splitlines()
    assert "  store_as=<name>" in lines
    assert lines.index("  store_as=<name>") > lines.index("  param_1  element")


def test_a_keyword_that_gives_nothing_back_does_not_name_that_column(optics_list):
    assert "store_as" not in optics_list("Enter Text").stdout
