import pytest

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError


@pytest.fixture(autouse=True)
def isolate_logging(monkeypatch):
    monkeypatch.setattr(
        "optics_framework.common.config_handler.initialize_handlers",
        lambda config: None,
    )


def test_creates_custom_execution_output_path(tmp_path):
    output_path = tmp_path / "results" / "run-42"
    config = Config(execution_output_path=str(output_path))

    assert not output_path.exists()

    ConfigHandler(config)

    assert output_path.is_dir()


def test_preserves_existing_output_directory(tmp_path):
    output_path = tmp_path / "results"
    output_path.mkdir()

    config = Config(execution_output_path=str(output_path))

    ConfigHandler(config)
    ConfigHandler(config)

    assert output_path.is_dir()



@pytest.mark.parametrize("use_project_path", [True, False])
def test_creates_default_output_path(
    tmp_path, monkeypatch, use_project_path
):
    monkeypatch.chdir(tmp_path)

    project_path = tmp_path / "project"
    config = Config(
        project_path=str(project_path) if use_project_path else None
    )

    ConfigHandler(config)

    expected = (
        project_path if use_project_path else tmp_path
    ) / "execution_output"

    assert expected.is_dir()
    assert config.execution_output_path == str(expected)


def test_rejects_output_path_that_is_a_file(tmp_path):
    output_path = tmp_path / "results"
    output_path.write_text("existing file")

    config = Config(execution_output_path=str(output_path))

    with pytest.raises(OpticsError) as error:
        ConfigHandler(config)

    assert error.value.code == Code.E0503
    assert str(output_path) in error.value.message
    assert isinstance(error.value.__cause__, OSError)
    assert output_path.read_text() == "existing file"


def test_reports_directory_creation_failure(tmp_path, monkeypatch):
    output_path = tmp_path / "results"
    config = Config(execution_output_path=str(output_path))

    def deny_creation(*args, **kwargs):
        raise PermissionError("Access denied")

    with monkeypatch.context() as patch:
        patch.setattr(
            "optics_framework.common.config_handler.os.makedirs",
            deny_creation,
        )

        with pytest.raises(OpticsError) as error:
            ConfigHandler(config)

    assert error.value.code == Code.E0503
    assert str(output_path) in error.value.message
    assert isinstance(error.value.__cause__, PermissionError)
