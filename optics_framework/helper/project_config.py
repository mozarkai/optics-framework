"""Interactive builder for a project-specific ``config.yaml``.

Asks the beginner only about the platform they picked (a Selenium user never
sees an Appium question), then renders a fully commented config file that keeps
the explanatory comments of the ``_STARTER_CONFIG`` template in
``initialize.py`` — which is why the output is built as text rather than
serialised from a model with ``yaml.dump``.

Answers schema (normalised):
  platform:       "android" | "ios" | "desktop" | "web-playwright" | "web-chrome" | "web-selenium" | "bluetooth" | "mainframe"
  mainframe:      tn3270_url, tn3270_model, tn3270_codepage, tn3270_lu_name
  android:        device_name, platform_name, app_package, app_activity,
                  appium_url
  ios:            device_name, platform_name, bundle_id, appium_url
  desktop:        platform_name (Mac | Linux | Windows), app, appium_url
  web-selenium:   selenium_url
  web-playwright: browser, headless (bool)
  web-chrome:     chrome_profile (a selector from `optics chrome status`; blank for the default browser)
  bluetooth:      ble_platform, ble_serial, width, height, ble_screen (camera | usb | none),
                  camera_url
  common:         ocr (bool), log_level (str, default "INFO")
"""
import os
import sys
from pathlib import Path

import yaml
from rich.prompt import Confirm, Prompt

from optics_framework.common import safe_fs
from optics_framework.common.config_handler import load_project_yaml
from optics_framework.engines.vision_models.ocr_models import preferred_local_engine
from optics_framework.helper.onboarding import blank_line

# Every platform maps to exactly ONE action driver; that driver owns the
# matching ``<driver>_*`` elements sources.
_DRIVER_BY_PLATFORM = {
    "android": "appium",
    "ios": "appium",
    "desktop": "appium",
    "web-selenium": "selenium",
    "web-playwright": "playwright",
    "web-chrome": "chrome",
    "bluetooth": "ble",
    "mainframe": "tn3270",
}

_ELEMENTS_SOURCES_BY_DRIVER = {
    "appium": ["appium_find_element", "appium_page_source", "appium_web", "appium_screenshot"],
    "selenium": ["selenium_find_element", "selenium_page_source", "selenium_screenshot"],
    "playwright": ["playwright_find_element", "playwright_page_source", "playwright_screenshot"],
    "chrome": ["chrome_screen"],
    "ble": ["camera_screenshot", "usb_screenshot"],
    "tn3270": ["tn3270_screen"],
}

_SOURCE_GROUP_TITLES = {
    "appium": "Appium locators / page source / web pages / screenshots:",
    "selenium": "Selenium locators / page source / screenshots:",
    "playwright": "Playwright locators / page source / screenshots:",
    "chrome": "Your own browser through the Optics Chrome Bridge (locators, page source, screenshots):",
    "ble": "A camera over the screen, or USB screenshots of a phone (work with any driver):",
    "tn3270": "Mainframe 3270 terminal screen (XML, fields, PF keys, CRT capture):",
}

_CAPABILITIES_KEY = "      capabilities:"
_BLE_PLATFORMS = ["ios", "android", "macos", "windows", "linux"]

_PLATFORMS_BY_DOMAIN = {
    "mobile": (["android", "ios"], "android"),
    "web": (["web-playwright", "web-chrome", "web-selenium"], "web-playwright"),
    "desktop": (["desktop"], "desktop"),
    "bluetooth": (["bluetooth"], "bluetooth"),
    "mainframe": (["mainframe"], "mainframe"),
}

_APPIUM_URL = "http://127.0.0.1:4723"
_DEFAULT_IOS_DEVICE = "iPhone 15"
_DESKTOP_APPS = {"Mac": "com.apple.TextEdit", "Linux": "gedit", "Windows": "notepad.exe"}


def _this_desktop() -> str:
    return {"darwin": "Mac", "win32": "Windows"}.get(sys.platform, "Linux")


def _quote(value: object) -> str:
    """Render a value as a double-quoted YAML scalar (embedded quotes folded
    to singles so the generated file always stays parseable)."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', "'") + '"'


def _enabled(enabled: bool) -> str:
    return "true" if enabled else "false"


def _ask(question: str, **kwargs) -> str:
    blank_line()
    return Prompt.ask(question, **kwargs)


def _confirm(question: str, **kwargs) -> bool:
    blank_line()
    return Confirm.ask(question, **kwargs)


def _ask_pixels(question: str, default: int) -> int:
    while True:
        value = _ask(question, default=str(default)).strip()
        if value.isdigit() and int(value) > 0:
            return int(value)


def _detected_dongle() -> str:
    try:
        import airhand
    except ImportError:
        return ""
    found = airhand.serial_numbers()
    return found[0] if len(found) == 1 else ""


def _ask_mainframe(answers: dict) -> None:
    answers["tn3270_url"] = _ask("TN3270 host URL (tn3270:// or tn3270s://)", default=_DEFAULT_TN3270_URL)
    answers["tn3270_model"] = _ask(
        "Terminal model",
        choices=[_DEFAULT_TN3270_MODEL, "IBM-3278-3-E", "IBM-3278-4-E", "IBM-3278-5-E"],
        default=_DEFAULT_TN3270_MODEL,
    )
    answers["tn3270_codepage"] = _ask("EBCDIC codepage", default=_DEFAULT_TN3270_CODEPAGE)
    answers["tn3270_lu_name"] = _ask("LU name (optional, blank for pool)", default="")


def _ask_bluetooth(answers: dict) -> None:
    answers["ble_platform"] = _ask(
        "Which device does the dongle drive?", choices=_BLE_PLATFORMS, default="ios")
    answers["ble_serial"] = _ask(
        "ESP32 USB serial number from airhand list (empty: the only plugged-in board)",
        default=_detected_dongle())
    answers["width"] = _ask_pixels("Screen width in pixels", 1080)
    answers["height"] = _ask_pixels("Screen height in pixels", 1920)
    screens = ["camera", "usb", "none"] if answers["ble_platform"] in ("ios", "android") else ["camera", "none"]
    answers["ble_screen"] = _ask("How does Optics see the screen?", choices=screens, default="camera")
    while answers["ble_screen"] == "camera" and not answers.get("camera_url"):
        answers["camera_url"] = _ask("Camera screenshot URL").strip()


_DEFAULT_APP_ID = "com.example.app"
_DEFAULT_ANDROID_ACTIVITY = "com.example.app.MainActivity"
_DEFAULT_TN3270_URL = "tn3270://127.0.0.1:3270"
_DEFAULT_TN3270_MODEL = "IBM-3278-2-E"
_DEFAULT_TN3270_CODEPAGE = "cp037"


def ask_platform(domain: str | None = None) -> str:
    """The platform to configure, offered only from ``domain`` when one is given."""
    choices, default = _PLATFORMS_BY_DOMAIN.get(domain or "", (list(_DRIVER_BY_PLATFORM), "android"))
    return choices[0] if len(choices) == 1 else _ask("What are you automating?", choices=choices, default=default)


def prompt_project_config(domain: str | None = None, platform: str | None = None) -> dict:
    """Ask the beginner about their target, one platform at a time.

    When ``domain`` is given (quickstart already knows whether the user picked
    mobile or web), the platform question only offers that domain's platforms —
    so a mobile user can never pick an engine they didn't install.
    When ``platform`` is already chosen (e.g. ``--platform ios``), the platform
    question is skipped altogether.
    ``domain=None`` (standalone ``optics configure``) offers all platforms.

    Question order (stable — callers' tests rely on it): platform (unless
    ``platform`` is given), then only that platform's fields, then the shared
    OCR / log-level questions."""
    chosen_platform = platform if platform in _DRIVER_BY_PLATFORM else ask_platform(domain)
    answers: dict = {"platform": chosen_platform}
    if chosen_platform == "desktop":
        answers.update(_desktop_answers())
    elif chosen_platform == "android":
        answers["device_name"] = _ask(
            "Device or emulator name (see `adb devices`)",
            default="emulator-5554")
        answers["platform_name"] = _ask(
            "Platform name", default="Android")
        answers["app_package"] = _ask(
            "App package id (e.g. com.example.app)", default=_DEFAULT_APP_ID)
        answers["app_activity"] = _ask(
            "App main activity (e.g. com.example.app.MainActivity)",
            default=_DEFAULT_ANDROID_ACTIVITY)
        answers["appium_url"] = _ask_appium_url()
    elif chosen_platform == "ios":
        # iOS launches apps by bundle identifier — appPackage/appActivity are
        # Android-only capabilities and would be ignored (or rejected) by
        # XCUITest.
        answers["device_name"] = _ask(
            "Device or simulator name", default=_DEFAULT_IOS_DEVICE)
        answers["platform_name"] = _ask(
            "Platform name", default="iOS")
        answers["bundle_id"] = _ask(
            "Bundle identifier (e.g. com.example.app)", default=_DEFAULT_APP_ID)
        answers["appium_url"] = _ask_appium_url()
    elif chosen_platform == "web-selenium":
        answers["selenium_url"] = _ask(
            "Selenium/WebDriver server URL", default="http://127.0.0.1:4444/wd/hub")
    elif chosen_platform == "web-chrome":
        answers["chrome_profile"] = _ask(
            "Profile: a selector from `optics chrome status` (blank for the default browser)", default="")
    elif chosen_platform == "bluetooth":
        _ask_bluetooth(answers)
    elif chosen_platform == "mainframe":
        _ask_mainframe(answers)
    else:  # web-playwright
        answers["browser"] = _ask(
            "Which browser?", choices=["chromium", "firefox", "webkit"],
            default="chromium")
        answers["headless"] = _confirm(
            "Run headless (no browser window)?", default=False)
    answers["ocr_engine"] = preferred_local_engine()
    answers["ocr"] = _confirm(
        f"Also find elements by on-screen text ({answers['ocr_engine']})? Useful when there "
        "are no stable locators.", default=_reads_screen(answers))
    answers["log_level"] = _ask(
        "Log level", choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO")
    return answers


def default_project_config(domain: str | None = None, platform: str | None = None) -> dict:
    """Default answers for non-interactive config generation — mirrors hitting Enter on every prompt."""
    chosen = platform if platform in _DRIVER_BY_PLATFORM else _PLATFORMS_BY_DOMAIN.get(domain or "", ((), "android"))[1]
    answers: dict = {"platform": chosen}
    if chosen == "desktop":
        platform_name = _this_desktop()
        answers.update(platform_name=platform_name, app=_DESKTOP_APPS[platform_name], appium_url=_APPIUM_URL)
    elif chosen == "android":
        answers.update(
            device_name="emulator-5554",
            platform_name="Android",
            app_package=_DEFAULT_APP_ID,
            app_activity=_DEFAULT_ANDROID_ACTIVITY,
            appium_url=_APPIUM_URL,
        )
    elif chosen == "ios":
        answers.update(
            device_name=_DEFAULT_IOS_DEVICE,
            platform_name="iOS",
            bundle_id=_DEFAULT_APP_ID,
            appium_url=_APPIUM_URL,
        )
    elif chosen == "web-selenium":
        answers["selenium_url"] = "http://127.0.0.1:4444/wd/hub"
    elif chosen == "web-chrome":
        answers["chrome_profile"] = ""
    elif chosen == "bluetooth":
        # USB screen reading needs no camera URL, so non-interactive Bluetooth stays valid without prompts.
        answers.update(ble_platform="ios", ble_serial=_detected_dongle(), width=1080, height=1920, ble_screen="usb")
    elif chosen == "mainframe":
        answers.update(
            tn3270_url=_DEFAULT_TN3270_URL,
            tn3270_model=_DEFAULT_TN3270_MODEL,
            tn3270_codepage=_DEFAULT_TN3270_CODEPAGE,
            tn3270_lu_name="",
        )
    else:  # web-playwright
        answers.update(browser="chromium", headless=False)
    answers["ocr_engine"] = preferred_local_engine()
    answers["ocr"] = _reads_screen(answers)
    answers["log_level"] = "INFO"
    return answers


def _desktop_answers() -> dict:
    platform_name = _ask("Which desktop?", choices=list(_DESKTOP_APPS), default=_this_desktop())
    return {
        "platform_name": platform_name,
        "app": _ask("App to launch: a bundle id or .app path on macOS, an executable elsewhere",
                    default=_DESKTOP_APPS[platform_name]),
        "appium_url": _ask_appium_url(),
    }


def _header(platform: str, driver: str) -> list[str]:
    setup = ["#   2. Connect your browser once:", "#      optics chrome setup"] if driver == "chrome" else [
        "#   2. Install its packages if you haven't:", f"#      optics setup --install {driver}"]
    return [
        "# Optics Framework project configuration.",
        f"# Generated for the {platform} platform by optics.",
        "#",
        "# Getting started:",
        "#   1. Your driver is already enabled below; replace anything that",
        "#      still shows an example value.",
        *setup,
        "#   3. Validate everything with  optics doctor <this-folder>",
        "#",
        "# Full reference: https://optics-framework.org/docs/reference/config?ref=config",
        "",
    ]


def _appium_block(answers: dict, enabled: bool) -> list[str]:
    platform = answers.get("platform", "android")
    return [
        *(_DESKTOP_COMMENT if platform == "desktop" else _MOBILE_COMMENT),
        "  - appium:",
        f"      enabled: {_enabled(enabled)}",
        f"      url: {_quote(answers.get('appium_url') or _APPIUM_URL)}",
        _CAPABILITIES_KEY,
        *_CAPABILITIES.get(platform, _android_capabilities)(answers),
    ]


def _android_capabilities(answers: dict) -> list[str]:
    return [
        f"        appPackage: {_quote(answers.get('app_package') or _DEFAULT_APP_ID)}",
        "        appActivity: "
        + _quote(answers.get("app_activity") or _DEFAULT_ANDROID_ACTIVITY),
        "        automationName: UiAutomator2",
        f"        deviceName: {_quote(answers.get('device_name') or 'emulator-5554')}",
        f"        platformName: {_quote(answers.get('platform_name') or 'Android')}",
    ]


def _ios_capabilities(answers: dict) -> list[str]:
    """XCUITest launches apps by bundleId; appPackage/appActivity are Android-only and must not appear here."""
    return [
        f"        bundleId: {_quote(answers.get('bundle_id') or _DEFAULT_APP_ID)}",
        "        automationName: XCUITest",
        f"        deviceName: {_quote(answers.get('device_name') or _DEFAULT_IOS_DEVICE)}",
        f"        platformName: {_quote(answers.get('platform_name') or 'iOS')}",
    ]


def _ask_appium_url() -> str:
    return _ask("Appium server URL", default=_APPIUM_URL)


_MOBILE_COMMENT = [
    "  # Native Android/iOS via Appium. Needs a running Appium server and a",
    "  # connected device/emulator.  Install:  optics setup --install appium",
]

_DESKTOP_COMMENT = [
    "  # Desktop apps via Appium and appium-xa11y-driver. Needs a running Appium server.",
    "  # Install:  optics setup --install appium",
    "  #           appium driver install --source=npm appium-xa11y-driver",
]


def _desktop_capabilities(answers: dict) -> list[str]:
    platform_name = answers.get("platform_name") or _this_desktop()
    return [
        f"        platformName: {_quote(platform_name)}",
        "        automationName: Xa11y",
        f"        app: {_quote(answers.get('app') or _DESKTOP_APPS.get(platform_name, 'gedit'))}",
    ]


_CAPABILITIES = {"ios": _ios_capabilities, "desktop": _desktop_capabilities}


def _ble_block(answers: dict, enabled: bool) -> list[str]:
    serial = answers.get("ble_serial")
    return [
        "  # Any device that accepts a Bluetooth keyboard and mouse, through an ESP32 that",
        "  # airhand setup has flashed; frame is the screen size in pixels.  Install:  optics setup --install ble",
        "  - ble:",
        f"      enabled: {_enabled(enabled)}",
        _CAPABILITIES_KEY,
        *([f"        serial: {_quote(serial)}"] if serial else []),
        f"        platform: {answers.get('ble_platform') or 'ios'}",
        f"        frame: {{width: {answers.get('width') or 1080}, height: {answers.get('height') or 1920}}}",
    ]


def _tn3270_block(answers: dict, enabled: bool) -> list[str]:
    lu_name = answers.get("tn3270_lu_name")
    return [
        "  # IBM z/OS TN3270E mainframe terminal.  Install:  optics setup --install tn3270",
        "  - tn3270:",
        f"      enabled: {_enabled(enabled)}",
        f"      url: {_quote(answers.get('tn3270_url') or _DEFAULT_TN3270_URL)}",
        _CAPABILITIES_KEY,
        f"        model: {_quote(answers.get('tn3270_model') or _DEFAULT_TN3270_MODEL)}",
        f"        codepage: {_quote(answers.get('tn3270_codepage') or _DEFAULT_TN3270_CODEPAGE)}",
        *([f"        lu_name: {_quote(lu_name)}"] if lu_name else []),
    ]


def _chrome_block(answers: dict, enabled: bool) -> list[str]:
    profile = answers.get("chrome_profile")
    # A label can hold a "$", which the config would read as an environment reference.
    caps = [_CAPABILITIES_KEY, f"        profile: {_quote(profile.replace('$', '$$'))}"] if profile else ["      capabilities: {}"]
    return [
        "  # Your own signed-in Chrome, Brave or Edge through the Optics Chrome Bridge.  Setup:  optics chrome setup",
        "  - chrome:",
        f"      enabled: {_enabled(enabled)}",
        *caps,
    ]


def _driver_sources_section(answers: dict, driver: str) -> list[str]:
    lines = [
        "driver_sources:",
        *_appium_block(answers, enabled=driver == "appium"),
        "  # Web via a Selenium/WebDriver server.  Install:  optics setup --install selenium",
        "  - selenium:",
        f"      enabled: {_enabled(driver == 'selenium')}",
        "      url: "
        + _quote(answers.get("selenium_url") or "http://localhost:4444/wd/hub"),
        "      capabilities: {}",
        "  # Web via Playwright (no external server).  Install:  optics setup --install playwright",
        "  - playwright:",
        f"      enabled: {_enabled(driver == 'playwright')}",
        _CAPABILITIES_KEY,
        f"        browser: {answers.get('browser') or 'chromium'}",
        f"        headless: {_enabled(bool(answers.get('headless', False)))}",
        *_chrome_block(answers, enabled=driver == "chrome"),
        *_ble_block(answers, enabled=driver == "ble"),
        *_tn3270_block(answers, enabled=driver == "tn3270"),
        "",
    ]
    return lines


def _camera_capabilities(answers: dict) -> list[str]:
    url = answers.get("camera_url")
    if not url:
        return []
    return [
        _CAPABILITIES_KEY,
        f"        url: {_quote(url)}",
        f"        out_width: {answers.get('width') or 1080}",
        f"        out_height: {answers.get('height') or 1920}",
    ]


def _reads_screen(answers: dict) -> bool:
    return bool(answers.get("camera_url")) or answers.get("ble_screen") == "usb"


def _elements_sources_section(driver: str, answers: dict) -> list[str]:
    wanted = _ELEMENTS_SOURCES_BY_DRIVER[driver]
    if driver == "ble":
        if answers.get("ble_screen") == "usb":
            wanted = ["usb_screenshot"]
        elif answers.get("camera_url"):
            wanted = ["camera_screenshot"]
        else:
            wanted = []
    lines = ["elements_sources:"]
    for group, sources in _ELEMENTS_SOURCES_BY_DRIVER.items():
        lines.append(f"  # {_SOURCE_GROUP_TITLES[group]}")
        for source in sources:
            lines.append(f"  - {source}:")
            lines.append(f"      enabled: {_enabled(source in wanted)}")
            if source == "camera_screenshot":
                lines += _camera_capabilities(answers)
        lines.append("")
    return lines


def ocr_entry(engine: str) -> str:
    return f"  - {engine}:{' ' * max(1, 18 - len(engine))}# install: optics setup --install {engine}"


def _vision_sections(answers: dict) -> list[str]:
    return [
        "# Optional vision fallbacks: locate elements by on-screen text (OCR) or image.",
        "text_detection:",
        ocr_entry(answers.get("ocr_engine") or "rapidocr"),
        f"      enabled: {_enabled(bool(answers.get('ocr', False)))}",
        "image_detection:",
        "  - templatematch:",
        "      enabled: false",
        "",
    ]


def render_project_config(answers: dict) -> str:
    """Render the commented ``config.yaml`` TEXT for the given answers.

    Pure function — no prompts, no filesystem. Missing keys fall back to the
    same example values the interactive flow suggests. Exactly one driver plus
    its matching elements sources end up ``enabled: true`` (plus the
    ``answers["ocr_engine"]`` OCR engine when ``answers["ocr"]``); every other entry stays listed
    but disabled so the file doubles as a reference."""
    platform = answers.get("platform")
    if platform not in _DRIVER_BY_PLATFORM:
        platform = "android"
    driver = _DRIVER_BY_PLATFORM[platform]

    sections: list[str] = [
        *_header(platform, driver),
        *_driver_sources_section(answers, driver),
        *_elements_sources_section(driver, answers),
        *_vision_sections(answers),
        f"log_level: {answers.get('log_level') or 'INFO'}",
        "json_log: true",
        "file_log: true",
    ]
    return "\n".join(sections) + "\n"


def enables_platform(config_path: str, platform: str) -> bool:
    """Whether the config.yaml at ``config_path`` enables the driver of ``platform`` at its top level."""
    driver = _DRIVER_BY_PLATFORM[platform]
    sources = load_project_yaml(config_path).get("driver_sources") or []
    return any((details or {}).get("enabled") for source in sources for name, details in source.items() if name == driver)


def write_project_config(folder: str, text: str) -> str:
    """Write ``text`` with the project's ``name`` to ``<folder>/config.yaml``
    (creating ``folder`` if needed) and return the written path.

    The name is the one the replaced config.yaml held, else the folder's name,
    so the report keeps it wherever the project is unpacked. Overwrites
    unconditionally — the caller owns any confirm-before-overwrite UX (see
    ``quickstart.py``, which asks before clobbering a template)."""
    path = os.path.join(folder, "config.yaml")
    safe_fs.write_text(path, _with_name(text, _project_name(path)))
    return path


def _project_name(config_path: str) -> str:
    """The ``name`` config.yaml holds as written, else its folder's name with ``$`` kept literal."""
    try:
        saved = load_project_yaml(config_path)
    except (OSError, yaml.YAMLError):
        saved = None
    name = saved.get("name") if isinstance(saved, dict) else None
    if isinstance(name, str) and name:
        return name
    return Path(config_path).parent.resolve().name.replace("$", "$$")


def _with_name(text: str, name: str) -> str:
    """Put a ``name:`` line after the config's leading comment block."""
    lines = text.splitlines(keepends=True)
    after_header = next(
        (i for i, line in enumerate(lines) if line.strip() and not line.startswith("#")), len(lines))
    lines.insert(after_header, yaml.safe_dump({"name": name}) + "\n")
    return "".join(lines)
