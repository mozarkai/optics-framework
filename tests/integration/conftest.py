import pytest


@pytest.fixture
def servers(monkeypatch):
    """The Appium server of PH1 and of PH2."""
    appium_webdriver = pytest.importorskip("appium.webdriver")
    from tests.units.fake_appium import AppiumServer

    servers = {name: AppiumServer() for name in ("PH1", "PH2")}

    def remote(server_url, options=None, **rest):
        return servers[options.to_capabilities()["appium:udid"]].remote(server_url, options=options, **rest)
    monkeypatch.setattr(appium_webdriver, "Remote", remote)
    return servers
