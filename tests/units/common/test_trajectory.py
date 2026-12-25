import asyncio
import json
import time
from datetime import datetime


from optics_framework.common import trajectory
from optics_framework.common.agent_core import Action, AgentSession, keyword_catalog
from optics_framework.common.error import Code, OpticsError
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
        if step["source"] not in ("user", "agent", "system"):
            problems.append(f"step {i} has source {step['source']}")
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
    document = trajectory.session_document(session.steps, "s1", "mcp", secrets=("agent", "call-1-1"))
    path = trajectory.write(document, tmp_path / "trace", tmp_path)
    document = json.loads(path.read_text())

    assert document["schema_version"] == "ATIF-v1.8"
    assert _atif_problems(document) == []


def test_a_step_exports_only_the_calls_that_ran():
    screen = _Screen()
    screen.rows.append(_row("Title", "text_field", act=("tap", "input")))
    session = _session(screen)

    async def clearing_fails(keyword):
        if keyword == "clear_element_text":
            raise OpticsError(Code.E0401, message="the field would not clear")
    screen.outcome = clearing_fails
    asyncio.run(session.act(Action("type", target="Title", text="Lunch", clear_first=True)))
    (step,) = trajectory.session_document(session.steps, "s1", "mcp")["steps"]

    assert [call["function_name"] for call in step["tool_calls"]] == ["clear_element_text"]
    assert step["observation"]["results"][0]["content"].startswith("FAIL")


def _make_png(width=40, height=40, color=(200, 100, 50)):
    import io
    from PIL import Image
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_redact_screenshot_blacks_out_secret_bounds():
    import io
    from types import SimpleNamespace
    from PIL import Image

    png = _make_png(40, 40, (200, 100, 50))
    secret_row = SimpleNamespace(secret=True, act=("tap", "input"), bounds=(5, 5, 20, 20), rid="", cls="text_field")
    public_row = SimpleNamespace(secret=False, act=("tap",), bounds=(25, 25, 35, 35), rid="", cls="button")
    snap = SimpleNamespace(all_rows=(secret_row, public_row))

    redacted = trajectory.redact_screenshot(png, snap)
    assert redacted is not None
    out = Image.open(io.BytesIO(redacted))
    assert out.getpixel((10, 10)) == (0, 0, 0)
    assert out.getpixel((30, 30)) == (200, 100, 50)


def test_redact_screenshot_omits_image_when_secret_has_no_bounds():
    from types import SimpleNamespace

    png = _make_png()
    secret_row = SimpleNamespace(secret=True, act=("tap", "input"), bounds=None, rid="", cls="text_field")
    snap = SimpleNamespace(all_rows=(secret_row,))

    assert trajectory.redact_screenshot(png, snap) is None


def test_redact_screenshot_omits_image_when_secret_has_degenerate_bounds():
    from types import SimpleNamespace

    png = _make_png()
    secret_row = SimpleNamespace(secret=True, act=("tap", "input"), bounds=(10, 10, 10, 20), rid="", cls="text_field")
    snap = SimpleNamespace(all_rows=(secret_row,))

    assert trajectory.redact_screenshot(png, snap) is None


def test_redact_screenshot_fails_closed_on_invalid_png():
    from types import SimpleNamespace

    snap = SimpleNamespace(all_rows=())
    assert trajectory.redact_screenshot(b"not-a-png", snap) is None
    assert trajectory.redact_screenshot(b"", snap) is None


def test_builder_keeps_screenshots_off_by_default():
    from types import SimpleNamespace

    builder = trajectory.Builder()
    png = _make_png()
    builder.agent("tap Login", [("press_element", {"element": "Login"})], "ok", 1.0)
    doc = builder.document("s1", "mcp")
    assert doc["extra"] == trajectory.CONTENT_NOTE
    assert "extra" not in doc["steps"][0]["observation"]["results"][0]

    # Direct caller passing raw PNG without snapshot fails closed (omits image).
    builder_no_snap = trajectory.Builder()
    builder_no_snap.agent("tap Login", [("press_element", {"element": "Login"})], "ok", 1.0, screenshot_png=png)
    doc_no_snap = builder_no_snap.document("s1", "mcp", include_screenshots=True)
    assert "extra" not in doc_no_snap["steps"][0]["observation"]["results"][0]

    # With snapshot, image is redacted and preserved verbatim.
    secret_row = SimpleNamespace(secret=True, act=("tap", "input"), bounds=(5, 5, 20, 20), rid="", cls="text_field")
    snap = SimpleNamespace(all_rows=(secret_row,))
    builder_with_img = trajectory.Builder()
    builder_with_img.agent(
        "tap Login", [("press_element", {"element": "Login"})], "ok", 1.0,
        screenshot_png=png, screenshot_snap=snap,
    )
    doc_with_img = builder_with_img.document("s1", "mcp", include_screenshots=True)
    assert doc_with_img["extra"] == trajectory.CONTENT_NOTE_WITH_SCREENSHOTS
    url = doc_with_img["steps"][0]["observation"]["results"][0]["extra"]["screenshot"]
    assert url.startswith("data:image/png;base64,")

    # Even a 1-char secret matching base64 alphabet must not corrupt the screenshot data URL.
    doc_masked = builder_with_img.document("s1", "mcp", secrets=("a",), include_screenshots=True)
    assert doc_masked["steps"][0]["observation"]["results"][0]["extra"]["screenshot"] == url
