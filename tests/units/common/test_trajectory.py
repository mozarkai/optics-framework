import asyncio
import json
import time
from datetime import datetime

import pytest

from optics_framework.common import trajectory
from optics_framework.common.agent_core import Action, AgentSession, keyword_catalog
from optics_framework.common.error import OpticsError
from optics_framework.helper import mcp_server


def _row(text, cls, act=("tap",)):
    return {"text": text, "act": list(act), "bounds": [0, 0, 10, 10], "loc": f'//{cls}[@name="{text}"]', "extra": {"class": cls}}


class _Screen:
    """A screen of rows; ``outcome`` decides what each keyword does, so a step can fail or heal inside its keyword."""

    def __init__(self):
        self.rows = [_row("Calendar", "window"), _row("Add Event", "button")]
        self.outcome = None

    async def read(self, _png):
        return [dict(row, extra=dict(row["extra"])) for row in self.rows]

    async def run(self, keyword, params):
        if self.outcome:
            await self.outcome(keyword)
        return None, "XPath"


def _session(screen):
    return AgentSession(screen.read, screen.run, keyword_catalog(mcp_server._keyword_functions(), coordinates=True))


def _heal(intent="press_element Login", ok=True):
    turn = trajectory.HealTurn("scroll to reveal it", time.time(), "scroll", ("down",), ok=True, screen="screen s1 · 1 row")
    return trajectory.heal_document(intent, ok, "Healed." if ok else "Model gave up.", [turn], time.time())


def test_a_heal_that_runs_on_a_worker_thread_still_reaches_its_step():
    screen = _Screen()
    session = _session(screen)

    async def heals_in_a_thread(_keyword):
        await asyncio.to_thread(trajectory.report_heal, _heal())
    screen.outcome = heals_in_a_thread

    asyncio.run(session.act(Action("tap", target="Add Event")))

    assert len(session.steps[0].heals) == 1


def test_each_heal_turn_shows_what_its_action_left_on_the_screen():
    first = trajectory.HealTurn("the list hides it", 1.0, "scroll", ("down",), ok=True, screen="screen a · before")
    second = trajectory.HealTurn("now it shows", 2.0, "press_element", ("Login",), ok=True, screen="screen b · after scroll")

    document = trajectory.heal_document("press_element Sign in", True, "Healed.", [first, second], 0.5)
    intent, scroll, press, end = document["steps"]

    assert intent["source"] == "user"
    assert "screen a · before" in intent["message"]
    assert scroll["reasoning_content"] == "the list hides it"
    assert scroll["observation"]["results"][0]["content"] == "PASS\nscreen b · after scroll"
    assert press["tool_calls"][0]["arguments"] == {"params": ["Login"]}
    assert (end["message"], end["observation"]["results"][0]["content"]) == ("healed", "Healed.")


AGENT_ONLY = ("model_name", "reasoning_effort", "reasoning_content", "tool_calls", "metrics", "llm_call_count")


def _atif_problems(document):
    """The ATIF-v1.8 rules a reader checks: sequential ids, resolvable call and subagent refs, agent-only fields."""
    problems, referenced = [], set()
    for i, step in enumerate(document["steps"], 1):
        if step["step_id"] != i:
            problems.append(f"step {i} has id {step['step_id']}")
        datetime.fromisoformat(step["timestamp"])
        if step["source"] != "agent":
            problems += [f"step {i} is {step['source']} with {name}" for name in AGENT_ONLY if name in step]
        calls = {call["tool_call_id"] for call in step.get("tool_calls", [])}
        for result in step.get("observation", {}).get("results", []):
            if result.get("source_call_id") not in calls | {None}:
                problems.append(f"step {i} answers an unknown call {result['source_call_id']}")
            referenced |= {ref["trajectory_id"] for ref in result.get("subagent_trajectory_ref", [])}
    embedded = [sub["trajectory_id"] for sub in document.get("subagent_trajectories", [])]
    if len(set(embedded)) != len(embedded) or set(embedded) != referenced:
        problems.append(f"embedded {embedded} but referenced {sorted(referenced)}")
    return problems + [p for sub in document.get("subagent_trajectories", []) for p in _atif_problems(sub)]


def test_the_written_document_keeps_the_atif_rules(tmp_path):
    screen = _Screen()
    session = _session(screen)

    async def heals(_keyword):
        trajectory.report_heal(_heal(ok=False))
    screen.outcome = heals
    asyncio.run(session.act(Action("tap", target="Add Event")))
    asyncio.run(session.check(["Calendar"]))
    path = trajectory.write(trajectory.session_document(session.steps, "s1", "mcp"), tmp_path / "trace", tmp_path)
    document = json.loads(path.read_text())

    assert document["schema_version"] == "ATIF-v1.8"
    assert _atif_problems(document) == []


def test_an_export_folder_outside_its_root_is_refused(tmp_path):
    with pytest.raises(OpticsError):
        trajectory.write({"steps": []}, tmp_path.parent / "elsewhere", tmp_path)
