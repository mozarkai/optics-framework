"""optics list: the keywords a suite can call, and one keyword's parameters in CSV column order."""
import pytest

pytestmark = pytest.mark.black_box


@pytest.fixture
def optics_list(cli):
    return lambda *args: cli("list", *args)


def test_lists_keywords_as_a_suite_writes_them(optics_list):
    names = [line.split("(")[0] for line in optics_list().stdout.splitlines()]
    assert {"Press Element", "Assert Presence", "Run Loop"} <= set(names)
    assert names == sorted(names)


def test_each_listed_keyword_carries_its_columns(optics_list):
    lines = optics_list().stdout.splitlines()
    assert "Assert Text(element, expected, timeout=10, event_name=None)" in lines
    assert "Run Loop(target, args...)" in lines


def test_a_keyword_with_more_columns_than_fit_says_there_are_more(optics_list):
    line = next(li for li in optics_list().stdout.splitlines() if li.startswith("Press Element("))
    assert line.endswith(", ...)")
    assert "element, repeat=1" in line


@pytest.mark.parametrize("name", [
    pytest.param("Assert Presence", id="its name"),
    pytest.param("assert presence", id="its name in lower case"),
    pytest.param("assert_presence", id="its method name"),
])
def test_one_keyword_shows_its_parameters_in_column_order(optics_list, name):
    result = optics_list(name)
    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[0] == "Assert Presence"
    assert lines[1].split() == ["param_1", "elements"]
    assert lines[2].split() == ["param_2", "timeout_str", "=", "30"]
    assert "Asserts the presence of elements" in result.stdout


@pytest.mark.parametrize("name, first", [
    pytest.param("Run Loop", 2, id="Run Loop"), pytest.param("Condition", 1, id="Condition"),
])
def test_a_keyword_that_takes_any_number_of_columns_says_so(optics_list, name, first):
    lines = optics_list(name).stdout.splitlines()
    assert lines[first].split() == [f"param_{first}...", "args..."]


def test_a_keyword_that_gives_a_value_back_names_the_column_that_keeps_it(optics_list):
    lines = optics_list("Get Text").stdout.splitlines()
    assert "  store_as=<name>" in lines
    assert lines.index("  store_as=<name>") > lines.index("  param_1  element")


def test_a_keyword_that_gives_nothing_back_does_not_name_that_column(optics_list):
    assert "store_as" not in optics_list("Enter Text").stdout
