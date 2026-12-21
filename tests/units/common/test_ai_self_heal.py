import http.server
import json
import threading
from types import SimpleNamespace

import pytest

from optics_framework.api.keywords import build_keywords
from optics_framework.common import test_context
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData, ModuleData
from tests.units.fakes import Node, Phone, PhoneBuilder, ScriptedModel, phone_keywords

LOGIN = (50, 90)
SCROLL_DOWN = {"action": "keyword", "keyword": "scroll", "params": ["down"], "completed": False, "reason": "reveal"}
PRESS_LOGIN = {"action": "keyword", "keyword": "press_element", "params": ["Login"], "completed": True, "reason": "press it"}
HOLD_LOGIN = {"action": "keyword", "keyword": "long_press_element", "params": ["Login", "2"], "completed": True, "reason": "hold it"}


def below_the_fold():
    return Phone([Node("Welcome", (50, 10))], below=[Node("Login", LOGIN)])


class TestPressElement:
    def test_a_heal_that_scrolls_to_the_element_and_presses_it(self, tmp_path):
        phone = below_the_fold()
        phone_keywords(phone, tmp_path, llm=ScriptedModel(SCROLL_DOWN, PRESS_LOGIN)).action_keyword.press_element("Sign in")
        assert (phone.swipes, phone.taps) == (["down"], [LOGIN])

    def test_a_heal_hands_each_turn_to_the_surface_collecting_trajectories(self, tmp_path):
        heals = HealRecord(keep_trajectories=True)
        keywords = phone_keywords(below_the_fold(), tmp_path, llm=ScriptedModel(SCROLL_DOWN, PRESS_LOGIN), heals=heals)
        named = test_context.element_names.set({"Sign in": "login_button"})
        try:
            keywords.action_keyword.press_element("Sign in")
        finally:
            test_context.element_names.reset(named)
        heal, = heals.take_trajectories()
        turns = [step for step in heal["steps"] if step.get("tool_calls")]

        assert heal["extra"] == {"intent": "press_element Sign in (login_button)", "healed": True}
        assert [t["tool_calls"][0]["function_name"] for t in turns] == ["scroll", "press_element"]
        assert [t["reasoning_content"] for t in turns] == ["reveal", "press it"]

    def test_a_heal_that_gives_up_is_kept_for_the_trajectory_too(self, tmp_path):
        stale = {"action": "keyword", "keyword": "press_element", "target": "e999", "params": [], "reason": "try e999"}
        model = ScriptedModel(stale, {"action": "give_up", "reason": "no login on this screen"})
        heals = HealRecord(keep_trajectories=True)
        keywords = phone_keywords(Phone([Node("Welcome", (50, 10))]), tmp_path, llm=model, heals=heals)
        with pytest.raises(OpticsError):
            keywords.action_keyword.press_element("Sign in")
        heal, = heals.take_trajectories()
        unbound, gave_up = heal["steps"][1:3]

        assert heal["extra"]["healed"] is False
        assert "tool_calls" not in unbound
        assert "e999" in unbound["message"]
        assert unbound["observation"]["results"][0]["content"].startswith("FAIL")
        assert gave_up["reasoning_content"] == "no login on this screen"

    def test_an_llm_that_cannot_be_built_leaves_the_step_to_fail_unhealed(self, tmp_path):
        keywords = phone_keywords(below_the_fold(), tmp_path, llm=ImportError("the gemini extra is not installed"))
        with pytest.raises(OpticsError) as caught:
            keywords.action_keyword.press_element("Sign in")
        assert caught.value.code == Code.E0201


class TestLongPressElement:
    def test_a_heal_that_scrolls_to_the_element_and_holds_it(self, tmp_path):
        phone = below_the_fold()
        action = phone_keywords(phone, tmp_path, llm=ScriptedModel(SCROLL_DOWN, HOLD_LOGIN)).action_keyword
        action.long_press_element("Sign in", duration="2")
        assert (phone.swipes, phone.holds) == (["down"], [(LOGIN, 2.0)])


def suggested(heals):
    return [step["keyword"] for step in heals.pop()["suggested_steps"]]


class TestRecordingCleanup:
    def test_without_a_decision_model_the_session_llm_keeps_the_steps_it_names(self, tmp_path):
        llm, heals = ScriptedModel(SCROLL_DOWN, PRESS_LOGIN, {"keep": [2], "reason": "the scroll only revealed Login"}), HealRecord()
        action = phone_keywords(below_the_fold(), tmp_path, llm=llm, heals=heals).action_keyword

        action.press_element("Sign in")

        assert suggested(heals) == ["press_element"]
        assert "CANDIDATE STEPS" in llm.prompts[2]

    def test_a_cleanup_engine_in_the_config_decides_over_its_api_with_the_steps_as_options(self, tmp_path, chat_server):
        pytest.importorskip("openai", reason="the OpenAI provider extra is required")
        chat_server.reply = {"chosen": ["2"], "reason": "the scroll only revealed Login"}
        config = Config(
            execution_output_path=str(tmp_path), ai_self_heal=True,
            llm_models=[{"openai": {"enabled": True, "url": f"http://127.0.0.1:{chat_server.server_port}/v1",
                                    "capabilities": {"model": "large-model", "timeout_s": 10}}}],
            decision_models={"features": {"recording_cleanup": {"engine": "openai", "model": "small-model"}}},
        )
        llm, heals = ScriptedModel(SCROLL_DOWN, PRESS_LOGIN), HealRecord()
        action = keywords_on(below_the_fold(), config, llm, heals).action_keyword

        action.press_element("Sign in")

        assert suggested(heals) == ["press_element"]
        assert len(llm.prompts) == 2
        [request] = chat_server.requests
        assert request["model"] == "small-model"
        options = request["response_format"]["json_schema"]["schema"]["properties"]["chosen"]
        assert options["items"]["enum"] == ["1", "2", "none"]


def keywords_on(phone, config, llm, heals):
    """The keywords of a session with ``config`` on ``phone``, with ``llm`` as its LLM and ``heals`` as its heal record."""
    optics = PhoneBuilder(phone, config, llm)
    optics.session = SimpleNamespace(optics=optics, modules=ModuleData(modules={}), elements=ElementData(),
                                     config_handler=ConfigHandler(config))
    return build_keywords(optics.session, heals=heals)


class _ChatCompletions(http.server.BaseHTTPRequestHandler):
    """An OpenAI-compatible endpoint that answers every completion with the server's ``reply`` as JSON content."""

    def do_POST(self):
        self.server.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        body = json.dumps({
            "id": "chat-1", "object": "chat.completion", "created": 0, "model": "served",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(self.server.reply)}}],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def chat_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ChatCompletions)
    server.requests, server.reply = [], None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()
