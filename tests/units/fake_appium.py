"""An Appium server for the Appium driver: the sessions it opens, the commands it gets and the answers it gives; and
Chrome standing in for a phone's browser and a TV's web app."""
import re
from contextlib import contextmanager
from types import SimpleNamespace

from appium import webdriver as appium_webdriver
from appium.webdriver.common.appiumby import AppiumBy
from lxml import etree
from selenium.common.exceptions import JavascriptException, NoSuchElementException

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.appium import Appium


class Element:
    """A node of the server's page, as the client gets it back from a lookup."""

    def __init__(self, server, node):
        self.server, self.node = server, node

    @property
    def text(self):
        return self.node.get("text")

    @property
    def rect(self):
        if self.node.get("bounds") is None:
            return {key: int(self.node.get(key)) for key in ("x", "y", "width", "height")}
        (left, top), (right, bottom) = (map(int, corner.split(",")) for corner in
                                        self.node.get("bounds").strip("[]").split("]["))
        return {"x": left, "y": top, "width": right - left, "height": bottom - top}

    @property
    def location(self):
        return {key: self.rect[key] for key in ("x", "y")}

    @property
    def size(self):
        return {key: self.rect[key] for key in ("width", "height")}

    def is_displayed(self):
        return self.node.get("displayed") != "false"

    def get_attribute(self, name):
        return self.node.get("class" if name == "className" else name)

    def send_keys(self, text):
        self.server.received("send_keys", self.node.get("bounds"), text)

    def clear(self):
        self.server.received("clear", self.node.get("bounds"))

    def find_elements(self, by, value):
        return [Element(self.server, node) for node in self.node.xpath("." + AppiumServer.xpath(by, value))]

    def click(self):
        self.server.received("click", self.node.get("bounds"))


class AppiumServer:
    """Each command the client sends is logged, then answered from ``answers`` by its name, or by its script's name:
    an exception is raised, a callable is called with the command's arguments, anything else is returned. A script
    that is not a ``mobile:`` command and has no answer of its own runs in the page, answered as ``"page script"``."""

    def __init__(self, answers=None, page="<hierarchy/>", device=None):
        self.answers, self.page, self.device = dict(answers or {}), page, dict(device or {})
        self.log, self.sessions, self.front = [], 0, None

    def received(self, command, *args):
        self.log.append((command, *args))
        if command not in self.answers:
            return self._unscripted(command, *args)
        answer = self.answers[command]
        if isinstance(answer, BaseException):
            raise answer
        return answer(*args) if callable(answer) else answer

    def _unscripted(self, command, *args):
        """The device's own answer: the app in front is the last one the session opened."""
        if command == "activate_app":
            self.front = args[0]
        elif command == "mobile: startActivity":
            self.front = args[0]["intent"].split("/")[0]
        elif command == "current_package":
            return self.front
        elif command == "mobile: activeAppInfo":
            return {"bundleId": self.front}
        return None

    def opened(self, capabilities):
        if capabilities.get("appium:autoLaunch", capabilities.get("autoLaunch", True)):
            self.front = next((capabilities[key] for key in ("appium:appPackage", "appPackage", "appium:bundleId",
                                                              "bundleId") if key in capabilities), self.front)

    def commands(self, *names):
        return [entry for entry in self.log if entry[0] in names]

    @staticmethod
    def xpath(by, value):
        if by == AppiumBy.ID:
            return f"//*[@resource-id='{value}']"
        if by == AppiumBy.CLASS_NAME:
            return f"//*[@class='{value}']"
        if by == AppiumBy.ACCESSIBILITY_ID:
            return f"//*[@name='{value}']"
        if by == AppiumBy.CSS_SELECTOR:
            if not value.startswith("#"):
                raise NotImplementedError(f"the fake page finds CSS ids only, not {value!r}")
            return f"//*[@id='{value[1:]}']"
        return value

    def nodes(self, by, value):
        return [Element(self, node) for node in etree.fromstring(self.page.encode()).getroottree().xpath(self.xpath(by, value))]

    @property
    def remote(self):
        server = self

        class SwitchTo:
            @property
            def active_element(self):
                return server.received("active_element")

            @property
            def alert(self):
                return SimpleNamespace(text=server.received("alert_text"))

            def context(self, name):
                server.received("context", name)

            def window(self, handle):
                server.received("window", handle)

        class Remote:
            def __init__(self, command_executor=None, options=None, client_config=None, **_):
                reply = self.execute("newSession", {"capabilities": options.to_capabilities()})["value"]
                self.session_id, self.capabilities = reply["sessionId"], reply["capabilities"]
                self.command_executor = self
                self.switch_to = SwitchTo()

            def add_command(self, name, method, path):
                pass

            def execute(self, command, params=None):
                if command == "newSession":
                    server.sessions += 1
                    requested = params["capabilities"]
                    session_id = server.received("new_session", requested) or f"session-{server.sessions}"
                    server.opened(requested)
                    return {"value": {"sessionId": session_id, "capabilities": {**requested, **server.device}}}
                return server.received(command, params)

            def execute_script(self, script, *args):
                if script in server.answers or script.startswith("mobile:"):
                    return server.received(script, *args)
                return server.received("page script", script, *args)

            current_package = property(lambda self: server.received("current_package"))
            current_context = property(lambda self: server.received("current_context"))
            contexts = property(lambda self: server.received("contexts"))
            window_handles = property(lambda self: server.received("window_handles"))
            current_window_handle = property(lambda self: server.received("current_window_handle"))

            @property
            def page_source(self):
                return server.received("page_source") or server.page

            def find_element(self, by, value):
                found = server.nodes(by, value)
                if not found:
                    raise NoSuchElementException(value)
                return found[0]

            def find_elements(self, by, value):
                return server.nodes(by, value)

            def get_window_size(self):
                return server.received("get_window_size") or {"width": 1000, "height": 2000}

            def get_settings(self):
                return server.received("get_settings") or {"waitForIdleTimeout": 1000}

            def update_settings(self, settings):
                server.received("update_settings", settings)

            def press_keycode(self, keycode, metastate=None):
                server.received("press_keycode", keycode)

            def tap(self, positions, duration=None):
                server.received("tap", positions)

            def get_log(self, log_type):
                return self.execute("getLog", {"type": log_type})["value"]

            def get_clipboard_text(self):
                return server.received("get_clipboard_text")

            def set_clipboard_text(self, text, label=None):
                return server.received("set_clipboard_text", text, label)

            def activate_app(self, app_id):
                server.received("activate_app", app_id)

            def terminate_app(self, app_id):
                server.received("terminate_app", app_id)

            def background_app(self, seconds):
                server.received("background_app", seconds)

            orientation = property(lambda self: server.received("orientation"),
                                   lambda self, value: server.received("set_orientation", value))

            def quit(self):
                server.received("quit")

        return Remote


def appium_driver(monkeypatch, server, capabilities, **config):
    """An Appium driver built from its config entry and the project ``config``, whose sessions open on ``server``."""
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
    sdk = EventSDK(ConfigHandler(Config(**config)))
    return Appium({"url": "http://appium.test:4723", "capabilities": capabilities}, event_sdk=sdk)


def started_driver(monkeypatch, server, capabilities, **config):
    """``appium_driver`` with its session already started on ``server``."""
    driver = appium_driver(monkeypatch, server, capabilities, **config)
    driver.start_session()
    return driver


class ChromeOnAPhone:
    """Chrome as ``AppiumWeb`` reaches a phone's browser, without the phone: the page fills the screen, a CSS pixel to
    a screen pixel."""

    def __init__(self, browser):
        self.driver = browser

    @staticmethod
    def native_ui_platform():
        return "android"

    @contextmanager
    def web_context(self, queries=()):
        yield self.driver

    def web_element_screen_rect(self, element):
        rect = self.driver.execute_script("return arguments[0].getBoundingClientRect().toJSON();", element)
        return {key: round(rect[key]) for key in ("x", "y", "width", "height")}


# What the TV scripts keep out to stay ES5, as webOS 4 (Chrome 53) and Tizen 5.5 (Chrome 69) need: arrow functions,
# let and const, template literals, spread, destructuring, optional chaining, ?? and globalThis.
_NOT_ES5 = re.compile(r"=>|\b(?:let|const)\s|`|\.\.\.|(?<![\w\])])\[[\w\s,]*\]\s*=(?!=)|\?\.(?!\d)|\?\?|\bglobalThis\b")


class ChromeOnATv:
    """Chrome as ``AppiumFindElement`` reaches a TV's web app, without the TV: the page fills the screen, a script
    must be ES5, and the page has no ``getRootNode``, which webOS 4 lacks."""

    def __init__(self, browser):
        self.browser = browser

    @staticmethod
    def is_web_ui():
        return True

    @staticmethod
    def is_web_page():
        return True

    def find_element(self, by, value):
        return self.browser.find_element(by, value)

    def execute_script(self, script, *args):
        if found := _NOT_ES5.search(script):
            raise JavascriptException(f"SyntaxError: Unexpected token {found[0]!r}")
        return self.browser.execute_script("delete Node.prototype.getRootNode;" + script, *args)

    def app_areas(self):
        return [{"x": 0, "y": 0, **self.browser.get_window_size()}]
