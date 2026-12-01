"""A session exported as an ATIF trajectory: the document's shape, its screens and its redactions."""
import json
from pathlib import Path

from optics_framework.common.trajectory import (
    NATURAL_LANGUAGE,
    REDACTED,
    SCHEMA_VERSION,
    TraceEntry,
    build_trajectory,
    mask,
    write_trajectory,
)

WHEN = "2026-12-01T10:00:00+05:30"


def _png(folder: Path, name: str = "screen.png") -> Path:
    path = folder / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    return path


def _entries(screen: Path | None = None) -> list[TraceEntry]:
    return [
        TraceEntry(WHEN, instruction="sign in as the demo user", origin=NATURAL_LANGUAGE),
        TraceEntry(WHEN, "press_element", ["${login}"], True, elapsed=0.4, origin=NATURAL_LANGUAGE,
                   thought="The login button is on the home screen", screen=screen),
        TraceEntry(WHEN, "enter_text", ["${password}", "hunter22hunter"], False, error="field not found hunter22hunter"),
    ]


def test_each_keyword_is_one_agent_step_with_one_tool_call_and_its_result():
    document = build_trajectory(_entries(), "session-1", "1.0.0", set())
    assert document["schema_version"] == SCHEMA_VERSION
    assert [step["step_id"] for step in document["steps"]] == [1, 2, 3]
    assert [step["source"] for step in document["steps"]] == ["user", "agent", "agent"]
    press = document["steps"][1]
    call = press["tool_calls"][0]
    assert (call["function_name"], call["arguments"]) == ("press_element", {"params": ["${login}"]})
    assert press["observation"]["results"][0]["source_call_id"] == call["tool_call_id"]
    assert press["message"] == "The login button is on the home screen"


def test_a_failed_keyword_says_so_in_its_observation():
    failed = build_trajectory(_entries(), "s", "1", set())["steps"][2]
    text = failed["observation"]["results"][0]["content"][0]["text"]
    assert text.startswith("failed in 0.00s: field not found")
    assert failed["extra"]["ok"] is False


def test_secrets_are_redacted_everywhere_they_appear():
    document = build_trajectory(_entries(), "s", "1", {"hunter22hunter"})
    assert "hunter22hunter" not in json.dumps(document)
    assert REDACTED in json.dumps(document)


def test_mask_leaves_other_values_and_empty_secrets_alone():
    assert mask("abc", {""}) == "abc"
    assert mask(None, {"abc"}) is None
    assert mask("abcabc", {"abc", "abcabc"}) == REDACTED


def test_the_screen_after_a_keyword_is_copied_into_the_export_and_referred_to_by_a_relative_path(tmp_path):
    screen = _png(tmp_path)
    result = write_trajectory(_entries(screen), str(tmp_path / "out"), "session-1", "1.0.0", set())
    document = json.loads(Path(result.path).read_text(encoding="utf-8"))
    image = document["steps"][1]["observation"]["results"][0]["content"][1]
    assert image == {"type": "image", "source": {"media_type": "image/png", "path": "screens/step-0002.png"}}
    assert (tmp_path / "out" / image["source"]["path"]).is_file()
    assert (result.steps, result.screens) == (3, 1)


def test_a_missing_screen_file_leaves_the_step_without_an_image(tmp_path):
    entries = _entries(tmp_path / "gone.png")
    result = write_trajectory(entries, str(tmp_path / "out"), "s", "1", set())
    assert result.screens == 0
    assert not (tmp_path / "out" / "screens").exists()
