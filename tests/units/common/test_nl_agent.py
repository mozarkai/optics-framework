from lxml import etree
import pytest

from optics_framework.common import utils
from optics_framework.common.agent_core import Recorder
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.nl_agent import NaturalLanguageAgent
from optics_framework.common.screen_snapshot import RefTable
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


def _agent(
    llm,
    rows_ref,
    *,
    assert_on_done=False,
    curate_on_done=False,
    readable=True,
    strict_element_match=False,
    after_label="Saved",
):
    def runner(keyword, params):
        if keyword == "press_element":
            target = params.get("element")
            if target == '//button[@id="go"]' or (isinstance(target, list) and '//button[@id="go"]' in target):
                rows_ref[0] = [_btn("Go", "go"), _label(after_label)]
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
        strict_element_match=strict_element_match,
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
        ("replies", "readable", "expected_status", "expected_steps", "expected_note"),
        [
            (
                [
                    {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1"},
                    {"last_step": "pass", "thought": "Done", "action": "done"},
                ],
                True,
                "done_unverified",
                [("press_element", ["${go_button}"])],
                "no expectations",
            ),
            (
                [
                    {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1"},
                    {"last_step": "pass", "thought": "Done", "action": "done", "expect_absent": ["Loading"]},
                ],
                True,
                "done",
                [("press_element", ["${go_button}"])],
                "absent checks",
            ),
            (
                [{"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]}],
                False,
                "done_unverified",
                [],
                "snapshot unavailable",
            ),
        ],
        ids=["no_expectations", "only_expect_absent", "no_snapshot"],
    )
    def test_done_without_recordable_present_does_not_fail_or_append_assertion(
        self, fake_time, replies, readable, expected_status, expected_steps, expected_note,
    ):
        rows = [[_btn("Go", "go")]]
        llm = _ScriptedLLM([*replies, replies[-1]])

        result = _agent(llm, rows, assert_on_done=True, readable=readable).run("Complete goal")

        assert result.status == expected_status
        assert result.successful_steps == expected_steps
        assert any(expected_note in note and "not record" in note for note in result.notes)

    def test_partial_row_expect_present_appends_when_not_strict_and_warns_when_strict(self, fake_time):
        replies = [
            {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1"},
            {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Purchase Complete"]},
        ]
        non_strict = _agent(
            _ScriptedLLM(replies),
            [[_btn("Go", "go")]],
            assert_on_done=True,
            strict_element_match=False,
            after_label="Purchase Complete – Order #4821",
        ).run("Finish checkout")

        assert non_strict.status == "done"
        assert non_strict.successful_steps == [
            ("press_element", ["${go_button}"]),
            ("assert_presence", ["Purchase Complete", "rule=all"]),
        ]
        assert non_strict.notes == []

        strict = _agent(
            _ScriptedLLM(replies),
            [[_btn("Go", "go")]],
            assert_on_done=True,
            strict_element_match=True,
            after_label="Purchase Complete – Order #4821",
        ).run("Finish checkout")

        assert strict.status == "done"
        assert strict.successful_steps == [("press_element", ["${go_button}"])]
        assert strict.notes == ['"Purchase Complete" is not the whole text of a row, so it was not recorded']

    def test_pipe_in_expected_label_stays_single_locator_on_replay(self):
        snap = RefTable().snapshot([_label("Pay | $50"), _label("Receipt")])
        recorder = Recorder(_keywords())

        recorder.add_check(1, ["Pay | $50"], [], snap)

        assert len(recorder.steps) == 1
        keyword, tokens = recorder.steps[0]
        assert keyword == "assert_presence"
        split = utils.split_locators(tokens[0])
        assert len(split) == 1
        assert utils.determine_element_type(split[0]) == "XPath"
        assert utils.xpath_problem(split[0]) is None
        assert "Pay | $50" in split[0]
        assert not utils.is_native_xpath(split[0])
        assert not utils.is_dom_only_xpath(split[0])

        recorder_multi = Recorder(_keywords())
        recorder_multi.add_check(1, ["Pay | $50", "Receipt"], [], snap)
        multi = utils.split_locators(recorder_multi.steps[0][1][0])
        assert len(multi) == 2
        assert multi[1] == "Receipt"

    def test_tree_pipe_label_uses_exact_xpath_when_strict_and_contains_when_not_strict(self):
        spaced = "Paid   |  Complete"
        exact = "Paid | Complete"
        snap = RefTable().snapshot([_label(spaced)])
        rec_loose = Recorder(_keywords())
        rec_strict = Recorder(_keywords())
        rec_ref_strict = Recorder(_keywords())

        rec_loose.add_check(1, [spaced], [], snap, strict=False)
        rec_strict.add_check(1, [spaced], [], snap, strict=True)
        rec_ref_strict.add_check(1, ["e1"], [], snap, strict=True)

        loose_parts = utils.split_locators(rec_loose.steps[0][1][0])
        strict_parts = utils.split_locators(rec_strict.steps[0][1][0])
        ref_strict_parts = utils.split_locators(rec_ref_strict.steps[0][1][0])
        assert len(loose_parts) == 1
        assert len(strict_parts) == 1
        assert strict_parts == ref_strict_parts

        loose_xp, strict_xp = loose_parts[0], strict_parts[0]
        assert "contains(normalize-space()," in loose_xp
        assert "contains(normalize-space(.)," in loose_xp
        assert "normalize-space() =" in strict_xp
        assert "@*[normalize-space(.) =" in strict_xp
        assert "contains(" not in strict_xp
        assert utils.xpath_problem(strict_xp) is None

        dom = etree.fromstring(
            "<div>"
            "<button>Not Paid  |  Complete</button><button>Paid    | Complete</button>"
            "<span aria-label='  Not Paid |   Complete  '/><span aria-label='  Paid   |   Complete  '/>"
            "</div>"
        )
        assert len(dom.xpath(loose_xp)) == 4
        strict_hits = dom.xpath(strict_xp)
        assert len(strict_hits) == 2
        assert [" ".join((el.text or el.get("aria-label") or "").split()) for el in strict_hits] == [exact, exact]
