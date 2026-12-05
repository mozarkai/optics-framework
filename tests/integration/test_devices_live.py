"""`optics live` on a project with a devices block: every device open, one selected, a recording for each."""
import asyncio
import csv
from types import SimpleNamespace

import pytest

from optics_framework.helper import live_tui
from optics_framework.helper.execute import run_project
from optics_framework.helper.live import ActionStatus, LiveController
from tests.integration.test_devices_run import RIDERS, STORE, _modules

pytestmark = pytest.mark.usefixtures("pt_app_session")


def _rows(path):
    with open(path, encoding="utf-8", newline="") as file:
        return [tuple(row) for row in csv.reader(file)][1:]


@pytest.fixture
def live(tmp_path, chromium, monkeypatch):
    (tmp_path / "config.yaml").write_text(RIDERS)
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\npassword,secret\n")
    controller = LiveController(str(tmp_path))
    tui = live_tui.LiveTUI(controller)
    said = []
    monkeypatch.setattr(live_tui, "get_app", lambda: SimpleNamespace(invalidate=lambda: None, create_background_task=asyncio.run))
    monkeypatch.setattr(tui, "_info", lambda message, raw="": said.append(message))
    try:
        yield SimpleNamespace(folder=tmp_path, controller=controller, tui=tui, said=said)
    finally:
        controller.teardown()


def _typed(live, *steps):
    """Each step run as the prompt runs it, with the device the prompt showed for it."""
    ran = []
    for step in steps:
        prompt = "".join(text for _style, text in live.tui._input_prefix(0, 0))
        live.tui._submit(step)
        ran.append((prompt, live.tui.entries[-1].status))
    return ran


def test_a_code_that_one_browser_shows_is_typed_on_the_other_in_one_live_run_and_the_saved_case_replays(live):
    passed = ActionStatus.PASS
    opened = _typed(live, f"launch_app {STORE}", "enter_text Email ${email}")
    live.tui._submit("/device PH2")
    live.tui._submit("/save Ride Rider_Opens")
    stray = _typed(live, f"launch_app {STORE}", "enter_text Email ${email}", "get_text #email store_as=code")
    live.tui._submit("/device PH2")
    live.tui._submit("/device PH2")
    read = _typed(live, f"launch_app {STORE}", "enter_text #password ${code}", "enter_text Email ${email}", "get_text #email store_as=code")
    for _ in range(2):
        live.tui._submit("/save Ride Driver_Reads")
    live.tui._submit("/device PH1")
    reread = _typed(live, "get_text #email store_as=code")
    for device in ("PH2", "PH2", "PH1"):
        live.tui._submit(f"/device {device}")
    wrote = _typed(live, "enter_text #password ${code}", "get_text #password store_as=typed", "assert_equality ${typed} driver@example.com")
    for _ in range(2):
        live.tui._submit("/save Ride Rider_Types")
    live.tui._submit("/device PH3")
    live.controller.teardown()

    assert opened == [("PH1 › ", passed)] * 2
    assert "2 recorded step(s) on PH1 are unsaved" in live.said[0]
    assert stray == [("PH1 › ", passed)] * 3
    assert [status for _prompt, status in read] == [passed, ActionStatus.FAIL, passed, passed]
    assert (reread, wrote) == ([("PH1 › ", passed)], [("PH1 › ", passed)] * 3)
    assert "config.yaml has devices PH1, PH2, and no device PH3" in live.said[-1]
    assert _rows(live.folder / "test_cases" / "test_cases.csv") == [
        ("Ride", "Rider_Opens", "PH1"), ("Ride", "Driver_Reads", "PH2"), ("Ride", "Rider_Types", "PH1")]
    assert [row[:2] for row in _rows(live.folder / "modules" / "modules.csv")] == [
        ("Rider_Opens", "Launch App"), ("Rider_Opens", "Enter Text"),
        ("Driver_Reads", "Launch App"), ("Driver_Reads", "Enter Text"), ("Driver_Reads", "Get Text"),
        ("Rider_Types", "Enter Text"), ("Rider_Types", "Get Text"), ("Rider_Types", "Assert Equality")]
    assert _rows(live.folder / "elements.csv") == [("password", "secret")]
    assert run_project(str(live.folder), use_printer=False) is True
    assert _modules(live.folder) == [
        ("Ride", "Rider_Opens", "PH1", "PASS"), ("Ride", "Driver_Reads", "PH2", "PASS"), ("Ride", "Rider_Types", "PH1", "PASS")]


def test_live_save_keeps_unsaved_element_even_when_a_later_step_stores_over_its_name(live, monkeypatch):
    live.controller.session.group.elements.elements["Email"] = ["#email"]
    ran = _typed(live, f"launch_app {STORE}", "enter_text ${Email} rider@example.com", "get_text ${Email} store_as=Email")
    assert [status for _, status in ran] == [ActionStatus.PASS] * 3
    recorded_before = list(live.controller.recorded)
    monkeypatch.setattr(live.controller, "_build_registry", lambda: (_ for _ in ()).throw(RuntimeError("registry failed")))
    with pytest.raises(RuntimeError, match="registry failed"):
        live.controller.select_device("PH2", discard=True)
    assert (live.controller.device, live.controller.recorded) == ("PH1", recorded_before)
    monkeypatch.undo()
    live.tui._submit("/save Reuse Overwrite_Step")
    saved_elements = dict(_rows(live.folder / "elements.csv"))
    assert "Email" in saved_elements
