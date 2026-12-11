"""Project commands reject ambiguous CSV columns before consuming any rows."""
import pytest

pytestmark = pytest.mark.black_box


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("COLUMNS", "160")
    (tmp_path / "test_cases.csv").write_text("Test_CASE, test_STEP\nSmoke,Check\n")
    (tmp_path / "modules.csv").write_text(
        "Module_Name,module_STEP,Param_1, param_2\nCheck,Evaluate,${result},2 + 2\n"
    )
    return tmp_path


@pytest.mark.parametrize("command", ["execute", "dry_run"])
def test_duplicate_module_param_header_stops_project(command, project, cli):
    (project / "modules.csv").write_text(
        'module_name,module_step,param_1," Param_2 ",PARAM_2\n'
        'Check,Evaluate,${result},1 / 0,2 + 2\n'
    )

    result = cli(command, str(project))

    assert result.returncode != 0
    assert "E0503" in result.stderr
    assert "modules.csv" in result.stderr
    assert "param_2" in result.stderr
    assert "columns 4 and 5" in result.stderr
    assert not (project / "execution_output" / "junit_output.xml").exists()


@pytest.mark.parametrize(
    ("name", "header", "column"),
    [
        ("test_cases.csv", "test_case,test_step,Test_Step", "test_step"),
        ("elements.csv", "element_name,element_id,Element_ID", "element_id"),
        ("error_definitions.csv", "error_code,match_string,MATCH_STRING", "match_string"),
    ],
)
def test_duplicate_headers_stop_even_an_empty_project_table(name, header, column, project, cli):
    (project / name).write_text(header + "\n")

    result = cli("dry_run", str(project))

    assert result.returncode != 0
    assert "E0503" in result.stderr
    assert name in result.stderr
    assert column in result.stderr


@pytest.mark.parametrize("command", ["execute", "dry_run"])
def test_mixed_case_project_headers_and_unrelated_csv_still_work(command, project, cli):
    (project / "catalog.csv").write_text("label,price,price\nmilk,2,3\n")

    result = cli(command, str(project))

    assert result.returncode == 0, result.stderr
