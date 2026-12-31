import logging
from types import SimpleNamespace

from optics_framework.common import logging_config
from optics_framework.common.logging_config import initialize_handlers, preserved_logging_state
from optics_framework.helper import execute


def _config(tmp_path, *, level: str, file_log: bool) -> SimpleNamespace:
    return SimpleNamespace(
        log_level=level,
        file_log=file_log,
        log_path=None,
        execution_output_path=str(tmp_path / "run"),
    )


def _state():
    manager = logging_config.logging_manager
    return (
        list(manager.internal_logger.handlers),
        manager.internal_logger.level,
        list(manager.execution_logger.handlers),
        manager.execution_logger.level,
        manager.internal_console_handler.level,
    )


def test_preserved_logging_state_restores_levels_and_handlers(tmp_path):
    before = _state()

    with preserved_logging_state():
        initialize_handlers(_config(tmp_path, level="DEBUG", file_log=True))
        manager = logging_config.logging_manager
        assert manager.internal_logger.level == logging.DEBUG
        assert manager.execution_logger.level == logging.DEBUG
        assert len(manager.internal_logger.handlers) > len(before[0])
        assert len(manager.execution_logger.handlers) > len(before[2])

    assert _state() == before


def test_preserved_logging_state_restores_after_an_exception(tmp_path):
    before = _state()

    try:
        with preserved_logging_state():
            initialize_handlers(_config(tmp_path, level="ERROR", file_log=True))
            raise RuntimeError("the job failed")
    except RuntimeError:
        pass

    assert _state() == before


def test_dry_run_project_restores_the_process_logging(tmp_path, monkeypatch):
    before = _state()
    manager = logging_config.logging_manager

    class _ReconfiguringRunner:
        def __init__(self, args):
            self.args = args

        async def execute(self):
            initialize_handlers(_config(tmp_path, level="DEBUG", file_log=True))
            return {}

    monkeypatch.setattr(execute, "DryRunRunner", _ReconfiguringRunner)

    assert execute.dry_run_project(SimpleNamespace()) is True
    assert manager.internal_logger.level == before[1]
    assert _state() == before
