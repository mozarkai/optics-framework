"""Locator health never invents winners from timing-only reports."""
import json
from xml.etree import ElementTree  # nosec B405

from optics_framework.common.Junit_eventhandler import _add_lookups
from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.common.keyword_outcome import Outcome
from optics_framework.common.runner.test_runnner import _step_metadata
from optics_framework.helper.locator_health import locator_health


def test_successful_non_healed_keyword_reports_its_winner():
    outcome = Outcome(strategy="OCR")
    metadata = _step_metadata(outcome, {})
    event = Event(entity_type=EntityType.KEYWORD, entity_id="step", name="Click", status=EventStatus.PASS,
                  extra={**metadata, "lookup_times": json.dumps({"XPath": 2, "OCR": 1})})
    element = ElementTree.Element("kw")
    _add_lookups(element, event)
    assert element.get("lookup_winner") == "OCR"
    assert [(n.get("strategy"), n.get("time")) for n in element.findall("lookup")] == [
        ("XPath", "2.000"), ("OCR", "1.000"),
    ]
    assert _step_metadata(outcome, {"healed": "true"}) == {"healed": "true"}


def test_locator_health_distinguishes_timing_from_wins(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuite><testcase name="A"><kw status="PASS" lookup_winner="OCR">'
        '<lookup strategy="XPath" time="2"/><lookup strategy="OCR" time="1"/></kw>'
        '<kw status="FAIL"><lookup strategy="XPath" time="4"/></kw>'
        '<kw status="PASS"><lookup strategy="XPath" time="3"/></kw></testcase></testsuite>',
        encoding="utf-8",
    )
    summary = locator_health(report)
    assert summary["XPath"] == {
        "timed_steps": 3, "total_seconds": 9.0, "winning_steps": 0,
        "timed_failed_steps": 1, "mean_seconds": 3.0,
    }
    assert summary["OCR"]["winning_steps"] == 1
