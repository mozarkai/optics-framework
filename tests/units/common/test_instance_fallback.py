"""What InstanceFallback logs when an instance fails and a later one is left to answer."""
import logging

import pytest

from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import internal_logger


class Chrome:
    def launch_app(self):
        raise RuntimeError("bridge not set up")


class Playwright:
    def launch_app(self):
        return "launched"


class Appium:
    def launch_app(self):
        raise RuntimeError("no device")


@pytest.fixture
def records():
    seen = []

    class Collect(logging.Handler):
        def emit(self, record):
            seen.append((record.levelno, record.getMessage()))

    handler = Collect(level=logging.DEBUG)
    internal_logger.addHandler(handler)
    yield seen
    internal_logger.removeHandler(handler)


def test_a_failure_the_next_instance_recovers_is_a_warning_naming_both_classes(records):
    assert InstanceFallback([Chrome(), Playwright()]).launch_app() == "launched"

    assert records == [(logging.WARNING, "'launch_app' failed on Chrome, trying Playwright: bridge not set up")]


def test_the_last_failure_stays_an_error_and_names_the_class_not_the_repr(records):
    ladder = InstanceFallback([Chrome(), Appium()])

    with pytest.raises(RuntimeError, match="no device"):
        ladder.launch_app()

    assert records == [
        (logging.WARNING, "'launch_app' failed on Chrome, trying Appium: bridge not set up"),
        (logging.ERROR, "Error calling 'launch_app' on Appium: no device"),
    ]
    assert not any("object at 0x" in message for _, message in records)
