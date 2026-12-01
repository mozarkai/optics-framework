"""A keyword's clock: what each bucket holds, as the timing report reads it."""

import contextvars
import threading

from optics_framework.common import run_timing


class _Remote:
    """A WebDriver's command executor, with a page source read that takes a screenshot inside it."""

    def __init__(self):
        self.sent = []

    def execute(self, command, params=None):
        self.sent.append(command)
        if command == "getPageSource":
            self.execute("screenshot")
        return {"value": None}


def test_a_keyword_clock_splits_its_time_into_buckets():
    remote = _Remote()
    webdriver = type("WebDriver", (), {"command_executor": remote})()
    run_timing.time_webdriver_commands(webdriver)
    run_timing.time_webdriver_commands(webdriver)
    with run_timing.keyword_clock() as clock:
        remote.execute("getPageSource")
        remote.execute("findElement")
        with run_timing.timed(run_timing.WAIT):
            pass
        context = contextvars.copy_context()
        lane = threading.Thread(
            target=context.run, args=(remote.execute, "clickElement")
        )
        lane.start()
        lane.join()
        summary = clock.summary()
    remote.execute("findElement")

    buckets = summary["buckets"]
    assert {name: spent.get("calls") for name, spent in buckets.items()} == {
        "page_source": 1,
        "driver": 2,
        "wait": 1,
        "optics": None,
    }
    assert set(summary["driver_commands"]) == {
        "getPageSource",
        "findElement",
        "clickElement",
    }
    assert (
        abs(sum(spent["s"] for spent in buckets.values()) - summary["total_s"]) < 0.001
    )
    assert remote.sent == [
        "getPageSource",
        "screenshot",
        "findElement",
        "clickElement",
        "findElement",
    ]
    assert run_timing.current() is None
