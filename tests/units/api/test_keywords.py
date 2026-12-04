"""The keyword listings a user reads offer only keywords a session can run."""
import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api
from optics_framework.helper.list_keyword import main as list_keywords
from optics_framework.helper.list_keyword import signature
from tests.units.fakes import Phone, phone_keywords


def test_signature_does_not_elide_zero_or_single_param_keywords():
    zero = expose_api.KeywordInfo(keyword="Very Long Keyword Name", keyword_slug="v", method_name="v", description="", parameters=[])
    one = expose_api.KeywordInfo(
        keyword="Very Long Keyword Name",
        keyword_slug="v",
        method_name="v",
        description="",
        parameters=[expose_api.KeywordParameter(name="target", type="str", required=True)],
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


def test_session_capabilities_and_missing_capability():
    from optics_framework.api.keywords import build_keywords
    from optics_framework.common.config_handler import Config
    from optics_framework.common.error import Code, OpticsError
    from optics_framework.common.models import ApiData, ElementData, ModuleData, TestCaseNode
    from optics_framework.common.session_manager import SessionManager

    manager = SessionManager()
    sid = manager.create_session(
        Config(),
        test_cases=TestCaseNode(name="default"),
        modules=ModuleData(modules={"M": [("Launch App", [])]}),
        elements=ElementData(),
        apis=ApiData(),
    )
    try:
        session = manager.sessions[sid]
        built = build_keywords(session)

        with pytest.raises(OpticsError) as exc:
            built.flow_control.execute_module("M")
        assert exc.value.__cause__ is not None
        assert exc.value.__cause__.code == Code.E0104

        session.driver = object()
        forced_driverless = build_keywords(session, device=False)
        with pytest.raises(OpticsError) as forced_exc:
            forced_driverless.flow_control.execute_module("M")
        assert forced_exc.value.__cause__ is not None
        assert forced_exc.value.__cause__.code == Code.E0104
    finally:
        manager.terminate_session(sid)


def test_custom_capability_requirement_and_cache_isolation(monkeypatch):
    from optics_framework.api import keywords as keywords_mod
    from optics_framework.common.config_handler import Config
    from optics_framework.common.error import Code, OpticsError
    from optics_framework.common.models import ApiData, ElementData, ModuleData, TestCaseNode
    from optics_framework.common.session_manager import SessionManager

    class _DbKeywords:
        REQUIRES = ("database",)

        def run_sql(self, query: str) -> str:
            return query

    class _NoRequiresSource:
        def ping_db(self) -> bool:
            return True

    monkeypatch.setattr(
        keywords_mod,
        "KEYWORD_SOURCES",
        (*keywords_mod.KEYWORD_SOURCES, _DbKeywords, _NoRequiresSource),
    )
    assert "run_sql" not in keywords_mod.device_keyword_names()
    assert "ping_db" not in keywords_mod.device_keyword_names()
    assert "press_element" in keywords_mod.device_keyword_names()

    manager = SessionManager()
    sid = manager.create_session(
        Config(),
        test_cases=TestCaseNode(name="default"),
        modules=ModuleData(modules={"Q": [("Run Sql", ["SELECT 1"])]}),
        elements=ElementData(),
        apis=ApiData(),
    )
    try:
        session = manager.sessions[sid]
        assert keywords_mod.missing_capability("Run Sql", session) == "database"
        built = keywords_mod.build_keywords(session)
        with pytest.raises(OpticsError) as exc:
            built.flow_control.execute_module("Q")
        assert exc.value.__cause__ is not None
        assert exc.value.__cause__.code == Code.E0104
        assert "'database'" in exc.value.__cause__.message
    finally:
        manager.terminate_session(sid)
