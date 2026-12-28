from __future__ import annotations

import io
import subprocess  # nosec B404
import sys
from pathlib import Path

import pytest
import tomllib

from optics_framework.helper import setup
from optics_framework.helper.environment import Environment, EnvKind, InstallPlan
from optics_framework.helper.setup import install_extras, resolve_engines


@pytest.fixture
def venv(tool_folder, monkeypatch, tmp_path):
    """A writable venv whose python is the fake installer tool."""
    env = Environment(kind=EnvKind.VENV, python=str(tool_folder / "python"), prefix=str(tmp_path),
                      has_pip=True, writable=True, creator="venv")
    monkeypatch.setattr(setup, "detect", lambda: env)
    return env


@pytest.mark.usefixtures("venv")
class TestInstallExtras:
    @pytest.mark.parametrize(("tokens", "lines", "pins"), [
        (["appium==6.1.2", "pytesseract"],
         ["Installed Appium (appium-python-client==6.1.2), Pytesseract (pytesseract, pillow)."],
         ["appium-python-client==6.1.2"]),
        (["windows-ocr==4!10.0.28000.2705", "easyocr"],
         ["Installed EasyOCR (easyocr).", "Skipped Windows OCR: not available on linux."], []),
    ])
    def test_a_successful_install_names_what_it_installed(self, tools, monkeypatch, tokens, lines, pins):
        ran = tools()
        monkeypatch.setattr(sys, "platform", "linux")
        ok, message = install_extras(resolve_engines(tokens)[0])
        assert ok is True
        assert message.splitlines()[:len(lines)] == lines
        command = ran()[0].split()
        spec = next(i for i, word in enumerate(command) if word.startswith("optics-framework["))
        assert command[spec + 1:] == pins



def _pyproject_extras() -> dict:
    root = Path(__file__).resolve().parents[3]
    with open(root / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)["tool"]["poetry"]["extras"]


class TestPyprojectParity:
    def test_every_pyproject_extra_installs_through_optics_setup(self):
        _, invalid = resolve_engines(list(_pyproject_extras()))
        assert invalid == []


def test_subprocess_decodes_non_ascii_tool_output_as_utf8(tools, tool_folder, monkeypatch, capfd, tmp_path):
    env = Environment(
        kind=EnvKind.VENV, python=str(tool_folder / "python"), prefix=str(tmp_path),
        has_pip=True, writable=True, creator="venv",
    )
    monkeypatch.setattr(setup, "detect", lambda: env)
    seen_encodings = []
    orig_popen = subprocess.Popen
    orig_run = subprocess.run

    def spy_popen(*args, **kwargs):
        seen_encodings.append((
            "popen",
            kwargs.get("encoding"),
            kwargs.get("errors"),
            (kwargs.get("env") or {}).get("PYTHONIOENCODING"),
        ))
        return orig_popen(*args, **kwargs)

    def spy_run(*args, **kwargs):
        seen_encodings.append((
            "run",
            kwargs.get("encoding"),
            kwargs.get("errors"),
            (kwargs.get("env") or {}).get("PYTHONIOENCODING"),
        ))
        return orig_run(*args, **kwargs)

    monkeypatch.setattr(setup.subprocess, "Popen", spy_popen)
    monkeypatch.setattr(setup.subprocess, "run", spy_run)
    tools("|■■■| Tokyo 東京\n")
    assert install_extras(resolve_engines(["appium"])[0], stream=True)[0] is True
    assert "|■■■| Tokyo 東京" in capfd.readouterr().out
    assert seen_encodings == [("popen", "utf-8", "replace", "utf-8")]

    seen_encodings.clear()
    tools("café 東京 detail", status=1)
    ok, msg = install_extras(resolve_engines(["appium"])[0], stream=False)
    assert ok is False
    assert "café 東京 detail" in msg
    assert ("run", "utf-8", "replace", "utf-8") in seen_encodings


def test_streaming_tolerates_restricted_stdout_encoding(monkeypatch, tmp_path):
    buf = io.BytesIO()
    restricted = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", restricted)
    env = Environment(
        kind=EnvKind.VENV, python=sys.executable, prefix=str(tmp_path),
        has_pip=True, writable=True, creator="venv",
    )
    cmd = [
        sys.executable,
        "-c",
        "import os, sys; assert os.environ.get('PYTHONIOENCODING') == 'utf-8'; sys.stdout.buffer.write('|■■■| Tokyo 東京 café\\n'.encode('utf-8'))",
    ]
    monkeypatch.setattr(setup, "detect", lambda: env)
    monkeypatch.setattr(setup, "plan_install", lambda _env, _specs: InstallPlan(command=cmd))

    ok, _ = install_extras(resolve_engines(["appium"])[0], stream=True)
    restricted.flush()
    written = buf.getvalue().decode("cp1252")
    assert ok is True
    assert "Tokyo" in written
    assert "café" in written


def test_streaming_terminates_child_promptly_on_output_error(monkeypatch):
    import time

    def broken_write(_text, **_kwargs):
        raise BrokenPipeError("closed pipe")

    monkeypatch.setattr(setup, "write_safe", broken_write)
    cmd = [
        sys.executable,
        "-c",
        "import sys, time; print('hello', flush=True); time.sleep(5)",
    ]
    start = time.monotonic()
    with pytest.raises(BrokenPipeError):
        setup._run_streaming(cmd)
    assert time.monotonic() - start < 2.0
