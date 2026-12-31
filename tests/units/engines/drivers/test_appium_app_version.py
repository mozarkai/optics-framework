import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

UDID = "00008101-000A"
APP = "com.example.bank"
IPHONE = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:udid": UDID}
LISTED = f'CFBundleIdentifier, CFBundleShortVersionString, CFBundleDisplayName\n{APP}, "33.0", "Bank, Example"\n'
LIST = f"ideviceinstaller -u {UDID} list --all -b {APP}"
OLD_LIST = f"ideviceinstaller -u {UDID} -l"


@pytest.mark.parametrize(("refuses", "commands"), [("-l", [LIST]), ("list", [LIST, OLD_LIST])], ids=["1.2", "1.1"])
def test_an_iphone_app_version_is_read_with_the_installed_tools_own_command(monkeypatch, tools, refuses, commands):
    ran = tools(LISTED, refuses=refuses)
    driver = started_driver(monkeypatch, AppiumServer(), IPHONE)
    assert driver.get_app_version(APP) == "33.0"
    assert ran() == commands


def test_an_unreachable_iphone_is_reported_with_what_the_tool_said(monkeypatch, tools):
    ran = tools("No device found with udid", status=255)
    driver = started_driver(monkeypatch, AppiumServer(), IPHONE)
    with pytest.raises(OpticsError, match="No device found with udid") as caught:
        driver.get_app_version(APP)
    assert caught.value.code == Code.E0401
    assert ran() == [LIST]
