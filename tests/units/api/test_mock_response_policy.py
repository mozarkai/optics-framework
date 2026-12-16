"""Remote-caller bounds and scheme checks for Mock Response through the Optics facade."""

import pytest

from optics_framework.common.caller_policy import REMOTE_MOCK_BODY_BYTES, REMOTE_MOCK_MAX_RULES
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, optics_over, phone_keywords

pytestmark = pytest.mark.white_box


class _MockDriver(DriverInterface):
    def __init__(self) -> None:
        self.mocks: dict[str, tuple[int, str, str]] = {}

    def mock_response(self, url: str, status: int, body: str, content_type: str) -> None:
        self.mocks[url] = (status, body, content_type)

    def clear_mocks(self) -> None:
        self.mocks.clear()


_MockDriver.__abstractmethods__ = frozenset()


@pytest.fixture
def facade(tmp_path):
    phone = Phone([Node("Home", (10, 10))])
    ak = phone_keywords(phone, tmp_path).action_keyword
    driver = _MockDriver()
    ak.driver = driver
    return driver, optics_over(action_keyword=ak)


def test_remote_caller_mock_response_enforces_size_scheme_and_rule_limits(facade):
    driver, sdk = facade
    sdk.action_keyword._config.remote_caller = True

    with pytest.raises(OpticsError) as bad_scheme:
        sdk.mock_response("file:///etc/passwd", "200", "{}")
    assert bad_scheme.value.code == Code.E0501

    oversized = "x" * (REMOTE_MOCK_BODY_BYTES + 1)
    with pytest.raises(OpticsError) as too_big:
        sdk.mock_response("https://api.example.com/big", "200", oversized)
    assert too_big.value.code == Code.E0501

    for i in range(REMOTE_MOCK_MAX_RULES):
        sdk.mock_response(f"https://api.example.com/{i}", "200", "{}")
    # Replacing an existing rule stays within the per-session limit.
    sdk.mock_response("https://api.example.com/0", "201", '{"updated": true}')

    with pytest.raises(OpticsError) as too_many:
        sdk.mock_response("https://api.example.com/overflow", "200", "{}")
    assert too_many.value.code == Code.E0501
    assert "https://api.example.com/overflow" not in driver.mocks

    sdk.clear_mocks()
    sdk.mock_response("https://api.example.com/after_clear", "200", "{}")
    assert list(driver.mocks) == ["https://api.example.com/after_clear"]


def test_remote_caller_mock_response_allows_partial_ipv6_pattern_and_tracks_rules_across_keyword_builds(monkeypatch):
    from optics_framework.api.keywords import build_keywords
    from optics_framework.common.config_handler import Config
    from optics_framework.common.instance_fallback import InstanceFallback
    from optics_framework.common.models import ElementData, ModuleData, TemplateData, TestCaseNode
    from optics_framework.common.session_manager import Session

    driver = _MockDriver()
    config = Config(remote_caller=True, driver_sources=[], elements_sources=[])
    session = Session("mock-s", config, TestCaseNode(name="root"), ModuleData(), ElementData(), None, TemplateData(), open_devices=False)
    monkeypatch.setattr(session.optics, "get_driver", lambda: InstanceFallback([driver]))
    monkeypatch.setattr(session.optics, "get_element_source", lambda: InstanceFallback([]))

    # Partial IPv6 substring must not trigger urlsplit ValueError, while local-resource scheme prefixes still fail.
    action = build_keywords(session).action_keyword
    action.mock_response("https://[2606:4700:", "200", "{}")
    with pytest.raises(OpticsError) as bad_view_source:
        action.mock_response("view-source:http://[2606:", "200", "{}")
    assert bad_view_source.value.code == Code.E0501

    for i in range(REMOTE_MOCK_MAX_RULES - 1):
        build_keywords(session).action_keyword.mock_response(f"https://api.example.com/req/{i}", "200", "{}")

    overflow = build_keywords(session).action_keyword
    with pytest.raises(OpticsError) as limit_hit:
        overflow.mock_response("https://api.example.com/req/overflow", "200", "{}")
    assert limit_hit.value.code == Code.E0501

    build_keywords(session).action_keyword.clear_mocks()
    build_keywords(session).action_keyword.mock_response("https://api.example.com/req/reset", "200", "{}")
    assert list(driver.mocks) == ["https://api.example.com/req/reset"]


def test_local_caller_mock_response_has_no_remote_limits(facade):
    driver, sdk = facade
    sdk.action_keyword._config.remote_caller = False

    oversized = "y" * (REMOTE_MOCK_BODY_BYTES + 1)
    sdk.mock_response("https://api.example.com/large", "200", oversized)
    for i in range(REMOTE_MOCK_MAX_RULES + 5):
        sdk.mock_response(f"https://api.example.com/{i}", "200", "{}")

    assert len(driver.mocks) == REMOTE_MOCK_MAX_RULES + 6


def test_clear_mocks_reaches_second_driver_and_terminate_resets_session_quota(monkeypatch):
    from optics_framework.api.keywords import build_keywords
    from optics_framework.common.config_handler import Config
    from optics_framework.common.instance_fallback import InstanceFallback
    from optics_framework.common.models import ElementData, ModuleData, TemplateData, TestCaseNode
    from optics_framework.common.session_manager import Session

    class _UnsupportedDriver(DriverInterface):
        def clear_mocks(self) -> None:
            raise OpticsError(Code.E0105, message="unsupported")

    _UnsupportedDriver.__abstractmethods__ = frozenset()
    first = _UnsupportedDriver()
    second = _MockDriver()
    second.terminate = lambda: None
    first.terminate = lambda: None

    config = Config(remote_caller=True, driver_sources=[], elements_sources=[])
    session = Session("mock-fb", config, TestCaseNode(name="root"), ModuleData(), ElementData(), None, TemplateData(), open_devices=False)
    monkeypatch.setattr(session.optics, "get_driver", lambda: InstanceFallback([first, second]))
    monkeypatch.setattr(session.optics, "get_element_source", lambda: InstanceFallback([]))

    keywords = build_keywords(session)
    for i in range(REMOTE_MOCK_MAX_RULES):
        keywords.action_keyword.mock_response(f"https://api.example.com/fb/{i}", "200", "{}")
    assert len(second.mocks) == REMOTE_MOCK_MAX_RULES

    keywords.action_keyword.clear_mocks()
    assert second.mocks == {}
    assert session.mock_urls == set()

    for i in range(REMOTE_MOCK_MAX_RULES):
        keywords.action_keyword.mock_response(f"https://api.example.com/re/{i}", "200", "{}")
    keywords.app_management.close_and_terminate_app()
    assert session.mock_urls == set()
