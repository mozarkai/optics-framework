from __future__ import annotations

import io
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import tomllib
from textual.widgets import Static

from optics_framework.helper import setup
from optics_framework.helper.environment import Environment, EnvKind, InstallPlan
from optics_framework.helper.setup import (
    ALL_ENGINES,
    EngineInstallerApp,
    InstallRequest,
    SetupError,
    install_extras,
    list_engines,
    resolve_engines,
)


def _reqs(*names: str) -> list[InstallRequest]:
    """InstallRequests (no version) for the named engines, as the TUI builds them."""
    return [InstallRequest(engine=ALL_ENGINES[name]) for name in names]


class TestResolveEngines:

    def test_conflicting_versions_raise(self):
        with pytest.raises(SetupError, match="conflicting versions"):
            resolve_engines(["appium==4.2.0", "appium==5.0.0"])


@pytest.fixture
def venv(tool_folder, monkeypatch, tmp_path):
    """A writable venv whose python is the fake installer tool."""
    env = Environment(kind=EnvKind.VENV, python=str(tool_folder / "python"), prefix=str(tmp_path),
                      has_pip=True, writable=True, creator="venv")
    monkeypatch.setattr(setup, "detect", lambda: env)
    return env


@pytest.mark.usefixtures("venv")
class TestInstallExtras:
    def test_a_failed_install_reports_what_the_installer_printed(self, tools):
        tools("stdout detail", status=1)
        ok, message = install_extras(_reqs("Appium"), stream=False)
        assert ok is False
        assert "stdout detail" in message

    def test_playwright_also_installs_its_browser(self, tools, capfd):
        ran = tools("installed\n")
        ok, _ = install_extras(_reqs("Playwright"))
        assert ok is True
        assert [line.split()[:4] for line in ran()] == [["python", "-m", "pip", "install"],
                                                        ["python", "-m", "playwright", "install"]]
        assert re.search(r"--disable-pip-version-check optics-framework\[[^\]]*\bplaywright\b", ran()[0])
        assert ran()[1] == "python -m playwright install --with-deps chromium"
        assert capfd.readouterr().out.count("installed") == 2

    @pytest.mark.parametrize(("tokens", "lines"), [
        (["appium==6.1.2", "pytesseract"],
         ["Installed Appium (appium-python-client==6.1.2), Pytesseract (pytesseract, pillow)."]),
        (["playwright"],
         ["Installed Playwright (playwright).", "Downloaded Playwright's Chromium browser."]),
        (["apple-vision", "easyocr"],
         ["Installed EasyOCR (easyocr).", "Skipped Apple Vision: not available on linux."]),
    ])
    def test_a_successful_install_names_what_it_installed(self, tools, monkeypatch, tokens, lines):
        tools()
        monkeypatch.setattr(sys, "platform", "linux")
        ok, message = install_extras(resolve_engines(tokens)[0])
        assert ok is True
        assert message.splitlines()[:len(lines)] == lines


def _pyproject_extras() -> dict:
    root = Path(__file__).resolve().parents[3]
    with open(root / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)["tool"]["poetry"]["extras"]


class TestPyprojectParity:
    def test_every_pyproject_extra_installs_through_optics_setup(self):
        _, invalid = resolve_engines(list(_pyproject_extras()))
        assert invalid == []


@pytest.mark.usefixtures("venv")
class TestEngineInstallerApp:
    async def test_install_runs_in_a_worker_and_reports_the_result(self, tools):
        ran = tools("installed\n")
        app = EngineInstallerApp()
        async with app.run_test() as pilot:
            await pilot.click("#action_appium")
            await pilot.click("#install")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert str(app.query_one("#status", Static).render()).startswith("Installed Appium (appium-python-client).")
        assert [line.split()[:4] for line in ran()] == [["python", "-m", "pip", "install"]]


def test_the_engine_list_names_every_extra_with_its_install_command(capsys):
    list_engines()
    out = capsys.readouterr().out
    assert "optics setup --install <name>" in out
    assert {"appium", "playwright", "mcp"} <= {line.split()[0] for line in out.splitlines() if line.startswith("  ")}


class _RestrictedStream(io.StringIO):
    def __init__(self, encoding: str = "cp1252") -> None:
        super().__init__()
        self._encoding = encoding

    @property
    def encoding(self) -> str:
        return self._encoding

    def write(self, text: str) -> int:
        text.encode(self._encoding)
        return super().write(text)


def _patch_child_command(monkeypatch, tmp_path: Path, raw_bytes: bytes, exit_code: int, *, to_stderr: bool = False) -> None:
    env = Environment(kind=EnvKind.VENV, python=sys.executable, prefix=str(tmp_path), has_pip=True, writable=True)
    target = "stderr" if to_stderr else "stdout"
    script_path = tmp_path / "child.py"
    script_path.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'Requirement already satisfied: already-here\\n')\n"
        f"sys.{target}.buffer.write({raw_bytes!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(setup, "detect", lambda: env)
    monkeypatch.setattr(setup, "plan_install", lambda _env, _specs: InstallPlan([sys.executable, str(script_path)]))


class TestSubprocessEncoding:
    @pytest.mark.parametrize("stream", [True, False])
    @pytest.mark.parametrize("exit_code", [0, 1])
    @pytest.mark.parametrize(
        ("raw_bytes", "expected_in_message", "expected_in_stdout"),
        [
            pytest.param(
                "Downloading ━━━ 🚀 café 東京\n".encode("utf-8"),
                "Downloading ━━━ 🚀 café 東京",
                "Downloading ??? ? café ??",
                id="utf8-output",
            ),
            pytest.param(
                b"bad bytes: \xff\xfe\xe9\n",
                "bad bytes: \ufffd\ufffd\ufffd",
                "bad bytes: ???",
                id="invalid-utf8-bytes",
            ),
        ],
    )
    def test_install_extras_handles_utf8_and_invalid_bytes(
        self, monkeypatch, tmp_path, stream, exit_code, raw_bytes, expected_in_message, expected_in_stdout
    ):
        _patch_child_command(monkeypatch, tmp_path, raw_bytes, exit_code, to_stderr=(not stream and exit_code == 1))
        out_stream = _RestrictedStream("cp1252")
        if stream:
            monkeypatch.setattr(sys, "stdout", out_stream)
        ok, message = install_extras(_reqs("Appium"), stream=stream)
        assert ok is (exit_code == 0)
        if stream:
            printed = out_stream.getvalue()
            assert "already-here" not in printed
            assert expected_in_stdout in printed
        if exit_code == 1:
            assert message.startswith("Installation failed:")
            assert "already-here" not in message
            assert expected_in_message in message

    @pytest.mark.parametrize("stream", [True, False])
    def test_python_child_emits_utf8_and_preserves_env_without_utf8_mode(self, monkeypatch, tmp_path, stream):
        monkeypatch.delenv("PYTHONUTF8", raising=False)
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        monkeypatch.setenv("OPTICS_TEST_PARENT_VAR", "inherited-value")

        script_path = tmp_path / "utf8_child.py"
        script_path.write_text(
            "import os, sys\n"
            "print(f'stdio={sys.stdout.encoding}|parent={os.environ.get(\"OPTICS_TEST_PARENT_VAR\")}|text=André')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        env = Environment(kind=EnvKind.VENV, python=sys.executable, prefix=str(tmp_path), has_pip=True, writable=True)
        monkeypatch.setattr(setup, "detect", lambda: env)
        monkeypatch.setattr(
            setup, "plan_install",
            lambda _env, _specs: InstallPlan([sys.executable, "-X", "utf8=0", str(script_path)]),
        )

        out_stream = _RestrictedStream("cp1252")
        if stream:
            monkeypatch.setattr(sys, "stdout", out_stream)

        ok, message = install_extras(_reqs("Appium"), stream=stream)
        expected = "stdio=utf-8|parent=inherited-value|text=André"
        assert ok is False
        assert expected in message
        if stream:
            assert expected in out_stream.getvalue()
        assert os.environ.get("PYTHONIOENCODING") is None

    @pytest.mark.parametrize("stream", [True, False])
    def test_subprocess_merges_explicit_env_for_capture_and_streaming(self, monkeypatch, tmp_path, stream):
        monkeypatch.setenv("OPTICS_TEST_PARENT_VAR", "inherited-value")
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)

        script_path = tmp_path / "env_child.py"
        script_path.write_text(
            "import os, sys\n"
            "print(f'parent={os.environ.get(\"OPTICS_TEST_PARENT_VAR\")}|custom={os.environ.get(\"OPTICS_TEST_CUSTOM\")}|io={os.environ.get(\"PYTHONIOENCODING\")}')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        if stream:
            monkeypatch.setattr(sys, "stdout", _RestrictedStream("cp1252"))
        runner = setup._run_streaming if stream else setup._run_capture
        cmd = [sys.executable, str(script_path)]
        custom_env = {"OPTICS_TEST_CUSTOM": "custom-value"}
        with pytest.raises(subprocess.CalledProcessError) as exc:
            runner(cmd, env=custom_env)
        captured = (exc.value.stdout or "") + (exc.value.output or "")
        assert "parent=inherited-value|custom=custom-value|io=utf-8" in captured
        assert os.environ.get("PYTHONIOENCODING") is None

    @pytest.mark.parametrize("stream", [True, False])
    def test_subprocess_preserves_explicit_pythonioencoding_override(self, monkeypatch, tmp_path, stream):
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)

        script_path = tmp_path / "override_child.py"
        script_path.write_text(
            "import os, sys\n"
            "print(f'io={os.environ.get(\"PYTHONIOENCODING\")}')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        if stream:
            monkeypatch.setattr(sys, "stdout", _RestrictedStream("cp1252"))
        runner = setup._run_streaming if stream else setup._run_capture
        cmd = [sys.executable, str(script_path)]
        override_env = {"PYTHONIOENCODING": "ascii"}
        with pytest.raises(subprocess.CalledProcessError) as exc:
            runner(cmd, env=override_env)
        captured = (exc.value.stdout or "") + (exc.value.output or "")
        assert "io=ascii" in captured
        assert os.environ.get("PYTHONIOENCODING") is None
