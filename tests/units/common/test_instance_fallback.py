"""Level 3 of the fallback ladder: the enabled drivers and sources, tried in config order."""
import pytest

from optics_framework.common import keyword_outcome
from optics_framework.common.instance_fallback import InstanceFallback


class Broken:
    def read(self):
        raise RuntimeError("bridge not connected")


class Working:
    def read(self):
        return "page"


def test_a_call_the_next_instance_answers_leaves_the_keyword_no_error(caplog):
    fallback = InstanceFallback([Broken(), Working()])

    with keyword_outcome.capture() as outcome:
        assert fallback.read() == "page"

    # live and MCP fail a keyword whose outcome holds an error (E0401)
    assert outcome.silent is None
    assert "'read' failed on Broken, trying Working: bridge not connected" in caplog.text
    assert "object at 0x" not in caplog.text


def test_when_every_instance_fails_the_last_error_is_raised_and_logged_by_name(caplog):
    fallback = InstanceFallback([Broken(), Broken()])

    with keyword_outcome.capture() as outcome, pytest.raises(RuntimeError, match="bridge not connected"):
        fallback.read()

    assert outcome.errors == ["'read' failed on Broken: bridge not connected"]
