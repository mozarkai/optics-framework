import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.nl_agent import NaturalLanguageAgent
from optics_framework.common.step_curation import CURATION_SCHEMA
from optics_framework.engines.llm_models import gemini


class TestGeminiMissingDependency:
    def test_instantiation_without_extra_raises_e0601(self, monkeypatch):
        monkeypatch.setattr(gemini, "genai", None)
        monkeypatch.setattr(gemini, "_IMPORT_ERROR", ImportError("No module named 'google'"))
        with pytest.raises(OpticsError) as exc_info:
            gemini.GeminiLLM({"capabilities": {}})
        assert exc_info.value.code == Code.E0601
        assert "optics-framework[gemini]" in exc_info.value.message


def _btn(label: str, rid: str) -> dict:
    return {
        "text": label,
        "act": ["tap"],
        "bounds": [0, 0, 50, 20],
        "loc": f'//button[@id="{rid}"]',
        "extra": {"class": "Button"},
    }


def _label(text: str) -> dict:
    return {"text": text, "act": [], "bounds": [0, 30, 100, 50], "extra": {"class": "StaticText"}}


class ActionKeyword:
    def press_element(self, element, repeat="1", offset_x="0", offset_y="0", index="0"):
        return element


class Verifier:
    def assert_presence(self, elements, timeout_str="30", rule="any", event_name=None, fail=True):
        return True


def _keywords():
    return {"press_element": ActionKeyword().press_element, "assert_presence": Verifier().assert_presence}


class _ScriptedLLM:
    def __init__(self, action_replies, curation_reply=None):
        self._actions = list(action_replies)
        self._curation = curation_reply

    def generate_json(self, prompt, response_schema, images=None, system=None, temperature=None):
        if response_schema is CURATION_SCHEMA:
            return self._curation if self._curation is not None else {"keep": [], "reason": "keep all"}
        return self._actions.pop(0)


def _agent(llm, rows_ref, *, assert_on_done=False, curate_on_done=False, readable=True):
    def runner(keyword, params):
        if keyword == "press_element":
            target = params.get("element")
            if target == '//button[@id="go"]' or (isinstance(target, list) and '//button[@id="go"]' in target):
                rows_ref[0] = [_btn("Go", "go"), _label("Saved")]
        return True, "XPath"

    return NaturalLanguageAgent(
        llm,
        lambda: b"\x89PNG\r\n\x1a\n",
        lambda _png: rows_ref[0] if readable else None,
        runner,
        _keywords(),
        pagesource_provider=(lambda: "<hierarchy/>") if not readable else None,
        assert_on_done=assert_on_done,
        curate_on_done=curate_on_done,
    )


class TestAssertOnDone:
    def test_assert_on_done_appends_assert_presence_step(self, fake_time):
        rows = [[_btn("Go", "go")]]
        llm = _ScriptedLLM([
            {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1", "expect_present": ["Saved"]},
            {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]},
        ])

        result = _agent(llm, rows, assert_on_done=True).run("Open saved view")

        assert result.status == "done"
        assert result.successful_steps == [
            ("press_element", ["${go_button}"]),
            ("assert_presence", ["Saved", "rule=all"]),
        ]

    def test_assert_on_done_false_preserves_steps_without_assertion(self, fake_time):
        rows = [[_btn("Go", "go")]]
        llm = _ScriptedLLM([
            {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1", "expect_present": ["Saved"]},
            {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]},
        ])

        result = _agent(llm, rows, assert_on_done=False).run("Open saved view")

        assert result.status == "done"
        assert result.successful_steps == [("press_element", ["${go_button}"])]

    def test_curate_on_done_keeps_terminal_assert_presence_when_steps_pruned(self, fake_time):
        rows = [[_btn("Detour", "detour"), _btn("Go", "go")]]
        llm = _ScriptedLLM(
            [
                {"last_step": "none", "thought": "Try detour", "action": "tap", "target": "e1"},
                {"last_step": "pass", "thought": "Tap Go", "action": "tap", "target": "e2", "expect_present": ["Saved"]},
                {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]},
            ],
            curation_reply={"keep": [2], "reason": "detour unnecessary"},
        )

        result = _agent(llm, rows, assert_on_done=True, curate_on_done=True).run("Open saved view")

        assert result.status == "done"
        assert result.successful_steps == [
            ("press_element", ["${go_button}"]),
            ("assert_presence", ["Saved", "rule=all"]),
        ]

    @pytest.mark.parametrize(
        ("done_reply", "readable", "expected_status"),
        [
            ({"last_step": "pass", "thought": "Done", "action": "done"}, True, "done_unverified"),
            ({"last_step": "pass", "thought": "Done", "action": "done", "expect_absent": ["Loading"]}, True, "done"),
            ({"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]}, False, "done_unverified"),
        ],
        ids=["no_expectations", "only_expect_absent", "no_snapshot"],
    )
    def test_done_without_recordable_present_does_not_fail_or_append_assertion(
        self, fake_time, done_reply, readable, expected_status,
    ):
        rows = [[_label("Ready")]]
        llm = _ScriptedLLM([done_reply, done_reply])

        result = _agent(llm, rows, assert_on_done=True, readable=readable).run("Check ready")

        assert result.status == expected_status
        assert result.successful_steps == []
