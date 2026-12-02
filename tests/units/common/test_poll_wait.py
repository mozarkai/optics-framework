"""A web lookup's pause between polls: a plain sleep, unless a screen read that found the element ends the wait."""
import pytest

from optics_framework.common import poll_wait
from tests.units.fakes import FakeTime

pytestmark = pytest.mark.white_box


@pytest.fixture
def clock(monkeypatch):
    fake = FakeTime()
    monkeypatch.setattr(poll_wait, "time", fake)
    return fake


def _poll_until_given_up(deadline):
    polls = 0
    while True:
        polls += 1
        if poll_wait.give_up(0.25, deadline):
            return polls


def test_without_a_waiter_the_poll_pauses_the_full_interval_until_its_deadline_as_before(clock):
    polls = _poll_until_given_up(deadline=0.6)

    assert polls == 4
    assert clock.slept == [0.25, 0.25, 0.25]


def test_the_waiter_is_gone_after_its_block(clock):
    with poll_wait.during(lambda pause, left: True):
        pass

    assert _poll_until_given_up(deadline=0.5) == 3
