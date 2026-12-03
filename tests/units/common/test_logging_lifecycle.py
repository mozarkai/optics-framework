import asyncio
import contextvars
import logging
from logging.handlers import RotatingFileHandler
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.logging_config import (
    LogCaptureBuffer,
    LoggerContext,
    execution_logger,
    get_current_session_id,
    initialize_handlers,
    internal_logger,
    logging_manager,
    session_logging_context,
    shutdown_logging,
)
from optics_framework.common.session_manager import SessionManager


@pytest.fixture(autouse=True)
def _clean_logging_state():
    """Ensure each test starts and ends with clean file handlers and root logger state."""
    root_disabled = logging.getLogger().disabled
    logging_manager.cleanup_all_file_handlers()
    yield
    logging_manager.cleanup_all_file_handlers()
    logging.getLogger().disabled = root_disabled


def _file_handlers(logger: logging.Logger) -> list[RotatingFileHandler]:
    return [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]


def test_sequential_session_isolation_removes_and_closes_handlers(tmp_path):
    dir_a = tmp_path / "session_a"
    dir_b = tmp_path / "session_b"
    manager = SessionManager()

    sid_a = manager.create_session(
        Config(file_log=True, execution_output_path=str(dir_a), log_level="INFO"),
        None, None, None, None,
    )
    a_handlers = _file_handlers(internal_logger) + _file_handlers(execution_logger)
    assert len(a_handlers) == 2

    with session_logging_context(sid_a):
        internal_logger.info("SEQ_A_INTERNAL")
        execution_logger.info("SEQ_A_EXECUTION")

    manager.terminate_session(sid_a)
    assert _file_handlers(internal_logger) == []
    assert _file_handlers(execution_logger) == []
    assert all(h.stream is None for h in a_handlers)

    sid_b = manager.create_session(
        Config(file_log=True, execution_output_path=str(dir_b), log_level="INFO"),
        None, None, None, None,
    )
    with session_logging_context(sid_b):
        internal_logger.info("SEQ_B_INTERNAL")
        execution_logger.info("SEQ_B_EXECUTION")
    manager.terminate_session(sid_b)

    a_internal = (dir_a / "internal_logs.log").read_text(encoding="utf-8")
    a_execution = (dir_a / "execution_logs.log").read_text(encoding="utf-8")
    b_internal = (dir_b / "internal_logs.log").read_text(encoding="utf-8")
    b_execution = (dir_b / "execution_logs.log").read_text(encoding="utf-8")

    assert "SEQ_A_INTERNAL" in a_internal
    assert "SEQ_B_INTERNAL" not in a_internal
    assert "SEQ_A_EXECUTION" in a_execution
    assert "SEQ_B_EXECUTION" not in a_execution
    assert "SEQ_B_INTERNAL" in b_internal
    assert "SEQ_A_INTERNAL" not in b_internal
    assert "SEQ_B_EXECUTION" in b_execution
    assert "SEQ_A_EXECUTION" not in b_execution


def test_repeated_initialization_is_idempotent_for_relative_and_absolute_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    for _ in range(3):
        initialize_handlers(Config(file_log=True, execution_output_path="rel_logs", log_level="INFO"))

    assert len(_file_handlers(internal_logger)) == 1
    assert len(_file_handlers(execution_logger)) == 1
    internal_logger.info("REL_SINGLE_RECORD")
    execution_logger.info("REL_SINGLE_EXEC")
    assert (tmp_path / "rel_logs" / "internal_logs.log").read_text(encoding="utf-8").count("REL_SINGLE_RECORD") == 1
    assert (tmp_path / "rel_logs" / "execution_logs.log").read_text(encoding="utf-8").count("REL_SINGLE_EXEC") == 1

    logging_manager.cleanup_all_file_handlers()

    abs_dir = tmp_path / "abs_logs"
    for _ in range(3):
        initialize_handlers(Config(file_log=True, execution_output_path=str(abs_dir), log_level="INFO"))

    assert len(_file_handlers(internal_logger)) == 1
    assert len(_file_handlers(execution_logger)) == 1
    internal_logger.info("ABS_SINGLE_RECORD")
    assert (abs_dir / "internal_logs.log").read_text(encoding="utf-8").count("ABS_SINGLE_RECORD") == 1


def test_concurrent_sessions_isolate_files_levels_and_capture_buffers(tmp_path):
    dir_debug = tmp_path / "debug_session"
    dir_warn = tmp_path / "warn_session"
    manager = SessionManager()

    sid_debug = manager.create_session(
        Config(file_log=True, execution_output_path=str(dir_debug), log_level="DEBUG"),
        None, None, None, None,
    )
    sid_warn = manager.create_session(
        Config(file_log=True, execution_output_path=str(dir_warn), log_level="WARNING"),
        None, None, None, None,
    )

    barrier = threading.Barrier(2)
    captures: dict[str, list[str]] = {}
    errors: list[BaseException] = []

    def run_session(sid: str, tag: str) -> None:
        try:
            with session_logging_context(sid):
                buf = LogCaptureBuffer()
                execution_logger.addHandler(buf)
                try:
                    barrier.wait(timeout=5)
                    internal_logger.debug(f"{tag}_DEBUG")
                    internal_logger.info(f"{tag}_INFO")
                    internal_logger.warning(f"{tag}_WARN")
                    execution_logger.debug(f"{tag}_EXEC_DEBUG")
                    execution_logger.warning(f"{tag}_EXEC_WARN")
                    barrier.wait(timeout=5)
                    captures[sid] = [r.getMessage() for r in buf.get_records()]
                finally:
                    execution_logger.removeHandler(buf)
        except BaseException as exc:  # pragma: no cover - defensive
            errors.append(exc)

    t1 = threading.Thread(target=run_session, args=(sid_debug, "DBG"))
    t2 = threading.Thread(target=run_session, args=(sid_warn, "WRN"))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    manager.terminate_session(sid_debug)
    manager.terminate_session(sid_warn)

    assert errors == []

    dbg_internal = (dir_debug / "internal_logs.log").read_text(encoding="utf-8")
    wrn_internal = (dir_warn / "internal_logs.log").read_text(encoding="utf-8")

    assert "DBG_DEBUG" in dbg_internal
    assert "DBG_INFO" in dbg_internal
    assert "DBG_WARN" in dbg_internal
    assert "WRN_" not in dbg_internal

    assert "WRN_WARN" in wrn_internal
    assert "WRN_DEBUG" not in wrn_internal
    assert "WRN_INFO" not in wrn_internal
    assert "DBG_" not in wrn_internal

    assert all(msg.startswith("DBG_") for msg in captures[sid_debug])
    assert all(msg.startswith("WRN_") for msg in captures[sid_warn])


def test_logger_context_propagates_across_asyncio_to_thread_and_thread_pool():
    assert get_current_session_id() is None

    async def _run():
        with LoggerContext("async-sid"):
            assert get_current_session_id() == "async-sid"
            from_thread = await asyncio.to_thread(get_current_session_id)
            with ThreadPoolExecutor(max_workers=1) as pool:
                from_pool = pool.submit(contextvars.copy_context().run, get_current_session_id).result()
            return from_thread, from_pool

    from_thread, from_pool = asyncio.run(_run())
    assert from_thread == "async-sid"
    assert from_pool == "async-sid"
    assert get_current_session_id() is None


def test_exception_teardown_removes_remote_caller_temp_dir_and_closes_handlers():
    manager = SessionManager()
    sid = manager.create_session(
        Config(file_log=True, remote_caller=True, log_level="INFO"),
        None, None, None, None,
    )
    session = manager.get_session(sid)
    assert session is not None
    session_dir = session._session_dir
    owned_handlers = _file_handlers(internal_logger) + _file_handlers(execution_logger)
    assert len(owned_handlers) == 2

    try:
        with session_logging_context(sid):
            internal_logger.info("BEFORE_FAILURE")
            raise RuntimeError("simulated execution failure")
    except RuntimeError:
        pass
    finally:
        manager.terminate_session(sid)

    assert _file_handlers(internal_logger) == []
    assert _file_handlers(execution_logger) == []
    assert all(h.stream is None for h in owned_handlers)
    assert not (session_dir and __import__("os").path.exists(session_dir))


def test_windows_file_cleanup_allows_immediate_rename_and_delete_and_idempotent_shutdown(tmp_path):
    out_dir = tmp_path / "win_cleanup"
    manager = SessionManager()
    sid = manager.create_session(
        Config(file_log=True, execution_output_path=str(out_dir), log_level="INFO"),
        None, None, None, None,
    )
    with session_logging_context(sid):
        internal_logger.info("WIN_INTERNAL")
        execution_logger.info("WIN_EXECUTION")
    manager.terminate_session(sid)

    internal_file = out_dir / "internal_logs.log"
    execution_file = out_dir / "execution_logs.log"
    renamed_internal = out_dir / "internal_renamed.log"
    renamed_execution = out_dir / "execution_renamed.log"

    internal_file.rename(renamed_internal)
    execution_file.rename(renamed_execution)
    renamed_internal.unlink()
    renamed_execution.unlink()
    shutil.rmtree(out_dir)
    assert not out_dir.exists()

    # shutdown_logging must also close any unscoped handlers and be safe to call repeatedly.
    unscoped_dir = tmp_path / "unscoped"
    initialize_handlers(Config(file_log=True, execution_output_path=str(unscoped_dir), log_level="INFO"))
    assert len(_file_handlers(internal_logger)) == 1
    shutdown_logging()
    shutdown_logging()
    assert _file_handlers(internal_logger) == []
    assert _file_handlers(execution_logger) == []
    shutil.rmtree(unscoped_dir)


def test_adopting_unscoped_handlers_clears_stale_unscoped_level(tmp_path):
    out_dir = tmp_path / "adopted_logs"
    initialize_handlers(Config(file_log=True, execution_output_path=str(out_dir), log_level="DEBUG"))
    assert internal_logger.level == logging.DEBUG
    assert logging_manager._unscoped_level == logging.DEBUG

    manager = SessionManager()
    sid = manager.create_session(
        Config(file_log=True, execution_output_path=str(out_dir), log_level="WARNING"),
        None, None, None, None,
    )
    adopted_handlers = _file_handlers(internal_logger) + _file_handlers(execution_logger)
    assert len(adopted_handlers) == 2
    assert logging_manager._unscoped_level is None
    assert internal_logger.level == logging.WARNING
    assert execution_logger.level == logging.WARNING

    manager.terminate_session(sid)
    assert _file_handlers(internal_logger) == []
    assert _file_handlers(execution_logger) == []
    assert all(h.stream is None for h in adopted_handlers)


def test_cleanup_all_file_handlers_clears_session_levels_without_file_handlers():
    manager = SessionManager()
    sid = manager.create_session(
        Config(file_log=False, log_level="DEBUG"),
        None, None, None, None,
    )
    assert sid in logging_manager._session_levels
    assert internal_logger.level == logging.DEBUG

    logging_manager.cleanup_all_file_handlers()
    logging_manager.cleanup_all_file_handlers()

    assert logging_manager._session_levels == {}
    assert internal_logger.level == logging.INFO
    assert execution_logger.level == logging.INFO
    manager.terminate_session(sid)
