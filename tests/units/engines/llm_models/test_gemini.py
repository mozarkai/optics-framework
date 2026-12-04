"""GeminiLLM reply handling, with the google-genai client replaced by a fake that returns the SDK's own types."""
import warnings
from functools import partial
from types import SimpleNamespace

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.llm_models import gemini as gemini_engine

genai_types = pytest.importorskip("google.genai.types", reason="gemini engine tests need the gemini extra")


SCHEMA = {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]}
DONE = '{"action": "done"}'


def _reply(text=None, finish_reason=None, *, finish_message=None, block_reason=None, block_message=None, thoughts=None):
    candidates = None
    if finish_reason is not None:
        parts = [genai_types.Part(text=text)] if text is not None else None
        content = genai_types.Content(role="model", parts=parts)
        with warnings.catch_warnings():  # the SDK warns on a reason it does not list, as a later API may send
            warnings.simplefilter("ignore", UserWarning)
            candidate = genai_types.Candidate(content=content, finish_reason=finish_reason, finish_message=finish_message)
        candidates = [candidate]
    feedback = None
    if block_reason:
        feedback = genai_types.GenerateContentResponsePromptFeedback(
            block_reason=block_reason, block_reason_message=block_message
        )
    usage = genai_types.GenerateContentResponseUsageMetadata(thoughts_token_count=thoughts) if thoughts else None
    return genai_types.GenerateContentResponse(candidates=candidates, prompt_feedback=feedback, usage_metadata=usage)


@pytest.fixture
def fake_models(monkeypatch):
    models = SimpleNamespace(reply=None)
    models.generate_content = lambda **_: models.reply
    monkeypatch.setattr(gemini_engine, "genai", SimpleNamespace(Client=lambda **_: SimpleNamespace(models=models)))
    return models


def _llm(fake_models, reply):
    fake_models.reply = reply
    return gemini_engine.GeminiLLM({"capabilities": {"api_key": "k"}})


@pytest.mark.parametrize("finish_reason", ["STOP", "OTHER", "MAX_TOKENS", "RECITATION", "SPII"])
def test_a_usable_reply_is_used_whatever_the_stop_reason(fake_models, internal_log, finish_reason):
    assert _llm(fake_models, _reply(DONE, finish_reason)).generate_json("hi", SCHEMA) == {"action": "done"}
    logged = [text for level, text in internal_log if level == "WARNING"]
    if finish_reason == "STOP":
        assert logged == []
    else:
        assert any(finish_reason in text for text in logged)


@pytest.mark.parametrize(
    ("reply", "says", "schema"),
    [
        (_reply('{"action": "the screen shows a log', "MAX_TOKENS"), 'the reply; it starts .{"action": "the screen', SCHEMA),
        (_reply(None, "MAX_TOKENS", thoughts=1000), "1000 tokens of it on thinking", SCHEMA),
        (_reply(None, "SAFETY"), r"filter stopped the reply \(SAFETY\)", SCHEMA),
        (_reply('{"action": "type", "text": "jane@exam', "SPII"), r"^(?!.*jane@exam).*\(SPII\)\.$", SCHEMA),
        (_reply('{"action": "the scr', "LANGUAGE"), r"\(LANGUAGE\); it starts '{.action.: .the scr'\.", SCHEMA),
        (_reply('{"action": "type", "text": "jane@exam', "OTHER"), r"^(?!.*jane@exam).*\(OTHER\)\.$", SCHEMA),
        (_reply('{"action": "type", "text": "jane@exam', "A_LATER_REASON"),
         r"^(?!.*jane@exam).*\(A_LATER_REASON\)\.$", SCHEMA),
        (_reply(None, "OTHER", finish_message="Too many tool calls"), "Gemini says: Too many tool calls", SCHEMA),
        (_reply(block_reason="PROHIBITED_CONTENT", block_message="Prompt was blocked"),
         r"blocked the prompt \(PROHIBITED_CONTENT\)\. Gemini says: Prompt was blocked", SCHEMA),
        (_reply(None, "STOP", finish_message="No text was\n generated "),
         r"returned no text \(STOP\)\. Gemini says: No text was generated\.$", SCHEMA),
        (_reply(None, "STOP"), r"returned no text \(STOP\)\.$", SCHEMA),
        (_reply(None, "FINISH_REASON_UNSPECIFIED"), r"returned no text\.$", SCHEMA),
        (_reply(), r"returned no text\.$", SCHEMA),
        (_reply(None, "SAFETY"), r"\(SAFETY\)", None),
    ],
    ids=["output-limit", "thinking-used-the-limit", "safety", "flagged-text-not-shown", "cut-language-quoted",
         "other-text-not-shown", "unlisted-reason-text-not-shown", "finish-message", "prompt-blocked",
         "empty-stop-with-message", "empty-stop", "empty-unspecified-not-named", "no-candidate", "plain-text-filtered"],
)
def test_an_unusable_reply_says_why(fake_models, reply, says, schema):
    llm = _llm(fake_models, reply)
    ask = partial(llm.generate_json, "hi", schema) if schema else partial(llm.generate, "hi")
    with pytest.raises(OpticsError, match=says) as exc_info:
        ask()
    assert exc_info.value.code == Code.E0801
