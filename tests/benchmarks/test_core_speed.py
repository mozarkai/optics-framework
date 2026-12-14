from unittest.mock import MagicMock
import pytest
from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.runner.data_reader import CSVDataReader


@pytest.fixture
def sample_csv_project(tmp_path):
    """Creates a minimal CSV project directory for loader benchmarking."""
    (tmp_path / "elements.csv").write_text(
        "element_name,element_id\n"
        "email_field,//input[@id='email']\n"
        "email_field,Email\n"
        "sign_in_btn,//button[@type='submit']\n"
        "sign_in_btn,Sign In\n",
        encoding="utf-8",
    )
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\n"
        "LoginFlow,Enter Text,${email_field},ava@birch.shop\n"
        "LoginFlow,Press Element,${sign_in_btn},\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases.csv").write_text(
        "test_case,test_step\n"
        "SmokeAuth,LoginFlow\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.white_box
@pytest.mark.benchmark(group="config")
def test_bench_config_handler_init(benchmark):
    """Benchmark default ConfigHandler initialization overhead."""
    cfg = benchmark(ConfigHandler, Config())
    assert cfg.config is not None


@pytest.mark.white_box
@pytest.mark.benchmark(group="keywords")
def test_bench_action_keyword_lookup(benchmark):
    """Benchmark keyword method resolution on ActionKeyword."""
    ak = ActionKeyword(builder=MagicMock())
    fn = benchmark(getattr, ak, "press_element")
    assert fn.__name__ == "press_element"


@pytest.mark.white_box
@pytest.mark.benchmark(group="project-io")
def test_bench_csv_suite_parsing(benchmark, sample_csv_project):
    """Benchmark parsing test cases, modules, and elements via CSVDataReader."""
    reader = CSVDataReader()

    def parse_project():
        return (
            reader.read_test_cases(str(sample_csv_project / "test_cases.csv")),
            reader.read_modules(str(sample_csv_project / "modules.csv")),
            reader.read_elements(str(sample_csv_project / "elements.csv")),
        )

    test_cases, modules, elements = benchmark(parse_project)
    assert len(test_cases) == 1
    assert len(modules) == 1
    assert len(elements) == 2
