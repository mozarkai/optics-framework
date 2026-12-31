"""A capture inside another hands its errors, strategy and lookup seconds up to the outer one."""
import logging

from optics_framework.common import keyword_outcome


class TextElementStrategy:
    """Named like the real strategy so keyword_outcome labels it ``Text``."""


def test_an_inner_lookup_clears_only_the_inner_errors_and_the_rest_reaches_the_outer():
    log = logging.getLogger("optics.internal")
    with keyword_outcome.capture() as outer:
        log.error("outer error")
        with keyword_outcome.capture() as inner:
            log.error("before the lookup")
            keyword_outcome.looked(TextElementStrategy(), True)
            log.error("after the lookup")
            keyword_outcome.timed(TextElementStrategy(), 0.5)
        keyword_outcome.timed(TextElementStrategy(), 0.25)

    assert inner.errors == ["after the lookup"]
    assert outer.errors == ["outer error", "after the lookup"]
    assert (inner.strategy, outer.strategy) == ("Text", "Text")
    assert outer.lookup_s == {"Text": 0.75}
    assert inner.lookup_s == {"Text": 0.5}


def test_an_inner_strategy_does_not_replace_one_the_outer_already_has():
    with keyword_outcome.capture() as outer:
        keyword_outcome.looked(TextElementStrategy(), True)
        with keyword_outcome.capture():
            keyword_outcome.acted(type("ImageDetectionStrategy", (), {})())

    assert outer.strategy == "Text"
