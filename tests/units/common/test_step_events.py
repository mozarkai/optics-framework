import json
import logging

import pytest
import yaml

from optics_framework.common.eventSDK import EventSDK
from optics_framework.helper.execute import run_project
from optics_framework.helper.live import ActionStatus, LiveController
from optics_framework.optics import Optics
from optics_framework.samples.mainframe.mock_mainframe import MockTn3270Server


def _project(folder, url):
    (folder / "test_cases").mkdir()
    (folder / "modules").mkdir()
    (folder / "events.json").write_text(json.dumps({"applicationName": "SimBank"}), encoding="utf-8")
    (folder / "config.yaml").write_text(yaml.safe_dump({
        "driver_sources": [{"tn3270": {"enabled": True, "url": url, "capabilities": {"settle_quiet_ms": 30}}}],
        "elements_sources": [{"tn3270_screen": {"enabled": True}}],
        "event_attributes_json": str(folder / "events.json"),
    }), encoding="utf-8")
    (folder / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign On,Open Bank\n", encoding="utf-8")
    (folder / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1\nOpen Bank,Launch App,event_name=bank_opened\n", encoding="utf-8")


def _live(folder):
    controller = LiveController(str(folder))
    try:
        return controller.run_keyword("Launch App event_name=bank_opened").status is ActionStatus.PASS
    finally:
        controller.teardown()


def _execute(folder):
    return run_project(str(folder), use_printer=False)


def _sdk(folder):
    with Optics() as optics:
        optics.setup(config=yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8")))
        optics.launch_app(event_name="bank_opened")
    return True


@pytest.mark.parametrize("run", [_live, _execute, _sdk])
def test_a_step_that_names_an_event_passes_with_no_error_where_no_tree_is_shown(tmp_path, monkeypatch, internal_log, caplog, run):
    sent = []
    monkeypatch.setattr(EventSDK, "send_batch_events", lambda self, events: sent.extend(events) or True)
    with MockTn3270Server(tn3270e=True) as mainframe, caplog.at_level(logging.INFO, logger="optics.execution"):
        _project(tmp_path, mainframe.url)
        passed = run(tmp_path)
    executed = [(record.levelname, record.getMessage()) for record in caplog.records if record.name == "optics.execution"]
    errors = [text for level, text in [*internal_log, *executed] if level == "ERROR"]
    logged = [text for _, text in executed if text.startswith("Event data:") and "bank_opened" in text]
    assert (passed, errors, [event["eventName"] for event in sent], len(logged)) == (True, [], ["bank_opened"], 1)
