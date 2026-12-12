"""The waits of a web lookup that also looks for its step's later locators (#1654)."""
from optics_framework.common import poll_wait
from tests.units.fakes import FakeTime


def test_a_brief_check_keeps_its_budget_when_the_element_timeout_is_no_limit():
    # Playwright reads a timeout of 0 as no limit, so the check must not take the 0.
    with poll_wait.brief_checks(1.0):
        assert poll_wait.check_ms(0) == 1000
        assert poll_wait.check_ms(3000) == 1000
    assert poll_wait.check_ms(0) == 0


def test_a_screen_read_that_found_the_element_past_the_deadline_still_gets_the_last_look(monkeypatch):
    # OCR finds the element, and checking its find on a fresh frame takes the clock past the deadline.
    clock = FakeTime()
    monkeypatch.setattr(poll_wait, "time", clock)

    def read_found_it(_pause, _left):
        clock.sleep(5.0)
        return True

    fallbacks = poll_wait.Fallbacks(("css=#summary",))
    looks = poll_wait.Looks(0.25, clock.monotonic() + 3.0, fallbacks)
    with poll_wait.during(read_found_it):
        first = looks.over()
    assert first is False  # one more look, at the element alone
    assert looks.tried("own", "every") == "own"
    assert looks.over() is True
    assert not fallbacks.ran_out  # the read answered: the later locators were not waited out
