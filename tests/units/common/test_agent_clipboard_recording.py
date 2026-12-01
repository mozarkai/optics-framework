"""Marked clipboard secrets must not land in MCP/agent recordings as clear text."""

import asyncio

import pytest

from optics_framework.common.agent_core import Action, AgentSession, prepare
from optics_framework.common.logging_config import SENSITIVE_PREFIX
from optics_framework.common.screen_snapshot import REDACTED, RefTable

pytestmark = pytest.mark.white_box


def set_clipboard_text(text: str, event_name: str | None = None) -> None:
    return None


def test_a_marked_clipboard_secret_is_recorded_as_a_variable():
    ran: list[tuple[str, dict]] = []

    async def read(png=None):
        return []

    async def run(keyword, params):
        ran.append((keyword, dict(params)))
        return None, None

    async def go():
        session = AgentSession(read, run, {"set_clipboard_text": set_clipboard_text})
        marked = f"{SENSITIVE_PREFIX}invite-token"
        step = await session.act(
            Action("keyword", keyword="set_clipboard_text", params={"text": marked})
        )
        modules_csv, elements_csv = session.recorder.csv()
        held = next(iter(session.recorder.secrets))
        replay = prepare(
            Action(
                "keyword",
                keyword="set_clipboard_text",
                params={"text": "${" + held + "}"},
            ),
            RefTable(),
            {"set_clipboard_text": set_clipboard_text},
            session.recorder.elements,
        )
        return step, modules_csv, elements_csv, list(session.recorder.notes), held, replay

    step, modules_csv, elements_csv, notes, held, replay = asyncio.run(go())
    dumped = modules_csv + elements_csv + "\n".join(notes)

    assert step.ok
    assert step.secret
    assert ran == [("set_clipboard_text", {"text": f"{SENSITIVE_PREFIX}invite-token"})]
    assert "${" + held + "}" in modules_csv
    assert "invite-token" not in dumped
    assert REDACTED in elements_csv
    assert any("ENV:" in note for note in notes)
    assert replay.calls[0].params["text"] == "${" + held + "}"
