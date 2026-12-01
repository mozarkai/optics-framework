import tempfile

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionManager


def test_a_session_that_cannot_start_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    output = str(tmp_path / "output")
    manager = SessionManager()
    config = Config(driver_sources=[{"nodriver": {"enabled": True}}], execution_output_path=output)
    with pytest.raises(OpticsError) as caught:
        manager.create_session(config, None, None, None, None)
    assert caught.value.code == Code.E0601
    assert list((tmp_path / "temp").iterdir()) == []

    session_id = manager.create_session(Config(execution_output_path=output), None, None, None, None)
    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]


class _FakeTemplates:
    def get_template_path(self, name: str):
        return f"/project/{name}.png"


class _FakeSession:
    def __init__(self):
        self.request_template_overrides = {}
        self.inline_templates = {}
        self.templates = _FakeTemplates()


def test_session_template_resolver_precedence():
    from optics_framework.common.session_manager import SessionTemplateResolver as ReexportedResolver
    from optics_framework.common.session_template_resolver import SessionTemplateResolver

    assert ReexportedResolver is SessionTemplateResolver
    session = _FakeSession()
    resolver = SessionTemplateResolver(session)

    assert resolver.get_template_path("btn") == "/project/btn.png"

    session.inline_templates["btn"] = "/inline/btn.png"
    assert resolver.get_template_path("btn") == "/inline/btn.png"

    session.request_template_overrides["btn"] = "/override/btn.png"
    assert resolver.get_template_path("btn") == "/override/btn.png"

    session.templates = None
    del session.request_template_overrides["btn"]
    assert resolver.get_template_path("btn") == "/inline/btn.png"

    del session.inline_templates["btn"]
    assert resolver.get_template_path("btn") is None
