from subprocess import CalledProcessError

import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

UDID = "00008101-000A"
APP = "com.example.bank"
IPHONE = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:udid": UDID}
LIST = f"ideviceinstaller -u {UDID} list --all -b {APP} -a CFBundleIdentifier -a CFBundleShortVersionString"
OLD_LIST = f"ideviceinstaller -u {UDID} -l"
LISTED = f'CFBundleIdentifier, CFBundleShortVersionString\n{APP}, "33.0"\n'
OLD_LISTED = f'CFBundleIdentifier, CFBundleVersion, CFBundleDisplayName\n{APP}, "3300412", "Bank, Example"\n'


@pytest.mark.parametrize(
    ("listed", "refuses", "version", "commands"),
    [(LISTED, "-l", "33.0", [LIST]), (OLD_LISTED, "list", "3300412", [LIST, OLD_LIST])],
    ids=["1.2", "1.1"],
)
def test_an_iphone_app_version_is_read_with_the_installed_tools_own_command(
    monkeypatch, tools, listed, refuses, version, commands
):
    ran = tools(listed, refuses=refuses)
    driver = started_driver(monkeypatch, AppiumServer(), IPHONE)
    assert driver.get_app_version(APP) == version
    assert ran() == commands


@pytest.mark.parametrize("version", ["", '""'], ids=["absent", "blank"])
def test_an_iphone_app_without_a_version_is_an_error_not_an_empty_version(monkeypatch, tools, version):
    tools(f"CFBundleIdentifier, CFBundleShortVersionString\n{APP}, {version}\n", refuses="-l")
    driver = started_driver(monkeypatch, AppiumServer(), IPHONE)
    with pytest.raises(OpticsError, match=f"Could not find a version for '{APP}'") as caught:
        driver.get_app_version(APP)
    assert caught.value.code == Code.E0401


def test_an_unreachable_iphone_is_reported_with_what_the_tool_said(monkeypatch, tools):
    ran = tools("No device found with udid", status=255)
    driver = started_driver(monkeypatch, AppiumServer(), IPHONE)
    with pytest.raises(OpticsError, match="No device found with udid") as caught:
        driver.get_app_version(APP)
    assert caught.value.code == Code.E0401
    assert ran() == [LIST]
    assert isinstance(caught.value.__cause__, CalledProcessError)
