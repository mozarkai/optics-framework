from __future__ import annotations

import sys
from pathlib import Path

import pytest
import tomllib

from optics_framework.helper import setup
from optics_framework.helper.environment import Environment, EnvKind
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
        (["playwright"],
         ["Installed Playwright (playwright).", "Downloaded Playwright's Chromium browser."], []),
        (["apple-vision", "easyocr"],
         ["Installed EasyOCR (easyocr).", "Skipped Apple Vision: not available on linux."], []),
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
