"""AppiumScreen: what the popup guard reads from one Appium page source."""
import pytest

from optics_framework.common.models import PopupDetect
from optics_framework.engines.drivers.appium_popup import AppiumScreen

TEXT_VIEW, BUTTON = "android.widget.TextView", "android.widget.Button"


def node(tag=TEXT_VIEW, **attrs):
    return f"<{tag} " + " ".join(f'{key.replace("_", "-")}="{value}"' for key, value in attrs.items()) + "/>"


def android(*children):
    return "<hierarchy>" + "".join(children) + "</hierarchy>"


PLAIN = android(node(text="Balance", package="in.app"))
RATE_US = android(
    node(text="Balance", package="in.app"), node(resource_id="android:id/alertTitle", text="Rate Us"),
    node(BUTTON, text="Maybe Later", bounds="[100,200][300,260]"), node(BUTTON, text="Rate Now", bounds="[400,200][600,260]"),
)
UPDATE_PANEL = android(
    node(text="Balance", package="in.app"),
    '<android.widget.LinearLayout resource-id="in.app:id/parentPanel">'
    + node(text="Update ready") + node(BUTTON, resource_id="android:id/button1", text="Install")
    + "</android.widget.LinearLayout>",
)
CAMERA_PROMPT = android(
    "<android.widget.FrameLayout package='com.android.permissioncontroller'><n text='Allow Camera?'/></android.widget.FrameLayout>"
)
IOS_ALERT = (
    "<AppiumAUT><XCUIElementTypeApplication name='Maps'/>"
    "<XCUIElementTypeAlert name='Allow notifications?' label='Allow notifications?'>"
    "<XCUIElementTypeButton name='Allow' label='Allow' x='10' y='20' width='100' height='40'/>"
    "</XCUIElementTypeAlert></AppiumAUT>"
)


class TestDialog:
    @pytest.mark.parametrize(("source", "dialog"), [
        pytest.param(PLAIN, (False, "in_app", "Balance", "Balance"), id="a screen with no dialog"),
        pytest.param(RATE_US, (True, "in_app", "Rate Us", "Rate Us"), id="an in-app dialog title"),
        pytest.param(UPDATE_PANEL, (True, "in_app", "Update ready Install", "Update ready"), id="an in-app dialog panel"),
        pytest.param(CAMERA_PROMPT, (True, "system_alert", "Allow Camera?", "Allow Camera?"), id="an Android permission prompt"),
        pytest.param(IOS_ALERT, (True, "system_alert", "Allow notifications? Allow", "Allow notifications?"), id="an iOS alert"),
        pytest.param("not xml", (False, "in_app", "", ""), id="text that is not XML"),
    ])
    def test_has_dialog_kind_text_and_title(self, source, dialog):
        screen = AppiumScreen(source)
        assert (screen.has_dialog(), screen.kind(), screen.popup_text(), screen.popup_title()) == dialog


class TestPointOf:
    @pytest.mark.parametrize(("target", "point"), [
        pytest.param("Maybe Later", (200, 230), id="visible text"),
        pytest.param("maybe  LATER", (200, 230), id="text in other case and spacing"),
        pytest.param("text=Rate Now", (500, 230), id="a text= locator"),
        pytest.param("text_only:Maybe Later", (200, 230), id="a text_only: locator"),
        pytest.param("xpath=//android.widget.Button[@text='Rate Now']", (500, 230), id="an xpath= locator"),
        pytest.param("xpath=//*[", None, id="an XPath that is not valid"),
        pytest.param("Balance", None, id="a node without bounds"),
        pytest.param("Not on screen", None, id="text not on the screen"),
    ])
    def test_point_of_on_a_dialog(self, target, point):
        assert AppiumScreen(RATE_US).point_of(target) == point

    @pytest.mark.parametrize(("source", "target", "point"), [
        pytest.param(android(node(BUTTON, resource_id="in.app:id/later", bounds="[100,200][300,260]")), "in.app:id/later",
                     (200, 230), id="a resource-id"),
        pytest.param(android(node(BUTTON, resource_id="in.app:id/later", bounds="[100,200][300,260]")), "id:later",
                     (200, 230), id="an id: locator"),
        pytest.param(android(node(BUTTON, text="Later", bounds="[100,200][300,260]", displayed="false"),
                             node(BUTTON, text="Later", bounds="[0,0][10,10]")), "Later", (5, 5), id="the shown one of two"),
        pytest.param(android(node(BUTTON, text="Later", bounds="[100,200][300,260]", enabled="false")), "Later", None,
                     id="a disabled node"),
        pytest.param(android(node(BUTTON, text="Later", bounds="[100,200][100,260]")), "Later", None, id="a node with no width"),
        pytest.param(IOS_ALERT, "Allow", (60, 40), id="an iOS node's x, y, width and height"),
        pytest.param(android(node(BUTTON, text="Later", x="1", y="2", width="0", height="4")), "Later", None,
                     id="x, y, width and height with no width"),
        pytest.param(None, "Allow", None, id="no page source"),
    ])
    def test_point_of(self, source, target, point):
        assert AppiumScreen(source).point_of(target) == point


def test_a_model_is_told_only_what_shows():
    at = {"bounds": "[100,200][300,260]"}
    hidden = f'<n displayed="false">{node(BUTTON, text="Later", **at)}</n>' + node(text="Account 1234", displayed="false")
    screen = AppiumScreen(android(
        '<n resource-id="in.app:id/parentPanel">' + hidden + node(text="Rate Us") + node(BUTTON, text="Later", **at) + "</n>",
        node(text="Balance 99", displayed="false"),
    ))
    assert screen.texts() == ["Rate Us", "Later"]
    assert (screen.popup_title(), screen.popup_text()) == ("Rate Us", "Rate Us Later")
    assert [(way.label, way.action.target) for way in screen.ways_out()[:-1]] == [("tap Later", "/hierarchy/n/android.widget.Button")]


class TestMatches:
    @pytest.mark.parametrize(("detect", "matched", "missed"), [
        pytest.param({"text_contains": ["nothing", "rate"]}, ["text_contains"], "", id="one of several texts"),
        pytest.param({"text_contains": ["nothing"]}, None, "text_contains", id="text not on the screen"),
        pytest.param({"resource_id": "in.app:id/other"}, None, "resource_id", id="a resource-id not on the screen"),
        pytest.param({"text_contains": ["Rate Us"], "resource_id": "android:id/alertTitle", "xpath": "//*[@text='Rate Now']"},
                     ["text_contains", "resource_id", "xpath"], "", id="every key matches"),
        pytest.param({"text_contains": ["Rate Us"], "xpath": "//*[@text='Nope']"}, None, "xpath", id="one key of two misses"),
    ])
    def test_matches(self, detect, matched, missed):
        screen = AppiumScreen(RATE_US)
        assert screen.matches(PopupDetect(**detect)) == matched
        assert screen.missed == missed
