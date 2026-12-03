"""A capture inside another keeps its own errors and strategy and adds only its lookup seconds to the outer one."""
import logging

from optics_framework.common import keyword_outcome


class TextElementStrategy:
    """Named like the real strategy so keyword_outcome labels it ``Text``."""


def test_an_inner_lookup_does_not_clear_the_outer_errors_but_its_seconds_reach_the_outer():
    with keyword_outcome.capture() as outer:
        logging.getLogger("optics.internal").error("outer error")
        with keyword_outcome.capture() as inner:
            keyword_outcome.looked(TextElementStrategy(), True)
            keyword_outcome.timed(TextElementStrategy(), 0.5)
        keyword_outcome.timed(TextElementStrategy(), 0.25)

    assert outer.errors == ["outer error"]
    assert (inner.strategy, outer.strategy) == ("Text", None)
    assert outer.lookup_s == {"Text": 0.75}
    assert inner.lookup_s == {"Text": 0.5}
