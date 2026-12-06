import pytest

from optics_framework.api.verifier import Verifier
from optics_framework.common.config_handler import NLAgentConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.nl_agent import NaturalLanguageAgent
from optics_framework.engines.llm_models import gemini


class TestGeminiMissingDependency:
    def test_instantiation_without_extra_raises_e0601(self, monkeypatch):
        monkeypatch.setattr(gemini, "genai", None)
        monkeypatch.setattr(gemini, "_IMPORT_ERROR", ImportError("No module named 'google'"))
        with pytest.raises(OpticsError) as exc_info:
            gemini.GeminiLLM({"capabilities": {}})
        assert exc_info.value.code == Code.E0601
        assert "optics-framework[gemini]" in exc_info.value.message


class _ScriptedModel:
    def __init__(self, *replies):
        self.replies = iter(replies)

    def generate_json(self, *args, **kwargs):
        return next(self.replies)


def _run_agent(replies, labels, **settings):
    rows = [
        {"text": label, "bounds": [0, i * 40, 120, i * 40 + 30], "act": ["tap"],
         "extra": {"class": "Text"}, "ocr": True, "ocr_index": 0}
        for i, label in enumerate(labels or [])
    ]
    agent = NaturalLanguageAgent(
        _ScriptedModel(*replies), lambda: b"", lambda png: rows if labels is not None else None,
        lambda keyword, params: (True, None), {"assert_presence": Verifier.assert_presence},
        vision="never", **settings,
    )
    return agent.run("Check the result")


def _decision(action, *labels):
    return {"action": action, "expect_present": list(labels)}


@pytest.mark.parametrize("enabled", [False, True])
def test_verified_done_records_presence_only_when_enabled(enabled):
    result = _run_agent([_decision("done", "Receipt ready", "Order saved")],
                        ["Receipt ready", "Order saved"], assert_on_done=enabled)

    assert NLAgentConfig().assert_on_done is False
    assert result.status == "done"
    assert result.successful_steps == (
        [("assert_presence", ["Receipt ready|Order saved", "rule=all"])] if enabled else []
    )


def test_terminal_assertion_is_appended_after_curation():
    result = _run_agent(
        [_decision("check", "Receipt ready"), _decision("check", "Order saved"),
         _decision("done", "Order saved"), {"keep": [1]}],
        ["Receipt ready", "Order saved"], assert_on_done=True, curate_on_done=True,
    )

    assert result.status == "done"
    assert result.successful_steps == [
        ("assert_presence", ["Receipt ready", "rule=all"]),
        ("assert_presence", ["Order saved", "rule=all"]),
    ]


@pytest.mark.parametrize(
    "label,goal,recorded",
    [
        ("store_as=receipt", "store_as=receipt", "elements=store_as=receipt"),
        ("store_as = receipt", "store_as = receipt", "elements=store_as = receipt"),
        ("store_as=", "store_as=", "elements=store_as="),
        ("text=receipt", "text=text=receipt", "text=text=receipt"),
        ("TEXT=Receipt", "text=TEXT=Receipt", "text=TEXT=Receipt"),
        ("text=text=receipt", "text=text=text=receipt", "text=text=text=receipt"),
        ("text_only:Receipt", "text_only:Receipt", "text=text_only:Receipt"),
        ("TEXT_ONLY:Receipt", "text=TEXT_ONLY:Receipt", "text=TEXT_ONLY:Receipt"),
        ("text_only: text_only:receipt", "text_only: text_only:receipt", "text=text_only: text_only:receipt"),
        ("text=receipt", "e1", "text=text=receipt"),
        ("TEXT=Receipt", "e1", "text=TEXT=Receipt"),
        ("text_only:Receipt", "e1", "text=text_only:Receipt"),
        ("TEXT_ONLY:Receipt", "e1", "text=TEXT_ONLY:Receipt"),
        ("Receipt ready", "e1", "Receipt ready"),
        ("XCUITest passed", "XCUITest passed", "text=XCUITest passed"),
        ("android.ready", "android.ready", "text=android.ready"),
        ("XCUITest passed", "xcuitest passed", "text=XCUITest passed"),
    ],
)
def test_terminal_assertion_preserves_literal_keyword_syntax(label, goal, recorded):
    result = _run_agent([_decision("done", goal, "Order saved")], [label, "Order saved"], assert_on_done=True)

    assert result.status == "done"
    assert result.successful_steps == [("assert_presence", [f"{recorded}|Order saved", "rule=all"])]


def test_terminal_assertion_does_not_duplicate_last_check():
    result = _run_agent(
        [_decision("check", "Receipt ready"), _decision("done", "Receipt ready")],
        ["Receipt ready"], assert_on_done=True,
    )

    assert result.status == "done"
    assert result.successful_steps == [("assert_presence", ["Receipt ready", "rule=all"])]


@pytest.mark.parametrize(
    "reply,labels,recorded",
    [
        (_decision("done", "Receipt"), ["Receipt ready"], []),
        (_decision("done", "XCUITest"), ["XCUITest passed"], []),
        (_decision("done", "A|B"), ["A|B"], []),
        ({"action": "done", "expect_absent": ["Loading"]}, ["Receipt ready"], []),
        *[
            (_decision("done", label), [label], [])
            for label in ("${total}", "Receipt ${total}", "${total}", "rule=${total}", "${}", "${unclosed", "${unknown}")
        ],
        (_decision("done", "Receipt ready", "${total}"), ["Receipt ready", "${total}"],
         [("assert_presence", ["Receipt ready", "rule=all"])]),
    ],
)
def test_unrepresentable_goal_checks_are_not_silently_saved(reply, labels, recorded):
    result = _run_agent([reply], labels, assert_on_done=True, elements=lambda: {"total": ["wrong"]})

    assert result.status == "done"
    assert result.successful_steps == recorded
    assert "add them manually" in result.message


def test_nonterminal_check_keeps_existing_variable_recording():
    result = _run_agent(
        [_decision("check", "${total}"), _decision("done", "${total}")],
        ["${total}"], assert_on_done=False, elements=lambda: {"total": ["wrong"]},
    )

    assert result.status == "done"
    assert result.successful_steps == [("assert_presence", ["${total}", "rule=all"])]


def test_missing_goal_does_not_add_assertion(fake_time):
    result = _run_agent(
        [_decision("done", "Receipt ready"), _decision("done", "Receipt ready")],
        ["Order pending"], assert_on_done=True,
    )

    assert result.status == "failed"
    assert result.successful_steps == []


def test_unreadable_goal_is_not_recorded_as_an_assertion():
    result = _run_agent([_decision("done", "Receipt ready")], None, assert_on_done=True)

    assert result.status == "done_unverified"
    assert result.successful_steps == []
    assert "No final Assert Presence was recorded" in result.message
