"""Session routes for replacing popup rules and modules on a running session."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.models import ElementData
from optics_framework.common.expose_api import PopupRulesUpdate, SessionConfig, SessionModulesUpdate
from tests.units.popup_helpers import rule_dict


@pytest.fixture
def session():
    """A running session of the server, without a driver."""
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    yield expose_api.session_manager.get_session(session_id)
    expose_api.session_manager.terminate_session(session_id)


def _start(monkeypatch, **fields):
    captured = {}

    def create_session(config, **_):
        captured["config"] = config
        return "session-1"

    async def launch_app(session_id, request):
        return SimpleNamespace(data={"result": "driver-1"})

    monkeypatch.setattr(expose_api.session_manager, "create_session", create_session)
    monkeypatch.setattr(expose_api, "execute_keyword", launch_app)
    monkeypatch.setattr(expose_api, "reconfigure_logging", lambda config: None)
    asyncio.run(expose_api.create_session(SessionConfig(**fields)))
    return captured["config"]


@pytest.mark.parametrize(("fields", "expected"), [({}, True), ({"ocr_while_waiting": False}, False)], ids=["omitted", "off"])
def test_the_session_reads_text_while_waiting_unless_turned_off(monkeypatch, fields, expected):
    assert _start(monkeypatch, **fields).ocr_while_waiting is expected


def test_a_rule_list_that_cannot_be_read_leaves_the_live_rules_alone(session):
    sid = session.session_id
    asyncio.run(expose_api.replace_popup_rules(sid, PopupRulesUpdate(popup_rules=[rule_dict("Kept")])))
    call = expose_api.replace_popup_rules(sid, PopupRulesUpdate(popup_rules=[{"name": "bad"}]))
    with pytest.raises(HTTPException):
        asyncio.run(call)
    assert [rule.name for rule in session.config.popup_rules] == ["Kept"]


def test_an_elements_csv_without_a_locator_column_is_refused_as_the_runner_refuses_it(session):
    session.elements = ElementData(elements={"kept": ["Kept"]})
    call = expose_api.replace_session_modules(session.session_id, SessionModulesUpdate(
        modules_csv="module_name,module_step,param_1\nDismiss,press element,${later}\n",
        elements_csv="Element_Name,Locator\nlater,Maybe Later\n"))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(call)
    assert caught.value.status_code == 400
    assert caught.value.detail["code"] == "E0503"
    assert "no Element_ID column" in caught.value.detail["message"]
    assert "elements_csv" in caught.value.detail["hint"]
    assert session.modules is None
    assert session.elements.elements == {"kept": ["Kept"]}
