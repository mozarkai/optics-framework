"""Session routes for replacing popup rules and modules on a running session."""
import asyncio

import pytest
from fastapi import HTTPException

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.expose_api import PopupRulesUpdate, SessionConfig
from tests.units.popup_helpers import rule_dict


@pytest.fixture
def session():
    """A running session of the server, without a driver."""
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    yield expose_api.session_manager.get_session(session_id)
    expose_api.session_manager.terminate_session(session_id)


def test_a_rule_list_that_cannot_be_read_leaves_the_live_rules_alone(session):
    sid = session.session_id
    asyncio.run(expose_api.replace_popup_rules(sid, PopupRulesUpdate(popup_rules=[rule_dict("Kept")])))
    call = expose_api.replace_popup_rules(sid, PopupRulesUpdate(popup_rules=[{"name": "bad"}]))
    with pytest.raises(HTTPException):
        asyncio.run(call)
    assert [rule.name for rule in session.config.popup_rules] == ["Kept"]


@pytest.mark.parametrize("modules_csv, code, message", [
    ("module_name,module_step,param_1\nDismiss Rate Us,press element,${maybe_later}\n,press element,${maybe_later}\n",
     "E0501", "modules_csv row 3 needs module_name and module_step"),
    ("module_name,module_step\nDismiss Rate Us,press element\nDismiss Rate Us,\n", "E0501", "modules_csv row 3 needs module_name and module_step"),
    ("module_name,module_step,param_1,Param 1\nDismiss Rate Us,press element,${maybe_later},\n", "E0503", "modules_csv has two columns"),
], ids=["no module_name", "no module_step", "two columns that read as one"])
def test_a_modules_csv_a_project_file_would_not_run_as_written_stops_the_start(monkeypatch, modules_csv, code, message):
    monkeypatch.setattr(expose_api.session_manager, "create_session", lambda config, **_: "session-1")
    monkeypatch.setattr(expose_api, "reconfigure_logging", lambda config: None)
    call = expose_api.create_session(
        SessionConfig(modules_csv=modules_csv, elements_csv="Element_Name,Element_ID\nmaybe_later,Maybe Later\n")
    )
    with pytest.raises(HTTPException) as caught:
        asyncio.run(call)
    assert caught.value.status_code == 400
    assert caught.value.detail["code"] == code
    assert message in caught.value.detail["message"]
