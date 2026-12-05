from types import SimpleNamespace

import pytest

from optics_framework.api.app_management import AppManagement
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.nl_agent import NaturalLanguageAgent
from optics_framework.common.session_logs import log_record
from optics_framework.engines.llm_models import gemini
from tests.units.fakes import ScriptedModel


class TestGeminiMissingDependency:
    def test_instantiation_without_extra_raises_e0601(self, monkeypatch):
        monkeypatch.setattr(gemini, "genai", None)
        monkeypatch.setattr(gemini, "_IMPORT_ERROR", ImportError("No module named 'google'"))
        with pytest.raises(OpticsError) as exc_info:
            gemini.GeminiLLM({"capabilities": {}})
        assert exc_info.value.code == Code.E0601
        assert "optics-framework[gemini]" in exc_info.value.message


def _log_rows_in_next_prompt(messages):
    """The lines under LAST STEP in the prompt after the agent ran Get Logs over ``messages``."""
    keywords = AppManagement.__new__(AppManagement)
    keywords.driver = SimpleNamespace(read_logs=lambda since_last_call: [
        log_record("console", level, message) for level, message in messages
    ])
    model = ScriptedModel(
        {"thought": "Read the logs.", "action": "keyword", "keyword": "get_logs"},
        {"thought": "The checkout failed.", "action": "fail"},
    )
    agent = NaturalLanguageAgent(
        model, lambda: b"", lambda png: [], lambda keyword, params: (keywords.get_logs(**params), None),
        {"get_logs": keywords.get_logs},
    )

    agent.run("why did checkout fail")

    last_step = model.prompts[1].split("LAST STEP: ", 1)[1].split("\nHISTORY:", 1)[0]
    return last_step.splitlines()[1:]


def test_the_agent_reads_the_lines_get_logs_fetched_in_its_next_prompt():
    rows = _log_rows_in_next_prompt([("info", "cart loaded"), ("error", "checkout failed")])

    assert rows == ["2 log lines, oldest first", "  info console: cart loaded", "  error console: checkout failed"]


@pytest.mark.parametrize(("messages", "heading", "newest"), [
    pytest.param(
        [("error", "checkout failed " * 120)], "1 log lines, oldest first", "  error console: checkout failed checkout",
        id="one-line-longer-than-the-room-is-cut",
    ),
    pytest.param(
        [("info", f"cart step {n} " * 5) for n in range(60)] + [("error", "checkout failed")],
        "61 log lines, oldest first; the newest ", "  error console: checkout failed",
        id="many-lines-keep-the-newest",
    ),
])
def test_the_log_lines_in_the_agents_prompt_fit_its_room(messages, heading, newest):
    rows = _log_rows_in_next_prompt(messages)

    assert len("\n".join(rows)) <= 1500
    assert rows[0].startswith(heading)
    assert rows[-1].startswith(newest)
    assert rows[-1].endswith("…") == (len(messages) == 1)
