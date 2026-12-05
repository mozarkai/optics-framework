"""Get Logs masks a secret that the cut at the kept-line limit runs through, though only its start was kept."""
from optics_framework.common.logging_config import use_secrets
from optics_framework.common.session_logs import log_record, select_logs

SECRET = "s" * 63 + "!"


def _shown(message, secrets):
    record = log_record("console", "warning", message)
    # The secrets register after the line arrived, as a store_as secret does when it is read later.
    use_secrets(secrets)
    try:
        return select_logs([record], "all", None, 10, False)[0]["message"]
    finally:
        use_secrets(set())


def test_a_secret_the_kept_line_limit_cuts_is_masked():
    # 124 secrets and 58 dots fill 7,994 of the 8,000 kept characters, so the cut leaves "hunter" of the last one;
    # masking the others then brings it well inside the 2,000 characters shown.
    shown = _shown(SECRET * 124 + "." * 58 + "hunter-two-secret", {SECRET, "hunter-two-secret"})

    assert "hunter" not in shown
    assert "s" * 63 not in shown
    assert shown.endswith("." * 58 + "****")


def test_a_line_that_was_not_cut_keeps_an_end_that_only_looks_like_a_secret():
    assert _shown("the hunter", {"hunter-two-secret"}) == "the hunter"


def test_a_cut_secret_that_overlaps_another_is_masked_whole():
    # "unte" is a secret too: masked first, it would leave "h****r", which no longer starts "hunter-two-secret".
    shown = _shown(SECRET * 124 + "." * 58 + "hunter-two-secret", {SECRET, "hunter-two-secret", "unte"})

    assert shown.endswith("." * 58 + "****")


def test_overlapping_secrets_inside_a_line_are_masked_whole():
    assert _shown("token abcdefXYZ end", {"abcdef", "defXYZ"}) == "token **** end"
