"""Marked clipboard secrets must not land in MCP/agent recordings as clear text."""

import asyncio

import pytest

from optics_framework.common.agent_core import Action, AgentSession, mask_typed_secret, prepare
from optics_framework.common.logging_config import SENSITIVE_PREFIX
from optics_framework.common.screen_snapshot import REDACTED, RefTable

pytestmark = pytest.mark.white_box

_PASSWORD_ROW = {
    "text": "",
    "act": ["tap", "input"],
    "bounds": [0, 0, 10, 10],
    "extra": {"class": "text_field", "hint": "Password"},
    "loc": '//*[@hint="Password"]',
}


def set_clipboard_text(text: str, event_name: str | None = None) -> None:
    return None


def assert_text(element: str, expected: str, timeout: str = "10", event_name: str | None = None) -> None:
    return None


def press_element(element, repeat="1", offset_x="0", offset_y="0", index="0"):
    return None


def enter_text(element: str, text: str, event_name: str | None = None) -> None:
    return None


# With named elements, an agent's ${name} must name one; the recorded secret counts as one.
def test_a_marked_clipboard_secret_is_recorded_as_a_variable():
    ran: list[tuple[str, dict]] = []

    async def read(png=None):
        return []

    async def run(keyword, params):
        ran.append((keyword, dict(params)))
        return None, None

    async def go():
        session = AgentSession(read, run, {"set_clipboard_text": set_clipboard_text}, {})
        marked = f"{SENSITIVE_PREFIX}invite-token"
        step = await session.act(
            Action("keyword", keyword="set_clipboard_text", params={"text": marked})
        )
        modules_csv, elements_csv = session.recorder.csv()
        held = next(iter(session.recorder.secrets))
        marked_ref = "${" + held + "}"
        replay = prepare(
            Action(
                "keyword",
                keyword="set_clipboard_text",
                params={"text": marked_ref},
            ),
            RefTable(),
            {"set_clipboard_text": set_clipboard_text},
            session.recorder.elements,
        )
        rerun = await session.act(
            Action("keyword", keyword="set_clipboard_text", params={"text": marked_ref})
        )
        return step, modules_csv, elements_csv, list(session.recorder.notes), held, replay, rerun

    step, modules_csv, elements_csv, notes, held, replay, rerun = asyncio.run(go())
    dumped = modules_csv + elements_csv + "\n".join(notes)
    marked = f"{SENSITIVE_PREFIX}invite-token"

    assert step.ok
    assert step.secret
    assert ran == [
        ("set_clipboard_text", {"text": marked}),
        ("set_clipboard_text", {"text": marked}),
    ]
    assert rerun.ok
    assert "${" + held + "}" in modules_csv
    assert "invite-token" not in dumped
    assert REDACTED in elements_csv
    assert any("ENV:" in note for note in notes)
    assert replay.calls[0].params["text"] == "${" + held + "}"


def test_a_plain_clipboard_value_stays_public_when_a_password_field_has_focus():
    async def read(png=None):
        return [_PASSWORD_ROW]

    async def run(keyword, params):
        return None, None

    async def go():
        session = AgentSession(
            read,
            run,
            {"press_element": press_element, "set_clipboard_text": set_clipboard_text},
        )
        await session.act(Action("tap", target="Password"))
        step = await session.act(
            Action("keyword", keyword="set_clipboard_text", params={"text": "public invitation"})
        )
        modules_csv, elements_csv = session.recorder.csv()
        return step, modules_csv, elements_csv

    step, modules_csv, elements_csv = asyncio.run(go())
    assert step.ok
    assert not step.secret
    assert "public invitation" in modules_csv
    assert REDACTED not in elements_csv


def test_assert_text_on_a_password_field_masks_an_unmarked_expected_value():
    async def read(png=None):
        return [_PASSWORD_ROW]

    async def run(keyword, params):
        return None, None

    async def go():
        session = AgentSession(
            read,
            run,
            {"press_element": press_element, "assert_text": assert_text},
        )
        step = await session.act(
            Action(
                "keyword",
                keyword="assert_text",
                params={"element": "Password", "expected": "hunter2"},
            )
        )
        modules_csv, elements_csv = session.recorder.csv()
        held = next(iter(session.recorder.secrets))
        return step, modules_csv, elements_csv, held

    step, modules_csv, elements_csv, held = asyncio.run(go())
    dumped = modules_csv + elements_csv

    assert step.ok
    assert step.secret
    assert "${" + held + "}" in modules_csv
    assert "hunter2" not in dumped
    assert REDACTED in elements_csv


def test_a_clipboard_value_typed_into_a_password_field_earlier_is_recorded_as_a_secret():
    async def read(png=None):
        return []

    async def run(keyword, params):
        return None, None

    async def go():
        session = AgentSession(read, run, {"set_clipboard_text": set_clipboard_text})
        mask_typed_secret("typed-invite-7351")
        step = await session.act(
            Action("keyword", keyword="set_clipboard_text", params={"text": "typed-invite-7351"})
        )
        modules_csv, elements_csv = session.recorder.csv()
        return step, modules_csv + elements_csv

    step, dumped = asyncio.run(go())

    assert step.ok
    assert step.secret
    assert "typed-invite-7351" not in dumped


def test_typing_a_recorded_secret_ref_into_a_password_field_keeps_that_ref():
    ran: list[tuple[str, dict]] = []

    async def read(png=None):
        return [_PASSWORD_ROW]

    async def run(keyword, params):
        ran.append((keyword, dict(params)))
        return None, None

    async def go():
        session = AgentSession(
            read,
            run,
            {
                "press_element": press_element,
                "set_clipboard_text": set_clipboard_text,
                "enter_text": enter_text,
            },
        )
        marked = f"{SENSITIVE_PREFIX}invite-token"
        await session.act(
            Action("keyword", keyword="set_clipboard_text", params={"text": marked})
        )
        held = next(iter(session.recorder.secrets))
        marked_ref = "${" + held + "}"
        await session.act(Action("tap", target="Password"))
        step = await session.act(
            Action("type", target="Password", text=marked_ref)
        )
        modules_csv, elements_csv = session.recorder.csv()
        return step, modules_csv, elements_csv, held, marked, marked_ref, set(session.recorder.secrets)

    step, modules_csv, elements_csv, held, marked, marked_ref, secrets = asyncio.run(go())
    dumped = modules_csv + elements_csv

    assert step.ok
    assert not step.secret
    assert step.typed == marked
    assert any(keyword == "enter_text" and params.get("text") == marked for keyword, params in ran)
    assert marked_ref in modules_csv
    assert secrets == {held}
    assert "invite-token" not in dumped
    assert REDACTED in elements_csv


@pytest.mark.parametrize(
    ("keyword", "expected_acts"),
    [
        ("mock_response", False),
        ("clear_mocks", False),
        ("use_virtual_authenticator", False),
        ("handle_dialogs", False),
        ("press_element", True),
    ],
)
def test_setup_keywords_do_not_mark_acting_or_wait_to_settle_when_screen_stays_same(monkeypatch, keyword, expected_acts):
    from optics_framework.api.action_keyword import ActionKeyword
    from optics_framework.api.keywords import acts
    from optics_framework.common import agent_core

    assert acts(keyword, ActionKeyword) is expected_acts

    sleeps: list[float] = []
    reads = 0

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(agent_core.asyncio, "sleep", fake_sleep)

    async def read(png=None):
        nonlocal reads
        reads += 1
        return [_PASSWORD_ROW]

    async def run(kw, params):
        return None, None

    def setup_stub():
        return None

    async def go():
        session = AgentSession(read, run, {keyword: setup_stub})
        return await session.act(Action("keyword", keyword=keyword, params={}))

    step = asyncio.run(go())
    assert step.ok
    if expected_acts:
        assert len(sleeps) > 0
        assert reads > 2
    else:
        assert sleeps == []
        assert reads == 2
