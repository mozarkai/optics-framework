import pytest

from optics_framework.common.utils import is_dom_only_xpath


@pytest.mark.parametrize(
    ("xpath", "dom_only"),
    [
        ('//input[@name="email"]', True),
        ("xpath=//div", True),
        ("(//input)[2]", True),
        ("//input/@value", True),
        ("//a[contains(@href,'android.com')]", True),
        ("//input|//button", True),
        ("//*", False),
        ("//*[local-name()='svg']", False),
        ("//*[not(self::div)]", False),
        ("//INPUT", False),
        ("//input|//android.widget.EditText", False),
        ("//input|//*[@name='x']", False),
        ("//input[@text='Email']", False),
        ("//my-widget", False),
    ],
)
def test_is_dom_only_xpath(xpath, dom_only):
    assert is_dom_only_xpath(xpath) is dom_only
