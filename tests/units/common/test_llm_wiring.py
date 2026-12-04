import types
from unittest.mock import MagicMock


from optics_framework.common.config_handler import Config
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.nl_agent import AgentStep, AgentResult, ExecResult, NaturalLanguageAgent
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.engines.llm_models import anthropic, openai
from optics_framework.helper.live import LiveController
from optics_framework.common.error import OpticsError, Code
from tests.units.fakes import given


def _bare_controller():
    """A LiveController shell that skips the heavy __init__ (no device/session)."""
    ctrl = LiveController.__new__(LiveController)
    ctrl.recorded = []
    ctrl.saved = True
    ctrl._nl_available = None
    ctrl._action_keyword = MagicMock()
    ctrl._nl_new_elements = {}
    ctrl._agent_elements = set()
    return ctrl


class _FakeStrategyManager:
    def __init__(self, result=None, elements_result=None):
        self._result = result
        self._elements_result = elements_result
        self.compact_arg = None
        # screen_elements() decodes the PNG it is handed instead of taking a second
        # screenshot -- kept as a spy so tests can assert it is never called.
        self.capture_screenshot = MagicMock(name="capture_screenshot")

    def capture_pagesource(self):
        return given(self._result)

    def get_interactive_elements(self, filter_config=None, compact=False):
        self.compact_arg = compact
        return given(self._elements_result)


def _ps_controller(strategy_result):
    ctrl = LiveController.__new__(LiveController)
    ctrl._action_keyword = types.SimpleNamespace(
        strategy_manager=_FakeStrategyManager(strategy_result)
    )
    return ctrl


_PS_XML = (
    "<hierarchy class='hierarchy'>"
    "<android.widget.EditText class='android.widget.EditText' text='gullak' "
    "resource-id='com.sonyliv:id/search_edit_text' clickable='true' bounds='[26,162][1054,293]'/>"
    "</hierarchy>"
)


class TestControllerPageSource:
    def test_returns_stripped_source(self):
        ctrl = _ps_controller((_PS_XML, "ts"))
        out = ctrl.page_source()
        assert out
        assert "search_edit_text" in out
        assert "EditText" in out
        assert 'text="gullak"' in out


class FakeAgent:
    """Drives the on_step adapter then returns a scripted AgentResult."""

    def __init__(self, result, emit_steps):
        self._result = result
        self._emit_steps = emit_steps

    def run(self, instruction, on_step=None, should_abort=None):
        if on_step is not None:
            for step in self._emit_steps:
                on_step(step)
        return self._result


def _keyword_step(keyword, params, ok=True):
    """A decision emission (observation None) is followed by an executed emission."""
    decision = AgentStep(thought=f"do {keyword}", action="keyword", keyword=keyword, params=params)
    executed = AgentStep(
        thought=f"do {keyword}", action="keyword", keyword=keyword, params=params,
        observation="PASS" if ok else "FAIL",
        exec_result=ExecResult(ok=ok, strategy="OCR", elapsed=0.2, message=None if ok else "boom"),
    )
    return decision, executed


class TestRunNaturalLanguage:

    def test_failed_run_does_not_record(self, monkeypatch):
        ctrl = _bare_controller()
        d1, e1 = _keyword_step("press_element", ["A"], ok=False)
        result = AgentResult(status="failed", successful_steps=[], message="Too many failures.")
        monkeypatch.setattr(ctrl, "_get_nl_agent", lambda: FakeAgent(result, [d1, e1]))

        summary = ctrl.run_natural_language("do it", on_step=lambda s: None)
        assert summary.status == "FAIL"
        assert ctrl.recorded == []
        assert ctrl.saved is True

    def test_escalation_uses_the_first_working_engine_settings(self, monkeypatch):
        # Exercise both real engine constructors, with no SDK or server required.
        monkeypatch.setattr(anthropic, "anthropic_sdk", None)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: types.SimpleNamespace(**kwargs))
        config = Config(
            llm_models=[
                {"anthropic": {"enabled": True, "capabilities": {"model": "cloud-model"}}},
                {"openai": {"enabled": True, "url": "http://localhost:11434/v1", "capabilities": {
                    "model": "local-model", "max_tokens": 345,
                }}},
            ],
            nl_agent={"escalation_model": "local-escalation-model"},
        )
        ctrl = _bare_controller()
        ctrl._nl_agent = None
        ctrl.config = config
        ctrl.keyword_map = {}
        ctrl.session = types.SimpleNamespace(config=config, event_sdk=None)
        ctrl.session.optics = OpticsBuilder(ctrl.session).add_llm([
            {name: details.model_dump() for name, details in entry.items()}
            for entry in config.llm_models
        ])

        agents = []

        def run_offline(agent, *_args, **_kwargs):
            agents.append(agent)
            return AgentResult(status="done", successful_steps=[], message="OK")

        monkeypatch.setattr(NaturalLanguageAgent, "run", run_offline)
        result = ctrl.run_natural_language("do it", on_step=lambda _: None)

        assert result.status == "PASS", result.message
        (agent,) = agents
        assert agent.llm.active_instance.model_name == "local-model"
        assert isinstance(agent.escalation_llm, openai.OpenAILLM)
        assert agent.escalation_llm.model_name == "local-escalation-model"
        assert agent.escalation_llm.client.base_url == "http://localhost:11434/v1"
        assert agent.escalation_llm.max_tokens == 345
        assert config.llm_models[1]["openai"].capabilities["model"] == "local-model"

    def test_empty_escalation_model_uses_primary_fallback(self, monkeypatch):
        ctrl = _bare_controller()
        ctrl._nl_agent = None
        ctrl.config = Config()
        ctrl.keyword_map = {}
        llm = InstanceFallback([types.SimpleNamespace()])
        ctrl.session = types.SimpleNamespace(optics=types.SimpleNamespace(get_llm=lambda: llm))

        def run_offline(agent, *_args, **_kwargs):
            assert agent.llm is llm
            assert agent.escalation_llm is None
            return AgentResult(status="done", successful_steps=[], message="OK")

        monkeypatch.setattr(NaturalLanguageAgent, "run", run_offline)
        summary = ctrl.run_natural_language("do it", on_step=lambda _: None)

        assert summary.status == "PASS", summary.message

    def test_no_llm_engine_surfaces_actionable_message(self, monkeypatch):
        ctrl = _bare_controller()

        def _raise():
            raise OpticsError(Code.E0501, message="No LLM engine enabled. Enable a 'gemini' entry under llm_models in config.yaml.")

        monkeypatch.setattr(ctrl, "_get_nl_agent", _raise)
        summary = ctrl.run_natural_language("do it", on_step=lambda s: None)
        assert summary.status == "FAIL"
        assert "llm_models" in (summary.message or "")
