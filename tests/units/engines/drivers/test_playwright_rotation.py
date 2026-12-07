"""An attached page without an emulated viewport must not be resized by rotation."""
from types import SimpleNamespace

import pytest

pytest.importorskip("playwright")
from optics_framework.common.agent_core import runs_on  # noqa: E402
from optics_framework.api.action_keyword import ActionKeyword  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


def test_a_page_without_an_emulated_viewport_refuses_rotation():
    driver = Playwright({})
    driver.page = SimpleNamespace(viewport_size=None)
    assert driver.supports("rotate") is False
    assert runs_on(ActionKeyword.rotate_device, driver.supports) is False
    with pytest.raises(OpticsError) as caught:
        driver.rotate("landscape")
    assert caught.value.code == Code.E0105
