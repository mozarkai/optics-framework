"""Electron main-process log framing, read from a log file with no Electron installed."""
import pathlib

from optics_framework.engines.drivers import electron_app


def _app(tmp_path: pathlib.Path) -> pathlib.Path:
    app = tmp_path / "app"
    app.write_text("")
    return app


def test_electron_main_log_reads_resume_after_budget_and_oversized_line(tmp_path, monkeypatch):
    monkeypatch.setattr(electron_app, "_MAX_LOG_LINE_BYTES", 16)
    monkeypatch.setattr(electron_app, "_LOG_READ_BYTES", 64)
    app = electron_app.ElectronApp(_app(tmp_path), [], {}, tmp_path / "user-data")
    try:
        app._log.write_bytes(b"first\n" + b"x" * 36 + b"\nlast")
        assert [row["message"] for row in app.read_main_logs()] == ["first"]
        assert list(app.read_main_logs()) == []
        with app._log.open("ab") as log:
            log.write(b" line\n")
        assert [row["message"] for row in app.read_main_logs()] == ["last line"]
        assert list(app.read_main_logs()) == []
    finally:
        app.stop()


def test_electron_incremental_read_keeps_the_newest_complete_lines_once(tmp_path, monkeypatch):
    monkeypatch.setattr(electron_app, "_LOG_READ_BYTES", 32)
    monkeypatch.setattr(electron_app, "_MAX_LOG_LINE_BYTES", 16)
    app = electron_app.ElectronApp(_app(tmp_path), [], {}, tmp_path / "user-data")
    try:
        app._log.write_bytes(b"old line\n" * 10 + b"newest one\nnewest two\npending")
        assert [row["message"] for row in app.read_main_logs()] == ["newest one", "newest two"]
        assert list(app.read_main_logs()) == []
        with app._log.open("ab") as log:
            log.write(b" end\n")
        assert [row["message"] for row in app.read_main_logs()] == ["pending end"]
    finally:
        app.stop()
