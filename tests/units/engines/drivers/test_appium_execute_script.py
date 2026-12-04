import html

import pytest
from appium import webdriver as appium_webdriver

from optics_framework.helper.execute import run_project
from tests.units.fake_appium import AppiumServer

CONFIG = """\
driver_sources:
  - appium:
      enabled: true
      url: "http://127.0.0.1:9"
      capabilities: {platformName: Android, automationName: UiAutomator2, appPackage: com.example.shop}
elements_sources:
  - appium_find_element: {enabled: true}
"""


@pytest.mark.parametrize(("script", "reason"), [
    ("document.title", "the script returned no value; on Appium, start it with `return`"),
    ("mobile: hideKeyboard", "the keyword returned no value"),
], ids=["page_script", "mobile_command"])
def test_storing_no_value_says_when_a_page_script_lacks_a_return(tmp_path, monkeypatch, script, reason):
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer().remote)
    for name, content in {
        "config.yaml": CONFIG,
        "test_cases.csv": "test_case,test_step\nRead,Read Title\n",
        "modules.csv": "module_name,module_step,param_1,param_2\n"
                       "Read Title,Launch App,com.example.shop\n"
                       f"Read Title,Execute Script,{script},store_as=title\n",
    }.items():
        (tmp_path / name).write_text(content, encoding="utf-8")

    assert run_project(str(tmp_path), use_printer=False) is False
    report = (tmp_path / "execution_output" / "junit_output.xml").read_text(encoding="utf-8")
    assert f"Cannot store 'title': {reason}." in html.unescape(report)
