from __future__ import annotations

import importlib.util
from importlib.metadata import PackageNotFoundError
from unittest.mock import patch

import pytest

from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper import abort, cli
from optics_framework.helper.environment import EnvKind, Environment


def _run(argv):
    """Run cli.main() against a fake argv."""
    with patch.object(cli.sys, "argv", ["optics", *argv]):
        cli.main()


class TestExitCodeMapping:


    def test_unexpected_error_maps_to_1(self):
        with patch.object(cli, "run_doctor", side_effect=RuntimeError("boom")):
            with pytest.raises(SystemExit) as exc:
                _run(["doctor"])
        assert exc.value.code == 1


class TestSetupInstallErrors:
    def test_invalid_engine_token_exits_nonzero(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _run(["setup", "--install", "banana"])
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "Invalid engine(s): banana" in out
        assert "optics setup --list" in out

    def test_malformed_version_specifier_exits_nonzero(self, capsys):
        with pytest.raises(SystemExit) as exc:
            _run(["setup", "--install", "appium=4.2"])
        assert exc.value.code == 1
        assert "invalid version" in capsys.readouterr().out


def _env(kind, *, manager=None, has_pip=True):
    return Environment(kind=kind, python="/py", prefix="/prefix",
                       has_pip=has_pip, writable=True, manager=manager,
                       uv="/usr/bin/uv")


HEADLESS_CV2 = {"opencv-python-headless": "5.0.0.93"}
GUI_CV2_LEFT_BEHIND = HEADLESS_CV2 | {"opencv-python": "4.11.0.86"}
REINSTALL_HEADLESS = "--no-deps opencv-python-headless==5.0.0.93"


def _failure_loading(module, path):
    """The ImportError a package named ``module`` raises while it loads, as a GUI cv2 does without libxcb."""
    init = path / module / "__init__.py"
    init.parent.mkdir()
    init.write_text("raise ImportError('libxcb.so.1: cannot open shared object file')\n")
    spec = importlib.util.spec_from_file_location(module, init)
    loading = importlib.util.module_from_spec(spec)
    with pytest.raises(ImportError, match="libxcb") as failure:
        spec.loader.exec_module(loading)
    return failure.value


class TestReinstallGuidance:
    @pytest.mark.parametrize("env, builds, failed_in, expected", [
        (_env(EnvKind.VENV), HEADLESS_CV2, "cv2", "pip install --force-reinstall"),
        (_env(EnvKind.VENV, has_pip=False), HEADLESS_CV2, "cv2", "uv pip install"),
        (_env(EnvKind.TOOL, manager="pipx", has_pip=False), HEADLESS_CV2, "cv2", "pipx reinstall"),
        (_env(EnvKind.TOOL, manager="uv", has_pip=False), HEADLESS_CV2, "cv2", "uv tool install --reinstall"),
        (_env(EnvKind.PROJECT, manager="poetry"), HEADLESS_CV2, "cv2", "poetry add"),
        (_env(EnvKind.VENV), GUI_CV2_LEFT_BEHIND, "cv2",
         f"pip uninstall -y opencv-python, then pip install --force-reinstall {REINSTALL_HEADLESS}"),
        (_env(EnvKind.VENV), GUI_CV2_LEFT_BEHIND | {"opencv-contrib-python": "4.11.0.86"}, "cv2",
         f"pip uninstall -y opencv-python opencv-contrib-python, then pip install --force-reinstall {REINSTALL_HEADLESS}"),
        (_env(EnvKind.VENV, has_pip=False), GUI_CV2_LEFT_BEHIND, "cv2",
         f"uv pip uninstall --python /py opencv-python, then uv pip install --python /py --reinstall {REINSTALL_HEADLESS}"),
        (_env(EnvKind.TOOL, manager="uv", has_pip=False), GUI_CV2_LEFT_BEHIND, "cv2",
         "uv tool install --reinstall optics-framework"),
        (_env(EnvKind.VENV), GUI_CV2_LEFT_BEHIND, "pydantic", "pip install --force-reinstall optics-framework"),
    ], ids=["venv", "venv without pip", "pipx tool", "uv tool", "poetry project", "gui build left behind",
            "gui and contrib builds", "gui build, venv without pip", "gui build, uv tool",
            "both builds load, another package failed"])
    def test_command_matches_the_environment(self, monkeypatch, tmp_path, env, builds, failed_in, expected):
        def installed(package):
            if package not in builds:
                raise PackageNotFoundError(package)
            return builds[package]
        monkeypatch.setattr(abort, "detect", lambda: env)
        monkeypatch.setattr(abort, "version", installed)
        guidance = abort.reinstall_guidance(_failure_loading(failed_in, tmp_path))
        assert guidance[-1].strip().startswith(expected)


class TestStartupImportGuard:
    def test_failure_shows_the_real_error_and_how_to_recover(self, capsys):
        error = ImportError("No module named 'pydantic'")
        with pytest.raises(SystemExit) as exc:
            cli._abort_on_import_error(error)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "pydantic" in err
        assert "Reinstall the package" in err
        assert "optics-framework" in err


class TestCommandForwarding:

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [
            ([], OutputMode.AUTO),
            (["--output", "plain"], OutputMode.PLAIN),
            (["--output", "jsonl"], OutputMode.JSONL),
            (["--use-printer"], OutputMode.TREE),
            (["--no-use-printer"], OutputMode.NONE),
        ],
    )
    @pytest.mark.parametrize(("command", "entry"), [("execute", "execute_main"), ("dry_run", "dryrun_main")])
    def test_execute_and_dry_run_forward_the_output_mode(self, command, entry, flags, expected):
        with patch.object(cli, entry) as run:
            _run([command, "myproj", *flags])
        assert run.call_args.kwargs["output"] is expected
