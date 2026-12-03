"""optics execute and dry_run: --runner names a suite runner, and anything else is refused before a run starts."""
import pytest

pytestmark = pytest.mark.black_box


@pytest.mark.parametrize("command", ["execute", "dry_run"])
def test_the_internal_keyword_runner_is_refused_with_the_runners_a_suite_can_use(cli, tmp_path, command):
    result = cli(command, str(tmp_path), "--runner", "keyword_runner")

    assert result.returncode == 2
    assert "invalid choice: 'keyword_runner'" in result.stderr
    assert "test_runner" in result.stderr
    assert "pytest" in result.stderr
    assert not (tmp_path / "execution_output").exists()
