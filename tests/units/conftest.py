"""Shared fixtures for the unit suite."""
import io
import sys
from types import SimpleNamespace

import pytest

import optics_framework.api.action_keyword as action_keyword_module
import optics_framework.common.agent_core as agent_core_module
import optics_framework.api.verifier as verifier_module
import optics_framework.common.strategies as strategies_module
from tests.units.fakes import FakeTime


@pytest.fixture
def fake_time(monkeypatch):
    """The keywords' waits on a FakeTime, so a wait for a timeout passes at once."""
    clock = FakeTime()
    for module in (action_keyword_module, agent_core_module, strategies_module, verifier_module):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(agent_core_module, "asyncio", SimpleNamespace(sleep=clock.async_sleep))
    return clock


class _Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def typed(monkeypatch):
    """``typed(*lines)``: what the user types at the terminal, one line per answer."""
    def type_lines(*lines):
        monkeypatch.setattr(sys, "stdin", _Terminal("".join(f"{line}\n" for line in lines)))
    return type_lines
