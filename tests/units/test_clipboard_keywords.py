"""Unit tests for Set Clipboard Text and Get Clipboard Text keywords."""
import base64
import pytest
from unittest.mock import MagicMock, patch

from optics_framework.common.error import Code, OpticsError


@pytest.fixture()
def action_keyword():
    """ActionKeyword with all builder dependencies mocked out."""
    from optics_framework.api.action_keyword import ActionKeyword

    builder = MagicMock()
    builder.session_config.capture_dir = None
    builder.session_config.popup_rules = {}
    builder.session_config.ai_self_heal = False
    builder.get_driver.return_value = MagicMock()
    builder.get_element_source.return_value = MagicMock()
    builder.get_image_detection.return_value = None
    builder.get_text_detection.return_value = None
    return ActionKeyword(builder)


class TestSetClipboardText:
    def test_calls_driver_set_clipboard(self, action_keyword):
        action_keyword.driver.set_clipboard = MagicMock()
        action_keyword.set_clipboard_text("HELLO")
        action_keyword.driver.set_clipboard.assert_called_once_with("HELLO")

    def test_strips_secret_prefix_before_driver_call(self, action_keyword):
        action_keyword.driver.set_clipboard = MagicMock()
        with patch("optics_framework.api.action_keyword.register_marked_secret") as mock_reg:
            action_keyword.set_clipboard_text("@:my-token")
        action_keyword.driver.set_clipboard.assert_called_once_with("my-token")
        mock_reg.assert_called_once_with("@:my-token")

    def test_plain_text_does_not_register_secret(self, action_keyword):
        action_keyword.driver.set_clipboard = MagicMock()
        with patch("optics_framework.api.action_keyword.register_marked_secret") as mock_reg:
            action_keyword.set_clipboard_text("plain text")
        mock_reg.assert_not_called()

    def test_at_sign_alone_is_not_a_secret_prefix(self, action_keyword):
        action_keyword.driver.set_clipboard = MagicMock()
        with patch("optics_framework.api.action_keyword.register_marked_secret") as mock_reg:
            action_keyword.set_clipboard_text("@username")
        action_keyword.driver.set_clipboard.assert_called_once_with("@username")
        mock_reg.assert_not_called()

    def test_unsupported_driver_raises_e0105(self, action_keyword):
        action_keyword.driver.set_clipboard = MagicMock(
            side_effect=OpticsError(Code.E0105, message="not supported")
        )
        with pytest.raises(OpticsError) as exc_info:
            action_keyword.set_clipboard_text("text")
        assert exc_info.value.code == Code.E0105


class TestGetClipboardText:
    def test_returns_clipboard_value(self, action_keyword):
        action_keyword.driver.get_clipboard = MagicMock(return_value="SAVE20")
        assert action_keyword.get_clipboard_text() == "SAVE20"

    def test_returns_empty_string_for_empty_clipboard(self, action_keyword):
        action_keyword.driver.get_clipboard = MagicMock(return_value="")
        assert action_keyword.get_clipboard_text() == ""

    def test_unsupported_driver_raises_e0105(self, action_keyword):
        action_keyword.driver.get_clipboard = MagicMock(
            side_effect=OpticsError(Code.E0105, message="not supported")
        )
        with pytest.raises(OpticsError) as exc_info:
            action_keyword.get_clipboard_text()
        assert exc_info.value.code == Code.E0105


appium_available = pytest.mark.skipif(
    __import__("importlib.util", fromlist=["find_spec"]).find_spec("appium") is None,
    reason="appium extra not installed",
)


@appium_available
class TestAppiumClipboard:
    def test_set_clipboard_base64_encodes(self):
        from optics_framework.engines.drivers.appium import Appium
        inner = MagicMock()
        with patch.object(Appium, "_require_driver", return_value=inner):
            drv = object.__new__(Appium)
            Appium.set_clipboard(drv, "hello")
        encoded = base64.b64encode(b"hello").decode()
        inner.execute_script.assert_called_once_with(
            "mobile: setClipboard",
            {"content": encoded, "contentType": "plaintext"},
        )

    def test_set_clipboard_unicode(self):
        from optics_framework.engines.drivers.appium import Appium
        inner = MagicMock()
        text = "\u3053\u3093\u306b\u3061\u306f"
        with patch.object(Appium, "_require_driver", return_value=inner):
            drv = object.__new__(Appium)
            Appium.set_clipboard(drv, text)
        expected = base64.b64encode(text.encode()).decode()
        inner.execute_script.assert_called_once_with(
            "mobile: setClipboard",
            {"content": expected, "contentType": "plaintext"},
        )

    def test_get_clipboard_decodes_base64(self):
        from optics_framework.engines.drivers.appium import Appium
        encoded = base64.b64encode(b"SAVE20").decode()
        inner = MagicMock()
        inner.execute_script.return_value = encoded
        with patch.object(Appium, "_require_driver", return_value=inner):
            drv = object.__new__(Appium)
            result = Appium.get_clipboard(drv)
        assert result == "SAVE20"
        inner.execute_script.assert_called_once_with(
            "mobile: getClipboard", {"contentType": "plaintext"},
        )

    def test_get_clipboard_empty_response(self):
        from optics_framework.engines.drivers.appium import Appium
        inner = MagicMock()
        inner.execute_script.return_value = None
        with patch.object(Appium, "_require_driver", return_value=inner):
            drv = object.__new__(Appium)
            assert Appium.get_clipboard(drv) == ""

    def test_get_clipboard_empty_string_response(self):
        from optics_framework.engines.drivers.appium import Appium
        inner = MagicMock()
        inner.execute_script.return_value = ""
        with patch.object(Appium, "_require_driver", return_value=inner):
            drv = object.__new__(Appium)
            assert Appium.get_clipboard(drv) == ""


class TestDriverInterfaceDefaults:
    @pytest.fixture()
    def stub_driver(self):
        """Minimal concrete subclass of DriverInterface with all abstract methods stubbed."""
        from optics_framework.common.driver_interface import DriverInterface

        class _Stub(DriverInterface):
            def launch_app(self, *a, **kw): ...
            def launch_other_app(self, *a, **kw): ...
            def get_app_version(self): return ""
            def press_coordinates(self, *a, **kw): ...
            def press_element(self, *a, **kw): ...
            def press_percentage_coordinates(self, *a, **kw): ...
            def enter_text(self, *a, **kw): ...
            def press_keycode(self, *a, **kw): ...
            def enter_text_element(self, *a, **kw): ...
            def enter_text_using_keyboard(self, *a, **kw): ...
            def clear_text(self, *a, **kw): ...
            def clear_text_element(self, *a, **kw): ...
            def swipe(self, *a, **kw): ...
            def swipe_percentage(self, *a, **kw): ...
            def swipe_element(self, *a, **kw): ...
            def scroll(self, *a, **kw): ...
            def get_text_element(self, *a): return ""
            def force_terminate_app(self, *a, **kw): ...
            def terminate(self): ...
            def get_driver_session_id(self): return None
            def execute_script(self, *a, **kw): ...

        return _Stub()

    def test_set_clipboard_raises_unsupported(self, stub_driver):
        with pytest.raises(OpticsError) as exc:
            stub_driver.set_clipboard("x")
        assert exc.value.code == Code.E0105

    def test_get_clipboard_raises_unsupported(self, stub_driver):
        with pytest.raises(OpticsError) as exc:
            stub_driver.get_clipboard()
        assert exc.value.code == Code.E0105

    def test_supports_returns_false_for_base_clipboard(self, stub_driver):
        assert stub_driver.supports("set_clipboard") is False
        assert stub_driver.supports("get_clipboard") is False
