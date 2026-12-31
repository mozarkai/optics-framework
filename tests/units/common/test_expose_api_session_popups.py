"""Session routes for replacing popup rules and modules on a running session."""
import asyncio

import pytest
from fastapi import HTTPException

from optics_framework.common import expose_api
from optics_framework.common.config_handler import Config
from optics_framework.common.expose_api import PopupRulesUpdate, SessionModulesUpdate
from optics_framework.common.models import ElementData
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


def test_an_element_added_to_a_session_is_masked_when_listed_as_secret():
    sid = expose_api.session_manager.create_session(Config(secret_variables=["branch"]), None, None, ElementData(), None)
    try:
        rows = "Element_Name,Element_ID\nbranch,7Q\ncity,Pune\n"
        asyncio.run(expose_api.replace_session_modules(sid, SessionModulesUpdate(elements_csv=rows)))
        assert expose_api.session_manager.get_session(sid).elements.secrets == {"7Q"}
    finally:
        expose_api.session_manager.terminate_session(sid)
