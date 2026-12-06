import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver


@pytest.mark.parametrize(("method", "arg"), [("rotate", "landscape"), ("background_app", 5.0)])
def test_a_desktop_app_is_neither_rotated_nor_sent_to_the_background(monkeypatch, method, arg):
    server = AppiumServer()
    driver = started_driver(monkeypatch, server, {"platformName": "Linux", "appium:automationName": "Xa11y",
                                                  "appium:app": "mousepad"})
    run = getattr(driver, method)
    with pytest.raises(OpticsError) as caught:
        run(arg)
    assert caught.value.code == Code.E0105
    assert not driver.supports(method)
    assert server.commands("set_orientation", "background_app") == []
