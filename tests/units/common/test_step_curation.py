"""Step selection and preservation with deterministic model replies."""

from unittest.mock import AsyncMock

import pytest

from optics_framework.common.agent_core import Action, AgentSession, Call, Prepared, Step
from optics_framework.common.ai_self_heal import AISelfHealHandler, HealContext, HealResult
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.nl_agent import AgentStep, NaturalLanguageAgent, _RunState
from optics_framework.common.screen_snapshot import Verdict
from optics_framework.common.step_curation import curate_steps, curation_prompt
from tests.units.fakes import ScriptedModel


def test_only_successful_steps_are_numbered_in_the_prompt():
    prompt = curation_prompt("Open orders", [
        (True, "Open menu"),
        (False, "Tap an unavailable tab"),
        (True, "Tap orders"),
    ])

    assert prompt.startswith("Open orders\n")
    assert "  1. Open menu\n  - [FAILED, not selectable] Tap an unavailable tab\n  2. Tap orders\n" in prompt


def test_selected_candidates_are_zero_based_unique_and_in_execution_order():
    llm = ScriptedModel({"keep": [3, 1, 3, True, "2", 2.0, 0, -1, 4]})

    assert curate_steps(llm, "recorded steps", 3) == [0, 2]
    assert llm.prompts == ["recorded steps"]


@pytest.mark.parametrize("reply", [
    None,
    [],
    {"keep": "1"},
    {"keep": []},
    {"keep": [False, 0, 3]},
    {"keep": [2, 1]},
    OpticsError(Code.E0401),
    RuntimeError("model unavailable"),
])
def test_curation_keeps_everything_when_there_is_no_useful_subset(reply):
    assert curate_steps(ScriptedModel(reply), "recorded steps", 2) is None


@pytest.mark.parametrize("count", [0, 1])
def test_curation_does_not_call_the_model_for_fewer_than_two_candidates(count):
    llm = ScriptedModel()

    assert curate_steps(llm, "recorded steps", count) is None
    assert llm.prompts == []


@pytest.mark.parametrize(("reply", "expected"), [
    ({"keep": [3, 2]}, [("press_element", ["Orders"]), ("press_element", ["Latest"])]),
    ({"keep": []}, [
        ("press_element", ["Menu"]), ("press_element", ["Orders"]), ("press_element", ["Latest"]),
    ]),
])
def test_nl_candidate_numbers_map_through_failed_steps_to_the_recording(reply, expected):
    llm = ScriptedModel(reply)
    agent = NaturalLanguageAgent(llm, lambda: b"", lambda _: [], lambda *_: (None, None), {})
    session = AgentSession(AsyncMock(), AsyncMock(), {})
    state = _RunState(session, lambda _: None)
    for number, target in enumerate(("Menu", "Unavailable", "Orders", "Latest"), 1):
        ok = target != "Unavailable"
        action = Action("press", target=target)
        prepared = Prepared(action, (Call("press_element", {"element": target}),))
        step = Step(action, ok, Verdict("unknown", (), (), None, False), prepared=prepared)
        session.steps.append(step)
        state.add(AgentStep("", "keyword", target=target, observation="Not found", ran=step))
        if ok:
            session.recorder.add(number, prepared)

    agent._curate("Open the latest order", state)

    assert session.recorder.steps == expected
    assert "[FAILED, not selectable]" in llm.prompts[0]


@pytest.mark.parametrize(("curate", "ok"), [(False, True), (True, False), (True, True)])
def test_self_heal_only_curates_successful_recoveries_when_enabled(curate, ok):
    steps = [("scroll", ["down"]), ("go_back", []), ("press_element", ["Login"])]
    llm = ScriptedModel({"keep": [3, 1]})
    handler = AISelfHealHandler(llm, lambda *_: None, [], curate=curate)

    suggested = handler._finalize_suggested(HealContext("press_element"), HealResult(ok), steps)

    if curate and ok:
        assert suggested == [steps[0], steps[2]]
        assert len(llm.prompts) == 1
    else:
        assert suggested == steps
        assert llm.prompts == []
