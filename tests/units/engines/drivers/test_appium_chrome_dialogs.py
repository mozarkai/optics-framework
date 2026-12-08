"""A page's alert, confirm and prompt in Chrome on Android, answered as Handle Dialogs says; the dialog's native tree is
the one Chrome 158 draws."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

pytestmark = pytest.mark.white_box

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "com.android.chrome",
           "appium:appActivity": ".Main"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}

URL_BAR = '<node class="android.widget.EditText" resource-id="com.android.chrome:id/url_bar" text="localhost:8000/dialogs.html" bounds="[0,100][1000,200]"/>'
OK = '<node class="android.widget.Button" resource-id="com.android.chrome:id/positive_button" text="OK" bounds="[700,900][900,1000]"/>'
CANCEL = '<node class="android.widget.Button" resource-id="com.android.chrome:id/negative_button" text="Cancel" bounds="[400,900][600,1000]"/>'
PROMPT = '<node class="android.widget.EditText" resource-id="com.android.chrome:id/js_modal_dialog_prompt" text="" bounds="[100,800][900,860]"/>'


def _page(message, buttons, fields=""):
    return (
        f'<hierarchy>{URL_BAR}'
        '<node class="android.widget.FrameLayout" resource-id="com.android.chrome:id/tab_modal_dialog_container">'
        '<node class="android.widget.LinearLayout" resource-id="com.android.chrome:id/modal_dialog_view">'
        '<node class="android.widget.TextView" resource-id="com.android.chrome:id/title" text="localhost:8000 says"/>'
        f'<node class="android.widget.TextView" resource-id="com.android.chrome:id/message_paragraph" text="{message}"/>'
        f'{fields}<node class="android.view.ViewGroup" resource-id="com.android.chrome:id/button_bar">{buttons}</node>'
        '</node></node></hierarchy>'
    )


CONFIRM = _page("Delete the draft?", CANCEL + OK)
ALERT = _page("Saved", OK)
ASK = _page("Password?", CANCEL + OK, PROMPT)


@pytest.mark.parametrize(("page", "answer", "pressed", "typed", "shown"), [
    (CONFIRM, None, "Cancel", None, "Delete the draft?"),
    (CONFIRM, (True, None), "OK", None, "Delete the draft?"),
    (CONFIRM, (False, None), "Cancel", None, "Delete the draft?"),
    (ALERT, (False, None), "OK", None, "Saved"),
    (ASK, (True, "Zebra9Only"), "OK", "Zebra9Only", "Password?"),
], ids=["a confirm is dismissed by default", "accept", "dismiss", "an alert's only button", "a prompt gets the text"])
def test_an_open_page_dialog_is_answered_as_handle_dialogs_says(monkeypatch, page, answer, pressed, typed, shown):
    server = AppiumServer(page=page)
    driver = started_driver(monkeypatch, server, ANDROID)
    if answer is not None:
        driver.handle_dialogs(*answer)

    message = driver.dialog_message()

    button = {"OK": "[700,900][900,1000]", "Cancel": "[400,900][600,1000]"}[pressed]
    assert message == shown
    assert server.commands("click") == [("click", button)]
    assert server.commands("send_keys") == ([("send_keys", "[100,800][900,860]", typed)] if typed else [])


CHROME_PAGE = {
    "mobile: getContexts": [{"webviewName": "CHROMIUM", "pages": [{"url": "http://localhost:8000/dialogs.html"}],
                             "info": {"Android-Package": "com.android.chrome"}}],
    "window_handles": ["tab-1"], "current_window_handle": "tab-1", "current_package": "com.android.chrome",
}


def test_a_look_into_the_page_answers_its_open_dialog_first(monkeypatch):
    server = AppiumServer(answers=CHROME_PAGE, page=CONFIRM)
    driver = started_driver(monkeypatch, server, ANDROID)

    with driver.web_context():
        pass

    names = [entry[0] for entry in server.log]
    assert names.index("click") < names.index("context")
    assert driver.dialog_message() == "Delete the draft?"


def test_a_tap_on_a_chrome_page_answers_the_dialog_it_opens_and_restores_the_idle_wait(monkeypatch):
    server = AppiumServer(answers=CHROME_PAGE)
    driver = started_driver(monkeypatch, server, ANDROID)
    with driver.web_context():
        pass
    server.page = CONFIRM
    driver.handle_dialogs(True)

    driver.press_coordinates(500, 300)

    assert server.commands("click") == [("click", "[700,900][900,1000]")]
    assert server.commands("update_settings") == [("update_settings", {"waitForIdleTimeout": 0}),
                                                  ("update_settings", {"waitForIdleTimeout": 1000})]


def test_a_tap_where_no_chrome_page_was_read_does_not_wait(monkeypatch):
    server = AppiumServer(answers=CHROME_PAGE, page=CONFIRM)
    driver = started_driver(monkeypatch, server, ANDROID)

    driver.press_coordinates(500, 300)

    assert server.commands("get_settings", "update_settings", "click") == []


def test_a_chrome_dialog_with_fields_of_its_own_is_left_alone(monkeypatch):
    sign_in = _page("Sign in to localhost:8000", CANCEL + OK,
                    '<node class="android.widget.EditText" resource-id="com.android.chrome:id/username" bounds="[100,700][900,760]"/>')
    server = AppiumServer(page=sign_in)
    driver = started_driver(monkeypatch, server, ANDROID)
    driver.handle_dialogs(True, "secret")

    assert driver.dialog_message() is None
    assert server.commands("click", "send_keys") == []


def test_ios_refuses_page_dialogs(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), IOS)

    with pytest.raises(OpticsError) as refused:
        driver.handle_dialogs(True)

    assert refused.value.code == Code.E0105
