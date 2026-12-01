"""Behavior tests for candidate locator generation and stability scoring."""
from optics_framework.common.locator_stability import analyze_screen, score_locator


HTML_FIXTURE = """
<html>
  <body>
    <form id="login-form">
      <input id="email" aria-label="Email" type="email" />
      <input id="inp-a1b2c3d4" data-testid="password" type="password" />
      <button id="btn-90210" class="primary">Continue</button>
      <button type="button">Continue</button>
    </form>
  </body>
</html>
"""


def test_stability_scoring_prefers_test_attr_and_unique_id_over_fragile_locators():
    test_attr = score_locator('css=[data-testid="password"]', match_count=1)
    stable_id = score_locator("css=#email", match_count=1)
    generated_id = score_locator("css=#inp-a1b2c3d4", match_count=1)
    positional_xpath = score_locator("xpath=/html/body/form/div[2]/button[1]", match_count=1)
    ambiguous_text = score_locator("text=Continue", match_count=2)

    assert test_attr.grade == "A"
    assert stable_id.grade == "A"
    assert test_attr.score > stable_id.score > generated_id.score > positional_xpath.score
    assert generated_id.warnings
    assert positional_xpath.grade in ("C", "D")
    assert ambiguous_text.unique is False
    assert ambiguous_text.match_count == 2
    assert ambiguous_text.score < stable_id.score

    # Visible text containing attribute/state words must remain "text" without state-class penalty.
    username_text = score_locator("text=Username", match_count=1)
    hidden_text = score_locator("text=Show hidden files", match_count=1)
    quoted_placeholder = score_locator('css=input[placeholder="Enter your email address here"]', match_count=1)
    assert username_text.kind == "text"
    assert not hidden_text.warnings
    assert quoted_placeholder.kind == "semantic"
    assert not quoted_placeholder.warnings


def test_analyze_screen_ranks_unique_candidates_and_protects_secrets():
    elements = [
        {
            "i": 0,
            "label": "Email",
            "cls": "input",
            "act": ["input"],
            "loc": "css=#email",
            "bounds": {"x1": 10, "y1": 10, "x2": 210, "y2": 42},
            "xpath": "/html/body/form/input[1]",
        },
        {
            "i": 1,
            "label": "Password",
            "cls": "input",
            "act": ["input"],
            "loc": 'css=[data-testid="password"]',
            "bounds": {"x1": 10, "y1": 50, "x2": 210, "y2": 82},
            "filled": True,
            "extra": {"password": True},
            "xpath": "/html/body/form/input[2]",
        },
        {
            "i": 2,
            "label": "Continue",
            "cls": "button",
            "act": ["tap"],
            "loc": "css=#btn-90210",
            "bounds": {"x1": 10, "y1": 90, "x2": 110, "y2": 122},
            "xpath": "/html/body/form/button[1]",
        },
        {
            "i": 3,
            "label": "Continue",
            "cls": "button",
            "act": ["tap"],
            "loc": "xpath=(//button[normalize-space()='Continue'])[2]",
            "bounds": {"x1": 120, "y1": 90, "x2": 220, "y2": 122},
        },
    ]

    snap, reports = analyze_screen(elements, page_source=HTML_FIXTURE)
    assert len(snap.all_rows) == 4
    by_label_idx = [(r.label, r.recommended, r.best_grade, r.candidates) for r in reports]

    assert by_label_idx[0][1] == "css=#email"
    assert by_label_idx[0][2] == "A"
    assert by_label_idx[1][1] == 'css=[data-testid="password"]'
    assert by_label_idx[1][2] == "A"

    # Duplicate "Continue" text candidate must be flagged non-unique (2 matches).
    continue_cands = by_label_idx[2][3]
    text_cand = next(c for c in continue_cands if c.locator == "text=Continue")
    assert text_cand.unique is False
    assert text_cand.match_count == 2
