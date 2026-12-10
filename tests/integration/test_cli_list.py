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
    assert lines[2].split() == ["param_2", "timeout_str", "=", "30"]
    assert "Asserts the presence of elements" in result.stdout


def test_one_keyword_leaks_no_raw_sphinx_markup(optics_list):
    result = optics_list("Assert Visibility")
    assert result.returncode == 0
    for marker in (":param", ":return", ":returns", ":raises", ":rtype", ":meth:`"):
        assert marker not in result.stdout
    assert "elements: Elements separated by" in result.stdout
    assert "Returns: True if the rule is satisfied, False otherwise." in result.stdout
    assert "from assert_presence, which reports found even for elements" in result.stdout  # :meth:`assert_presence`
