import csv
import os
from types import SimpleNamespace

import pytest

from optics_framework.common.agent_core import Focus
from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.config_handler import Config, NLAgentConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.helper.live import LiveController, NLRunStatus, SaveConflictError


class _Controller(LiveController):
    def __init__(self, folder: str, elements: ElementData | None = None):
        self.folder_path = folder
        self._artifacts_dir = os.path.join(folder, "no_artifacts")  # absent -> no snapshot
        self.recorded = []
        self.saved = False
        # save() merges these into the project's tracked elements CSV; the flag
        # short-circuits ensure_elements_loaded's own project walk.
        self._elements_loaded = True
        self._agent_elements = set()
        self._secret_names = set()
        self.session = SimpleNamespace(elements=elements if elements is not None else ElementData())


@pytest.fixture
def c(tmp_path):
    return _Controller(str(tmp_path))


def _rows(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_duplicate_test_case_name_raises_conflict(c):
    c.recorded = [("launch_app", [])]
    c.save("Shared TC", "mod_a")

    c.recorded = [("scroll", [])]
    with pytest.raises(SaveConflictError) as exc:
        c.save("Shared TC", "mod_b")
    assert ("test case", "Shared TC") in exc.value.conflicts


@pytest.mark.parametrize(
    "test_case,module,message",
    [("!!!", "mod", "Invalid test case"), ("TC", "@@@", "Invalid module")],
)
def test_invalid_names_are_refused(c, test_case, module, message):
    c.recorded = [("launch_app", [])]
    with pytest.raises(OpticsError) as exc:
        c.save(test_case, module)
    assert exc.value.code == Code.E0501
    assert message in str(exc.value)


def _seed_elements_csv(tmp_path, content: str) -> str:
    """Create the scaffold-convention ``test_data/elements.csv``; returns its path."""
    elements_dir = tmp_path / "test_data"
    elements_dir.mkdir()
    elements_path = elements_dir / "elements.csv"
    elements_path.write_text(content, encoding="utf-8")
    return str(elements_path)


def test_resave_appends_no_duplicate_element_rows(tmp_path):
    elements_path = _seed_elements_csv(tmp_path, "Element_Name,Element_ID\nHeading,//h1\n")
    c = _Controller(str(tmp_path), ElementData(elements={
        "Heading": ["//h1"],
        "Submit_Button": ["//button[@type='submit']"],
    }))
    c.recorded = [("launch_app", [])]
    first = c.save("TC", "mod")

    c.recorded = [("scroll", [])]
    second = c.save("TC", "mod", allow_append=True)  # same module -> conflict path opted in

    assert second.elements_path == first.elements_path == elements_path
    assert _rows(second.elements_path) == [
        {"Element_Name": "Heading", "Element_ID": "//h1"},
        {"Element_Name": "Submit_Button", "Element_ID": "//button[@type='submit']"},
    ]


class _ScriptedLLM:
    def __init__(self, replies):
        self._replies = list(replies)

    def generate_json(self, _prompt, _response_schema, images=None, system=None, temperature=None):
        return self._replies.pop(0)


class ActionKeyword:
    def __init__(self, rows):
        self._rows = rows

    def press_element(self, element, repeat="1", offset_x="0", offset_y="0", index="0"):
        self._rows[0].append({"text": "Saved", "act": [], "bounds": [0, 30, 80, 50], "extra": {"class": "StaticText"}})
        return element


class Verifier:
    def assert_presence(self, elements, timeout_str="30", rule="any", event_name=None, fail=True):
        return True


def _nl_save_controller(tmp_path, config, replies):
    rows = [[{"text": "Go", "act": ["tap"], "bounds": [0, 0, 50, 20], "loc": '//button[@id="go"]', "extra": {"class": "Button"}}]]

    ctrl = _Controller(str(tmp_path))
    ctrl.config = config
    ctrl.keyword_map = {"press_element": ActionKeyword(rows).press_element, "assert_presence": Verifier().assert_presence}
    ctrl._action_keyword = SimpleNamespace(ai_self_heal_enabled=False)
    ctrl._focus = Focus()
    ctrl._nl_agent = None
    ctrl.session.optics = SimpleNamespace(get_llm=lambda: InstanceFallback([_ScriptedLLM(replies)]))
    ctrl.screenshot_png_bytes = lambda: b"\x89PNG\r\n\x1a\n"
    ctrl.screen_elements = lambda _png: rows[0]
    ctrl.page_source = lambda: None
    return ctrl


@pytest.mark.parametrize(
    ("assert_on_done", "expected_steps"),
    [
        (True, [("Press Element", "${go_button}", ""), ("Assert Presence", "Saved", "rule=all")]),
        (False, [("Press Element", "${go_button}", "")]),
    ],
    ids=["default_enabled", "disabled_in_config"],
)
def test_nl_run_save_appends_assert_presence_according_to_config(tmp_path, fake_time, assert_on_done, expected_steps):
    replies = [
        {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1", "expect_present": ["Saved"]},
        {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]},
    ]
    ctrl = _nl_save_controller(tmp_path, Config(nl_agent=NLAgentConfig(assert_on_done=assert_on_done)), replies)

    summary = ctrl.run_natural_language("Tap Go until Saved", on_step=lambda _s: None)
    saved = ctrl.save("Checkout", "OpenSaved")

    assert summary.status is NLRunStatus.PASS
    module_rows = [(r["module_step"], r.get("param_1", ""), r.get("param_2", "")) for r in _rows(saved.modules_path)]
    assert module_rows == expected_steps
