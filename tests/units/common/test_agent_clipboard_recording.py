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
_MESSAGE_ROWS = [
    {"text": text, "act": [], "bounds": [0, top, 10, top + 10], "extra": {"class": "p", "id": rid}, "loc": f"css=#{rid}"}
    for top, rid, text in ((20, "message", "Check your details"), (40, "password-error", "Too short"))
]
# A disabled password field: no actions, but the page still holds its value.
_DISABLED_PASSWORD_ROW = {
    "text": "Account number", "act": [], "bounds": [0, 60, 10, 70], "value": "4821",
    "extra": {"class": "input", "id": "f1", "password": True}, "loc": "css=#f1",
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


# A message of a sign-in page is compared, not typed, so the password field beside it does not make it a secret.
@pytest.mark.parametrize(("element", "expected", "secret"), [
    ("Password", "hunter2", True),
    ("css=#message", "Check your details", False),
    ("css=#password-error", "Too short", False),
    ("css=#f1", "4821", True),
])
def test_assert_text_records_its_expected_value_as_a_secret_only_on_a_password_field(element, expected, secret):
    async def read(png=None):
        return [_PASSWORD_ROW, *_MESSAGE_ROWS, _DISABLED_PASSWORD_ROW]

    async def run(keyword, params):
        return None, None

    async def go():
        session = AgentSession(read, run, {"assert_text": assert_text})
        step = await session.act(
            Action("keyword", keyword="assert_text", params={"element": element, "expected": expected})
        )
        return step, *session.recorder.csv(), list(session.recorder.secrets)

    step, modules_csv, elements_csv, held = asyncio.run(go())

    assert step.ok
    assert step.secret is secret
    assert (expected in modules_csv) is not secret
    assert ("${" + "".join(held) + "}" in modules_csv, REDACTED in elements_csv) == (secret, secret)
    assert expected not in elements_csv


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
