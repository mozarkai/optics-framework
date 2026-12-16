"""The keyword listings a user reads offer only keywords a session can run."""

from fastapi.testclient import TestClient

from optics_framework.api.keywords import KeywordInfo, KeywordParameter, build_keywords
from optics_framework.common import expose_api
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.models import ElementData, ModuleData
from optics_framework.common.popup_guard import PopupRun
from optics_framework.helper.list_keyword import main as list_keywords
from optics_framework.helper.list_keyword import signature
from tests.units.fakes import Phone, PhoneBuilder, phone_keywords


class _CacheSession:
    """A stand-in for a serve/MCP session, holding its built keywords like a real Session."""

    def __init__(self, tmp_path):
        config = Config(execution_output_path=str(tmp_path))
        self.optics = PhoneBuilder(Phone([]), config)
        self.modules = ModuleData(modules={})
        self.elements = ElementData()
        self.config_handler = ConfigHandler(config)
        self.optics.session = self


def test_build_keywords_reuses_the_session_set_and_refreshes_its_records(tmp_path):
    session = _CacheSession(tmp_path)
    first_popups, first_heals = PopupRun(), HealRecord()
    first = build_keywords(session, popups=first_popups, heals=first_heals)
    first.action_keyword._recent_steps.append(("Press Element", ["Pay"]))

    second_popups, second_heals = PopupRun(), HealRecord()
    second = build_keywords(session, popups=second_popups, heals=second_heals)

    assert second is first
    assert second.keyword_map is first.keyword_map
    assert second.action_keyword._popups is second_popups
    assert second.action_keyword._heals is second_heals
    assert list(second.action_keyword._recent_steps) == []


def test_build_keywords_keeps_sessions_and_the_device_assembly_apart(tmp_path):
    session, other = _CacheSession(tmp_path), _CacheSession(tmp_path)
    built = build_keywords(session)
    rebuilt = build_keywords(session)
    other_built = build_keywords(other)
    driverless = build_keywords(session, device=False)
    driverless_rebuilt = build_keywords(session, device=False)

    assert rebuilt is built
    assert other_built is not built
    assert driverless_rebuilt is driverless
    assert driverless is not built


def test_a_session_that_cannot_be_cached_builds_fresh_each_time(tmp_path):
    class FrozenSession:
        __slots__ = ("optics", "modules", "elements", "config_handler")

        def __init__(self, optics, config):
            self.optics = optics
            self.modules = ModuleData(modules={})
            self.elements = ElementData()
            self.config_handler = ConfigHandler(config)

    config = Config(execution_output_path=str(tmp_path))
    builder = PhoneBuilder(Phone([]), config)
    session = FrozenSession(builder, config)
    builder.session = session
    first = build_keywords(session)
    second = build_keywords(session)

    assert second is not first


def test_signature_does_not_elide_zero_or_single_param_keywords():
    zero = KeywordInfo(keyword="Very Long Keyword Name", keyword_slug="v", method_name="v", description="", parameters=[])
    one = KeywordInfo(
        keyword="Very Long Keyword Name",
        keyword_slug="v",
        method_name="v",
        description="",
        parameters=[KeywordParameter(name="target", type="str", required=True)],
    )
    assert signature(zero, width=10) == "Very Long Keyword Name()"
    assert signature(one, width=10) == "Very Long Keyword Name(target)"


def test_optics_list_and_optics_serve_name_no_keyword_a_session_cannot_run(capsys, tmp_path):
    list_keywords()
    listings = {
        "optics list": {"_".join(line.split("(")[0].split()).lower() for line in capsys.readouterr().out.splitlines()},
        "optics serve": {k["keyword_slug"] for k in TestClient(expose_api.app).get("/v1/keywords").json()},
    }
    runnable = set(phone_keywords(Phone([]), tmp_path).keyword_map)
    for listing, slugs in listings.items():
        assert "press_element" in slugs, listing
        assert not {"log", "to_payload"} & slugs, listing
        assert slugs <= runnable, listing
