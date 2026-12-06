from __future__ import annotations

import io
import sys

import pytest

from optics_framework.helper import console


def _cp1252_stream(monkeypatch: pytest.MonkeyPatch) -> io.BytesIO:
    """Point sys.stdout at a cp1252 stream and return its buffer."""
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="cp1252", write_through=True, newline="")
    monkeypatch.setattr(sys, "stdout", stream)
    return buffer


def test_install_replaces_unencodable_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = _cp1252_stream(monkeypatch)
    console.install_replacing_stdout()
    print("👋 hi")
    assert buffer.getvalue() == b"? hi\n"


def test_install_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = _cp1252_stream(monkeypatch)
    console.install_replacing_stdout()
    console.install_replacing_stdout()
    print("👋 hi")
    assert buffer.getvalue() == b"? hi\n"


def test_install_ignores_streams_without_reconfigure(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    assert console.install_replacing_stdout() is None
    print("hi")
    assert stream.getvalue() == "hi\n"


def test_safe_console_prints_without_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = _cp1252_stream(monkeypatch)
    console.safe_console().print("👋 hi")
    assert b"? hi" in buffer.getvalue()
