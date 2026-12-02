import csv
import os
from types import SimpleNamespace

import pytest

from optics_framework.common.agent_core import Focus
from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.config_handler import Config, NLAgentConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.step_curation import CURATION_SCHEMA
from optics_framework.helper import live_tui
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

    def generate_json(self, _prompt, response_schema, images=None, system=None, temperature=None):
        if response_schema is CURATION_SCHEMA:
            return {"keep": [], "reason": "keep all"}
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


def _nl_save_controller(tmp_path, config, replies, after_label="Saved"):
    rows = [[{"text": "Go", "act": ["tap"], "bounds": [0, 0, 50, 20], "loc": '//button[@id="go"]', "extra": {"class": "Button"}}]]

    ctrl = _Controller(str(tmp_path))
    if config is not None:
        ctrl.config = config
    action = ActionKeyword(rows)
    if after_label != "Saved":
        action.press_element = lambda element, repeat="1", offset_x="0", offset_y="0", index="0": (
            rows[0].append({"text": after_label, "act": [], "bounds": [0, 30, 80, 50], "extra": {"class": "StaticText"}})
            or element
        )
    ctrl.keyword_map = {"press_element": action.press_element, "assert_presence": Verifier().assert_presence}
    ctrl._action_keyword = SimpleNamespace(ai_self_heal_enabled=False)
    ctrl._focus = Focus()
    ctrl._nl_agent = None
    ctrl.session.optics = SimpleNamespace(get_llm=lambda: InstanceFallback([_ScriptedLLM(replies)]))
    ctrl.screenshot_png_bytes = lambda: b"\x89PNG\r\n\x1a\n"
    ctrl.screen_elements = lambda _png: rows[0]
    ctrl.page_source = lambda: None
    return ctrl


@pytest.mark.parametrize(
    ("config", "expected_steps"),
    [
        (None, [("Press Element", "${go_button}", ""), ("Assert Presence", "Saved", "rule=all")]),
        (Config(), [("Press Element", "${go_button}", ""), ("Assert Presence", "Saved", "rule=all")]),
        (
            Config(nl_agent=NLAgentConfig(assert_on_done=True)),
            [("Press Element", "${go_button}", ""), ("Assert Presence", "Saved", "rule=all")],
        ),
        (Config(nl_agent=NLAgentConfig(assert_on_done=False)), [("Press Element", "${go_button}", "")]),
    ],
    ids=["missing_config_attr", "default_config_no_nl_agent_block", "enabled_in_config", "disabled_in_config"],
)
def test_nl_run_save_appends_assert_presence_according_to_config(tmp_path, fake_time, config, expected_steps):
    replies = [
        {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1", "expect_present": ["Saved"]},
        {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]},
    ]
    ctrl = _nl_save_controller(tmp_path, config, replies)

    summary = ctrl.run_natural_language("Tap Go until Saved", on_step=lambda _s: None)
    saved = ctrl.save("Checkout", "OpenSaved")

    assert summary.status is NLRunStatus.PASS
    module_rows = [(r["module_step"], r.get("param_1", ""), r.get("param_2", "")) for r in _rows(saved.modules_path)]
    assert module_rows == expected_steps
    assert saved.notes == []


class _FakeApp:
    def invalidate(self):
        pass


@pytest.mark.usefixtures("pt_app_session")
def test_nl_save_warns_when_no_check_could_be_recorded_and_clears_notes(tmp_path, fake_time, monkeypatch):
    replies = [
        {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1"},
        {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Purchase Complete"]},
    ]
    ctrl = _nl_save_controller(
        tmp_path,
        Config(strict_element_match=True),
        replies,
        after_label="Purchase Complete – Order #4821",
    )
    summary = ctrl.run_natural_language("Tap Go until Purchase Complete", on_step=lambda _s: None)
    assert summary.status is NLRunStatus.PASS

    tui = live_tui.LiveTUI(ctrl)
    monkeypatch.setattr(live_tui, "get_app", lambda: _FakeApp())
    tui._cmd_save("Checkout OpenFlow")

    assert any(
        "⚠ No success check was added:" in e.raw
        and "Purchase Complete" in e.raw
        and "Add an Assert Presence step by hand." in e.raw
        for e in tui.entries
    )

    # Notes must be cleared on /save so a later save stays clean.
    ctrl.recorded = [("Press Element", ["${go_button}"])]
    second = ctrl.save("Checkout2", "SecondFlow")
    assert second.notes == []


@pytest.mark.usefixtures("pt_app_session")
def test_tui_save_distinguishes_general_notes_when_assert_presence_present(tmp_path, monkeypatch):
    ctrl = _Controller(str(tmp_path))
    ctrl.recorded = [("press_element", ["${go_button}"]), ("assert_presence", ["Saved", "rule=all"])]
    ctrl._nl_has_assert = True
    ctrl._nl_notes = [
        "absent checks are not recordable as keywords",
        "replace <redacted> for pin_value before running: write it as @:value or set it with Read Data,${pin_value},ENV:NAME",
    ]

    tui = live_tui.LiveTUI(ctrl)
    monkeypatch.setattr(live_tui, "get_app", lambda: _FakeApp())
    tui._cmd_save("Auth LoginPin")

    warnings = [e.raw for e in tui.entries if e.raw.startswith("⚠")]
    assert len(warnings) == 2
    assert all("No success check was added" not in w for w in warnings)
    assert "absent checks" in warnings[0]
    assert "<redacted>" in warnings[1]


@pytest.mark.usefixtures("pt_app_session")
def test_subsequent_nl_run_without_assertion_marks_save_unasserted_and_warns(
    tmp_path, fake_time, monkeypatch,
):
    replies = [
        {"last_step": "none", "thought": "Tap Go", "action": "tap", "target": "e1", "expect_present": ["Saved"]},
        {"last_step": "pass", "thought": "Done", "action": "done", "expect_present": ["Saved"]},
        {"last_step": "pass", "thought": "Done", "action": "done"},
        {"last_step": "pass", "thought": "Done", "action": "done"},
    ]
    ctrl = _nl_save_controller(tmp_path, Config(), replies)
    first = ctrl.run_natural_language("Tap Go until Saved", on_step=lambda _s: None)
    second = ctrl.run_natural_language("Confirm ready", on_step=lambda _s: None)
    assert first.status is NLRunStatus.PASS
    assert second.status is NLRunStatus.UNVERIFIED

    captured = []
    real_save = ctrl.save

    def _save(*args, **kwargs):
        res = real_save(*args, **kwargs)
        captured.append(res)
        return res

    monkeypatch.setattr(ctrl, "save", _save)

    tui = live_tui.LiveTUI(ctrl)
    monkeypatch.setattr(live_tui, "get_app", lambda: _FakeApp())
    tui._cmd_save("Checkout MultiRun")

    assert len(captured) == 1
    assert captured[0].has_assert is False
    assert any(
        "⚠ No success check was added:" in e.raw
        and "not recorded" in e.raw
        and "Add an Assert Presence step by hand." in e.raw
        for e in tui.entries
    )
