"""``optics doctor`` — environment and project health check.

Uses ``load_project_yaml`` instead of ``ConfigHandler`` so inspecting a project
never creates ``execution_output/`` as a side effect.
"""
import importlib
import json
import os
import platform
import shutil
import socket
import subprocess  # nosec B404
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlparse

import requests
import yaml
from pydantic import TypeAdapter, ValidationError
from rich.cells import cell_len
from rich.text import Text

from optics_framework.common.config_handler import (
    PROJECT_CONFIG_NAMES,
    ProjectConfigRefused,
    config_from,
    expand_env,
    find_project_config,
    is_devices_block,
    load_project_yaml,
    resolve_config_file,
)
from optics_framework.common.error import OpticsError
from optics_framework.common.logging_config import escape_control, mask_secrets
from optics_framework.common.utils import promote_appium_options, session_to_attach
from optics_framework.engines.drivers.playwright_profile import PROFILE_MIGRATION_HINT, PROFILE_MOVED
from optics_framework.helper.console import can_encode, safe_console
from optics_framework.helper.environment import describe as describe_environment
from optics_framework.helper.environment import detect as detect_environment
from optics_framework.helper import updates
from optics_framework.helper.setup import ALL_ENGINES, DISTRIBUTION_NAME, EngineBackend

if TYPE_CHECKING:
    import airhand

_console = safe_console()

_SOCKET_TIMEOUT_S = 3.0
# The driver reads the desktop session for its answer, with waits of its own.
_HOST_STATUS_TIMEOUT_S = 8.0
_ADB_TIMEOUT_S = 10.0

_STATUS_STYLE = {"ok": "green", "warn": "yellow", "fail": "red", "info": "blue"}
_MAX_NAME_COLUMN = 32

_ADB = "adb"
_ADB_DEVICES = "adb devices"
_APPIUM_SERVER = "appium server"
_PLAYWRIGHT_BROWSER = "playwright browser"
_CHROME_BRIDGE = "chrome bridge"
_SELENIUM_WEBDRIVER = "selenium webdriver"
_CONFIG_DRIVER = "config: driver"
_CONFIG_FILE = "config: file"
_CONFIG_DEVICES = "config: devices"
_BLE_DONGLE = "ble dongle"
_BLE_DEVICE = "ble paired device"
_BLE_HOSTS = "ble hosts"
_USB_SCREEN = "usb screenshot"
_ANY_DRIVER_SOURCES = frozenset({"camera_screenshot", "usb_screenshot"})
_XA11Y_DRIVER = "xa11y driver"
_XA11Y_PACKAGE = "appium-xa11y-driver"
_XA11Y_INSTALL = f"appium driver install --source=npm {_XA11Y_PACKAGE}"
# The server a local setup starts; the cloud samples reach theirs through a tunnel on another port.
_LOCAL_APPIUM = {("127.0.0.1", 4723), ("localhost", 4723)}
_DEFAULT_APPIUM = ("127.0.0.1", 4723)
_DESKTOP_SYSTEMS = {"mac": "Darwin", "windows": "Windows", "linux": "Linux"}
_MACOS_PERMISSIONS = "macOS permissions"
_DESKTOP_HOST = "desktop host"


class _Glyphs(NamedTuple):
    status: dict[str, str]
    width: int
    title: str
    arrow: str
_EMOJI_GLYPHS = _Glyphs({"ok": "✅", "warn": "⚠️", "fail": "❌", "info": "ℹ️"}, 3, "🩺 optics doctor", "→")
_PLAIN_GLYPHS = _Glyphs({"ok": "OK", "warn": "WARN", "fail": "FAIL", "info": "INFO"}, 5, "optics doctor", "->")
def _glyphs() -> _Glyphs:
    emoji = "".join(_EMOJI_GLYPHS.status.values()) + _EMOJI_GLYPHS.title + _EMOJI_GLYPHS.arrow
    return _EMOJI_GLYPHS if can_encode(_console, emoji) else _PLAIN_GLYPHS
class Check(NamedTuple):
    """One row of the doctor report."""
    name: str
    status: str  # "ok" | "warn" | "fail" | "info" (not counted)
    detail: str
    hint: str = ""


def check_core() -> list[Check]:
    """Check Python, optics-framework, install environment, and updates; Python is informational since unsupported versions cannot import."""
    py = sys.version_info
    rows = [
        Check("python", "ok", f"{py.major}.{py.minor}.{py.micro}",
              "informational — optics needs Python 3.12+"),
    ]
    try:
        rows.append(Check("optics-framework", "ok",
                          f"installed, version {version(DISTRIBUTION_NAME)}"))
    except PackageNotFoundError:
        rows.append(Check("optics-framework", "warn",
                          "not installed as a package (source checkout?)",
                          "pip install optics-framework"))
    row = describe_environment(detect_environment())
    if row:
        rows.append(Check("environment", *row))
    rows.extend(check_release())
    return rows


def check_release() -> list[Check]:
    """Whether a newer release is out, from the daily update check; no row when it cannot tell."""
    if not updates.enabled():
        return []
    newer = updates.newer(updates.refresh("cli"))
    if not newer:
        return []
    return [Check("release", "warn", f"Optics {newer[0]} is out", "optics upgrade")]


def check_engines() -> list[Check]:
    """One row per known engine backend, keyed on its primary pip package."""
    rows: list[Check] = []
    for backend in filter(EngineBackend.runs_here, ALL_ENGINES.values()):
        package = backend.packages[0]
        try:
            rows.append(Check(backend.name, "ok", f"{package} {version(package)}"))
        except PackageNotFoundError:
            rows.append(Check(backend.name, "warn", f"{package} not installed",
                              f"optics setup --install {backend.extra}"))
    return rows


def check_mobile(host: str = "127.0.0.1", port: int = 4723) -> list[Check]:
    """Check Android tooling and Appium reachability (all advisory)."""
    rows: list[Check] = []
    adb = shutil.which("adb")
    if adb is None:
        rows.append(Check(
            _ADB, "warn", "not found on PATH",
            "Install Android platform-tools (needed to drive Android devices)."))
    else:
        rows.append(Check(_ADB, "ok", f"found at {adb}"))
        rows.append(_adb_devices_row(adb))
    rows.append(_appium_row(host, port))
    return rows


def check_web(playwright_browser: str | None = None) -> list[Check]:
    return [_playwright_row(playwright_browser), _chrome_bridge_row(), _selenium_row()]


def check_desktop(host: str = "127.0.0.1", port: int = 4723, system: str | None = None,
                  target: str | None = None, url: str | None = None) -> list[Check]:
    """Appium reachability, the xa11y driver in APPIUM_HOME, and what that driver tells about its desktop session."""
    system = system or platform.system()
    server = _appium_row(host, port)
    local = (host, port) in _LOCAL_APPIUM and _DESKTOP_SYSTEMS.get(target or "", system) == system
    rows = [server, _xa11y_row(_appium_home(), server.status == "ok", local)]
    asks_host = server.status == "ok" and (target in _DESKTOP_SYSTEMS or (host, port) in _LOCAL_APPIUM)
    told = _desktop_host_row(host, port, url) if asks_host else None
    if told:
        rows.append(told)
    elif system == "Darwin":
        rows.append(Check(
            _MACOS_PERMISSIONS, "info", "not checked by doctor",
            "System Settings > Privacy & Security: give Accessibility, and Screen Recording for screenshots, "
            "to the Node.js that runs Appium (setup.sh shows its path), or to your terminal if you start Appium "
            "in it. Then restart Appium: launchctl kickstart -k gui/$(id -u)/appium-xa11y"))
    return rows


def _desktop_host_row(host: str, port: int, url: str | None = None) -> Check | None:
    """What appium-xa11y-driver tells about the desktop session it runs in; None when it tells nothing."""
    status = _host_status(_host_status_url(host, port, url))
    if status is None:
        return None
    facts = _host_facts(status)
    step = status.get("next")
    step = step if isinstance(step, str) else ""
    if not facts and not step:
        return None
    session = status.get("session")
    where = f"{status['platformName']}{f', {session} session' if isinstance(session, str) else ''}, at {host}:{port}"
    missing = ", ".join(name for name, ready in facts.items() if not ready)
    if missing or step:
        return Check(_DESKTOP_HOST, "warn", f"{where}: not ready ({missing or 'see the next step'})", step)
    return Check(_DESKTOP_HOST, "ok", f"{where}: ready ({', '.join(facts)})")


def _host_facts(status: dict) -> dict[str, bool]:
    """Each thing the driver checked and whether it is ready: the flags of the answer and the entries of its ``checks``."""
    facts = {name: value for name, value in status.items() if isinstance(value, bool)}
    checks = status.get("checks")
    for check in checks if isinstance(checks, list) else []:
        if isinstance(check, dict):
            facts[str(check.get("name"))] = check.get("ok") is True
    return facts


def _host_status_url(host: str, port: int, url: str | None) -> str:
    """Where the driver answers: below the server URL that config.yaml gives, else at the address, as Appium serves it."""
    if url and "://" in url:
        parts = urlparse(url)
        return parts._replace(path=f"{parts.path.rstrip('/')}/xa11y/status", params="", query="", fragment="").geturl()
    address = f"[{host}]" if ":" in host else host
    return f"http://{address}:{port}/xa11y/status"  # NOSONAR Appium serves plain HTTP unless its URL tells another scheme


def _host_status(url: str) -> dict | None:
    """The answer of the driver's ``GET /xa11y/status``; None for a server without that driver or with an older one."""
    try:
        reply = requests.get(url, timeout=_HOST_STATUS_TIMEOUT_S, allow_redirects=False)
        body = reply.json() if reply.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None
    value = body.get("value") if isinstance(body, dict) else None
    return value if isinstance(value, dict) and isinstance(value.get("platformName"), str) else None


def _appium_home() -> Path:
    return Path(os.environ.get("APPIUM_HOME") or os.path.expanduser(os.path.join("~", ".appium")))


def _xa11y_row(home: Path, server_up: bool, local: bool = True) -> Check:
    found = next(filter(None, map(_xa11y_version, _xa11y_paths(home))), None)
    if found:
        return Check(_XA11Y_DRIVER, "ok", f"{_XA11Y_PACKAGE} {found} in {home}")
    if not local:
        return Check(_XA11Y_DRIVER, "info", "not checked: the project's server is not a local Appium for this desktop")
    hint = _XA11Y_INSTALL if shutil.which("appium") else f"npm install -g appium, then {_XA11Y_INSTALL}"
    if server_up:
        return Check(_XA11Y_DRIVER, "warn", f"not found in {home}; the running server may use another APPIUM_HOME",
                     f"{hint}, or set APPIUM_HOME to the folder the server uses and run optics doctor again")
    return Check(_XA11Y_DRIVER, "warn", f"not installed in {home}", hint)


def _xa11y_paths(home: Path) -> list[Path]:
    """Where Appium loads the driver from: its manifest entry, else the package Appium adds to the manifest at start."""
    modules = home / "node_modules"
    try:
        manifest = yaml.safe_load((modules / ".cache" / "appium" / "extensions.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        manifest = None
    drivers = manifest.get("drivers") if isinstance(manifest, dict) else None
    listed = [Path(entry["installPath"]) for entry in (drivers.values() if isinstance(drivers, dict) else ())
              if isinstance(entry, dict) and entry.get("pkgName") == _XA11Y_PACKAGE and entry.get("installPath")]
    return listed or [modules / _XA11Y_PACKAGE]


def _xa11y_version(package: Path) -> str | None:
    try:
        data = json.loads((package / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("name") != _XA11Y_PACKAGE:
        return None
    return str(data.get("version") or "(no version)")


def _adb_devices_row(adb: str) -> Check:
    try:
        result = subprocess.run(  # nosec B603
            [adb, "devices"], capture_output=True, text=True,
            timeout=_ADB_TIMEOUT_S, check=False, shell=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return Check(_ADB_DEVICES, "warn", f"could not run adb: {exc}",
                     "Check your platform-tools installation.")
    serials = _parse_adb_devices(result.stdout)
    if serials is None:
        first_line = next((line.strip() for line in result.stdout.splitlines()
                           if line.strip()), "(no output)")
        return Check(_ADB_DEVICES, "warn",
                     f"unexpected adb output: {first_line}",
                     "Check your platform-tools installation.")
    if serials:
        return Check(_ADB_DEVICES, "ok",
                     f"{len(serials)} connected: {', '.join(serials)}")
    return Check(_ADB_DEVICES, "warn", "no devices attached",
                 "Connect a device or start an emulator (USB debugging on).")


def _parse_adb_devices(stdout: str) -> list[str] | None:
    """Return ``device``-state serials from ``adb devices``, or None if the header is absent (avoids treating banners/errors as zero devices)."""
    serials: list[str] = []
    in_list = False
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("List of devices attached"):
            in_list = True
            continue
        if in_list and stripped:
            parts = stripped.split()
            if len(parts) >= 2 and parts[1] == "device":
                serials.append(parts[0])
    return serials if in_list else None


def _appium_row(host: str, port: int) -> Check:
    try:
        socket.create_connection((host, port), timeout=_SOCKET_TIMEOUT_S).close()
    except OSError:
        return Check(_APPIUM_SERVER, "warn", f"not reachable at {host}:{port}",
                     "Start it in another terminal with the `appium` command, or open your tunnel to a server on another machine.")
    return Check(_APPIUM_SERVER, "ok", f"reachable at {host}:{port}")


def _playwright_row(browser: str | None = None) -> Check:
    try:
        version("playwright")
    except PackageNotFoundError:
        return Check(_PLAYWRIGHT_BROWSER, "warn",
                     "Playwright package not installed",
                     "optics setup --install playwright")
    if browser:
        return Check(_PLAYWRIGHT_BROWSER, "ok", f"{browser} configured; no local download needed")
    if _playwright_chromium_downloaded():
        return Check(_PLAYWRIGHT_BROWSER, "ok", "Chromium download found")
    return Check(_PLAYWRIGHT_BROWSER, "warn",
                 "package installed, but its Chromium build is not downloaded",
                 "playwright install chromium  (or: optics setup --install playwright)")


def _playwright_browser_dirs() -> list[str]:
    """Directories Playwright may keep its browser downloads in."""
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override:
        return [override]
    home = os.path.expanduser("~")
    return [
        os.path.join(home, "Library", "Caches", "ms-playwright"),
        os.path.join(home, ".cache", "ms-playwright"),
        os.path.join(home, "AppData", "Local", "ms-playwright"),
    ]


def _playwright_chromium_revision() -> str | None:
    """Return the exact Chromium revision Playwright's manifest pins (Playwright refuses older builds)."""
    try:
        import playwright
        manifest = (Path(playwright.__file__).parent / "driver" / "package"
                    / "browsers.json")
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (ImportError, OSError, ValueError):
        return None
    for browser in data.get("browsers", []):
        if browser.get("name") == "chromium":
            revision = browser.get("revision")
            return str(revision) if revision else None
    return None


def _playwright_chromium_downloaded() -> bool:
    revision = _playwright_chromium_revision()
    for base in _playwright_browser_dirs():
        try:
            entries = os.listdir(base)
        except OSError:
            continue
        if revision is None:
            if any(name.startswith("chromium") for name in entries):
                return True
        elif f"chromium-{revision}" in entries:
            return True
    return False


def _chrome_bridge_row() -> Check:
    from optics_framework.engines.drivers.chrome_bridge.install import discover_browsers, native_host_problems

    browsers = discover_browsers()["browsers"]
    connected = [b for b in browsers if b["status"] == "connected"]
    if connected:
        names = ", ".join(_browser_row_name(b) for b in connected)
        return Check(_CHROME_BRIDGE, "ok", f"{len(connected)} browser(s) connected: {names}")
    if not browsers:
        return Check(_CHROME_BRIDGE, "warn", "no Chromium browser detected", "Install Chrome, Brave or Edge, then run: optics chrome setup")
    problems = native_host_problems()
    repairs = f"; `optics chrome setup` or the next run repairs: {'; '.join(problems)}" if problems else ""
    installed = list(dict.fromkeys(b["browser_name"] for b in browsers if b["status"] == "installed"))
    if installed:
        return Check(_CHROME_BRIDGE, "ok", f"extension installed in {', '.join(installed)} (browser closed, auto-launch on run){repairs}")
    detected = ", ".join(dict.fromkeys(b["browser_name"] for b in browsers))
    return Check(_CHROME_BRIDGE, "warn", f"extension not loaded yet ({detected} detected){repairs}", "optics chrome setup")


def _browser_row_name(row: dict[str, Any]) -> str:
    who = row["label"] or row["profile_name"] or row["email"]
    return f"{row['browser_name']} ({who})" if who else row["browser_name"]


def _selenium_row() -> Check:
    try:
        version("selenium")
    except PackageNotFoundError:
        return Check(_SELENIUM_WEBDRIVER, "warn",
                     "Selenium package not installed",
                     "optics setup --install selenium")
    driver = shutil.which("chromedriver") or shutil.which("geckodriver")
    if driver:
        return Check(_SELENIUM_WEBDRIVER, "ok", f"driver found at {driver}")
    return Check(_SELENIUM_WEBDRIVER, "warn",
                 "package installed, but no WebDriver binary on PATH",
                 "Install a browser with a matching driver (e.g. chromedriver).")


class _ConfigFile(NamedTuple):
    """The config file doctor reports on, and whether a run reads it as the project config."""
    path: str | None
    is_the_config: bool


def _resolve_config_path(folder: str) -> _ConfigFile:
    """The config a run reads for ``folder``, else a conventional ``config.yaml``/``config.yml`` to report a parse or shape error on (``is_the_config`` False, because a run ignores it)."""
    found = find_project_config(folder)
    if found is not None:
        return _ConfigFile(found, True)
    fallback = next((path for name in PROJECT_CONFIG_NAMES
                     if os.path.isfile(path := os.path.join(folder, name))), None)
    return _ConfigFile(fallback, False)


def _refusal_row(exc: ProjectConfigRefused, folder: str) -> Check:
    """The row for a config file a run refuses, under the name the step that refused it reports."""
    shown = os.path.relpath(exc.path, folder)
    if exc.stage == "file":
        return Check(_CONFIG_FILE, "fail", f"could not parse {shown}: {exc.message}",
                     "Re-create the project with `optics quickstart`.")
    if exc.stage == "references":
        return Check("config: references", "fail", exc.message,
                     f"Set the variable or add the file for {shown}, then re-run.")
    return Check(_CONFIG_FILE, "fail", exc.message, f"Correct this value in {shown}.")


def _load_project_yaml(folder: str) -> tuple[dict | None, _ConfigFile, Check | None]:
    """Read and resolve the config a run reads for ``folder`` without constructing ``ConfigHandler`` (avoids creating ``execution_output/``)."""
    recreate = "Re-create the project with `optics quickstart`."
    try:
        found = _resolve_config_path(folder)
    except ProjectConfigRefused as exc:
        return None, _ConfigFile(exc.path, True), _refusal_row(exc, folder)
    path = found.path
    if path is None:
        return None, found, Check(
            _CONFIG_FILE, "fail",
            f"no {' or '.join(PROJECT_CONFIG_NAMES)} in {folder}, and no file there holds a config",
            recreate)
    shown = os.path.relpath(path, folder)
    try:
        data = load_project_yaml(path) or {}
    except (yaml.YAMLError, OSError, UnicodeError) as exc:
        return None, found, Check(_CONFIG_FILE, "fail", f"could not parse {shown}: {exc}", recreate)
    if not isinstance(data, dict):
        return None, found, Check(_CONFIG_FILE, "fail", f"{shown} is not a mapping", recreate)
    try:
        return resolve_config_file(data, folder), found, None
    except OpticsError as exc:
        return None, found, Check("config: references", "fail", exc.message,
                                  "Set the variable or add the file, then re-run.")


def _enabled_entries(section: object) -> dict[str, dict]:
    """Map name to entry for each ``enabled: true`` item in a dependency section; empty when a malformed config leaves the section something other than a list."""
    enabled: dict[str, dict] = {}
    if not isinstance(section, (list, tuple)):
        return enabled
    for entry in section:
        if isinstance(entry, dict):
            for name, cfg in entry.items():
                if isinstance(cfg, dict) and _is_enabled(cfg.get("enabled")):
                    enabled[str(name)] = cfg
    return enabled


def _drivers(stack: dict) -> dict[str, dict]:
    return _enabled_entries(stack.get("driver_sources"))


def _is_enabled(value: object) -> bool:
    """``value`` read with the bool rules ``Config`` applies, so ``enabled: ${USE_APPIUM}`` counts."""
    try:
        return TypeAdapter(bool).validate_python(value)
    except ValidationError:
        return False


def _project(folder: str) -> tuple[dict[str, dict], list[Check], _ConfigFile]:
    """The stack of each device by its identifier (one unnamed stack with no devices block), the rows about no single device, and the config file the rows are about."""
    data, found, problem = _load_project_yaml(folder)
    if problem:
        return {}, [problem], _ConfigFile(None, False)
    if not is_devices_block(data.get("devices")):
        ignored = [Check(_CONFIG_DEVICES, "info", "not a devices block, so the run ignores it",
                         "A devices block is a map of identifiers, of which one entry at least holds driver_sources.")]
        return {"": data}, ignored if "devices" in data else [], found
    try:
        config = config_from(data)
    except OpticsError as exc:
        return {}, [Check(_CONFIG_FILE, "fail", exc.message,
                          f"Correct this value in {os.path.relpath(found.path, folder) if found.path else 'the config'}.")], _ConfigFile(None, False)
    return {identifier: config.for_device(identifier).model_dump() for identifier in config.devices}, [], found


def validate_project(folder: str) -> list[Check]:
    """Lint the config a run reads for ``folder`` structurally; failing rows cause ``run_doctor(check=True)`` to exit non-zero."""
    stacks, shared, found = _project(folder)
    shown = os.path.relpath(found.path, folder) if found.path else "the config"
    rows = [_named(identifier, row)
            for identifier, stack in stacks.items() for row in _stack_rows(stack, folder, shown)]
    if stacks and all(row.status == "ok" for row in rows):
        rows.append(Check("config: project", "ok",
                          "driver, element sources and settings look runnable"))
    return _read_row(found, shown) + rows + shared


def _read_row(found: _ConfigFile, shown: str) -> list[Check]:
    """The row naming the config the rest of the section is about, when there is a file to name."""
    if found.path is None:
        return []
    if found.is_the_config:
        return [Check(_CONFIG_FILE, "ok", f"{shown} is the file a run reads")]
    return [Check(_CONFIG_FILE, "info", f"{shown} does not hold a config, so a run uses the default settings",
                  "Add driver_sources and element_sources to it, or run `optics quickstart`.")]


def _named(identifier: str, row: Check) -> Check:
    """``row`` under its device's identifier in place of ``config``."""
    return row._replace(name=f"{identifier}: {row.name.removeprefix('config: ')}") if identifier else row


def _stack_rows(stack: dict, folder: str, shown: str) -> list[Check]:
    rows: list[Check] = []
    drivers = _drivers(stack)
    sources = set(_enabled_entries(stack.get("elements_sources")))
    if not drivers:
        rows.append(Check(
            _CONFIG_DRIVER, "fail", "no driver enabled",
            "Set enabled: true under exactly one driver_sources entry."))
    elif len(drivers) > 1:
        rows.append(Check(
            _CONFIG_DRIVER, "warn", f"{len(drivers)} drivers enabled "
            f"({', '.join(sorted(drivers))})",
            "Enable exactly one unless you deliberately want driver fallback."))
    else:
        rows.append(Check(_CONFIG_DRIVER, "ok",
                          f"{next(iter(drivers))} enabled"))

    for driver, cfg in sorted(drivers.items()):
        rows.append(_source_row(driver, sources))
        rows.append(_settings_row(driver, cfg, folder, shown))
    return rows


def _appium_platforms() -> Any:
    try:
        from optics_framework.engines.drivers import appium_platforms
    except ImportError:  # no Appium client: the Engines section names the install
        return None
    return appium_platforms


def _cap(caps: dict, key: str) -> Any:
    """A capability under its own name, its ``appium:`` name, or in a ``<vendor>:options`` block, where a cloud hub reads it."""
    blocks = (block for name, block in caps.items() if name.endswith(":options") and isinstance(block, dict))
    return caps.get(key) or caps.get(f"appium:{key}") or next((block[key] for block in blocks if block.get(key)), None)


def _desktop_problem(caps: dict) -> tuple[list[str], bool] | None:
    """None off a desktop; else the missing app as the driver words it, since a desktop needs no device or package."""
    platforms = _appium_platforms()
    if platforms is None:
        return None
    profile = platforms.get_profile(_cap(caps, "platformName"))
    if profile is None or not profile.app_at_start:
        return None
    try:
        platforms.require_app_at_start(caps)
    except OpticsError as e:
        session = session_to_attach(caps)
        if session:
            return [f"no app: the start attaches to session {session}, and fails once that session has ended"], False
        return [e.message], True
    return [], False


def _source_row(driver: str, enabled_sources: set[str]) -> Check:
    matching = sorted(s for s in enabled_sources
                      if s.startswith(f"{driver}_") or s in _ANY_DRIVER_SOURCES)
    if matching:
        return Check(f"config: {driver} element source", "ok",
                     f"enabled: {', '.join(matching)}")
    if driver == "ble":
        return Check("config: ble element source", "warn",
                     "no screen source: only keywords that do not read the screen run",
                     "Enable camera_screenshot or usb_screenshot under elements_sources to read the screen.")
    return Check(f"config: {driver} element source", "fail",
                 f"no {driver}_* element source enabled",
                 "Enable at least one matching entry under elements_sources.")


def _playwright_settings_problems(caps: dict, folder: str) -> tuple[list[str], bool]:
    if caps.get("app"):
        problems = _electron_problems(caps["app"], folder)
        return problems, bool(problems)
    if not caps.get("browser"):
        return ["capabilities.browser missing (chromium is the default)"], False
    return [], False


def _driver_settings_problems(driver: str, cfg: dict, caps: dict, folder: str) -> tuple[list[str], bool]:
    match driver:
        case "appium" | "selenium":
            problems, fatal = _appium_problems(caps) if driver == "appium" else ([], False)
            return (["url is missing", *problems], True) if not cfg.get("url") else (problems, fatal)
        case "playwright":
            return _playwright_settings_problems(caps, folder)
        case "chrome":
            problems = _chrome_problems(caps)
        case "ble":
            problems = _ble_problems(caps)
        case "tn3270":
            problems = _tn3270_problems(cfg, folder)
        case _:
            return [], False
    return problems, bool(problems)


def _settings_row(driver: str, cfg: dict, folder: str, shown: str) -> Check:
    name = f"config: {driver} settings"
    caps = cfg.get("capabilities")
    if caps is not None and not isinstance(caps, dict):
        return Check(name, "fail", "capabilities must be a mapping",
                     f"Correct capabilities for {driver} in {shown}.")
    caps = caps or {}
    if driver == "playwright" and caps.get("profile"):
        return Check(name, "fail", PROFILE_MOVED, PROFILE_MIGRATION_HINT)
    problems, fatal = _driver_settings_problems(driver, cfg, caps, folder)
    if not problems:
        return Check(name, "ok", "required settings present")
    return Check(name, "fail" if fatal else "warn", "; ".join(problems),
                 f"Edit {shown} in this project folder.")


def _chrome_problems(caps: Any) -> list[str]:
    from pydantic import ValidationError
    from optics_framework.common.models import invalid_fields
    from optics_framework.engines.drivers.chrome_bridge.connect import ChromeCapabilities

    if not isinstance(caps, dict):
        return ["capabilities must be a mapping"]
    try:
        ChromeCapabilities.model_validate(caps)
    except ValidationError as exc:
        return [invalid_fields(exc, caps, "capabilities")]
    return []


def _electron_problems(app: Any, folder: str) -> list[str]:
    from optics_framework.engines.drivers.electron_app import executable

    try:
        command = executable(Path(folder, Path(str(app)).expanduser()))
    except OpticsError as exc:
        return [exc.message]
    return [] if Path(command[0]).is_file() else [f"no Electron at {command[0]}"]


def _tn3270_problems(cfg: dict, folder: str) -> list[str]:
    from optics_framework.engines.drivers.tn3270 import (
        Tn3270Capabilities,
        _parse_endpoint,
        resolve_tn3270_cert_path,
    )

    raw_caps = cfg.get("capabilities") or {}
    if not isinstance(raw_caps, dict):
        return ["capabilities: must be a mapping"]
    problems: list[str] = []
    try:
        caps = Tn3270Capabilities.model_validate(raw_caps)
        raw_url = cfg.get("url")
        _parse_endpoint(expand_env(raw_url) if isinstance(raw_url, str) else raw_url, caps)
    except ValidationError as exc:
        return [f"{'.'.join(map(str, err['loc'])) or 'capabilities'}: {err['msg']}" for err in exc.errors()]
    except OpticsError as exc:
        return [exc.message]
    for cert_field in ("ca_cert", "client_cert", "client_key"):
        raw_path = getattr(caps, cert_field)
        if raw_path:
            resolved = Path(resolve_tn3270_cert_path(raw_path, folder) or raw_path)
            if not resolved.is_file():
                problems.append(f"capabilities.{cert_field} not found at {resolved}")
    return problems


_TN3270_HOST = "tn3270 host"


def check_mainframe(cfg: dict) -> list[Check]:
    """Check whether the configured TN3270/TN3270E host responds over TCP."""
    from optics_framework.engines.drivers.tn3270 import Tn3270Capabilities, _parse_endpoint

    try:
        caps = Tn3270Capabilities.model_validate(cfg.get("capabilities") or {})
        raw_url = cfg.get("url")
        host, port, _ = _parse_endpoint(expand_env(raw_url) if isinstance(raw_url, str) else raw_url, caps)
    except (ValidationError, OpticsError) as exc:
        return [Check(_TN3270_HOST, "fail", str(exc), "Edit url/capabilities for tn3270 in config.yaml.")]
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return [Check(_TN3270_HOST, "ok", f"reachable at {host}:{port}")]
    except OSError as exc:
        return [Check(_TN3270_HOST, "warn", f"cannot reach {host}:{port} ({exc})",
                      "Start the TN3270E host or verify url/firewall in config.yaml.")]


def _ble_problems(caps: Any) -> list[str]:
    from optics_framework.engines.drivers.ble import Capabilities

    try:
        Capabilities.model_validate(caps)
    except ValidationError as exc:
        return [f"{'.'.join(map(str, error['loc'])) or 'capabilities'}: {error['msg']}"
                for error in exc.errors()]
    return []


def _airhand() -> Any:
    """airhand when it is installed, imported at each check, so a package that quickstart has just installed is seen."""
    importlib.invalidate_caches()
    try:
        return importlib.import_module("airhand")
    except ImportError:
        return None


def check_ble(caps: Any) -> list[Check]:
    """The dongle the ble driver opens, and whether a paired device holds an encrypted link to it."""
    airhand = _airhand()
    # The settings row reports capabilities that are not a mapping.
    if airhand is None or not isinstance(caps, dict):
        return []
    serial, port = caps.get("serial"), caps.get("port")
    if serial is not None and port is not None:
        return []
    try:
        dongle = airhand.Dongle(serial, port=port)
    except ValueError as exc:
        return [Check(_BLE_DONGLE, "warn", str(exc), "Set capabilities.serial in config.yaml.")]
    except airhand.DongleLost as exc:
        return [Check(_BLE_DONGLE, "warn", str(exc), "Plug in the ESP32; airhand list shows the boards that are plugged in.")]
    except airhand.WrongFirmware as exc:
        return [Check(_BLE_DONGLE, "warn", str(exc), "Run: airhand setup")]
    with dongle:
        try:
            status = dongle.status()
        except airhand.AirhandError as exc:
            return [Check(_BLE_DONGLE, "warn", str(exc), "Replug the dongle, then run doctor again.")]
        rows = [Check(_BLE_DONGLE, "ok", dongle.identity)]
        try:
            hosts = dongle.hosts()
        except airhand.AirhandError as exc:
            return rows + [Check(_BLE_DEVICE, "warn", str(exc), "Replug the dongle, then run doctor again.")]
    if hosts:
        rows.append(Check(_BLE_HOSTS, "ok", ", ".join(_host_label(h) for h in hosts)))
    host_row = _host_row(caps.get("host"), hosts)
    if host_row:
        rows.append(host_row)
    return rows + [_link_row(status, hosts)]


def _link_row(status: dict[str, str], hosts: "list[airhand.Host]") -> Check:
    if status.get("conn") != "yes":
        return Check(_BLE_DEVICE, "warn", "no device connected", "Select airhand HID in the device's Bluetooth settings.")
    if int(status.get("sec", "0")) < 2:
        return Check(_BLE_DEVICE, "warn", "connected, but the link is not encrypted",
                     "Forget airhand HID in the device's Bluetooth settings and pair again.")
    linked = next((h.name or h.address for h in hosts if h.connected), None)
    return Check(_BLE_DEVICE, "ok", f"{linked} connected and encrypted" if linked else "connected and encrypted")


def _host_label(host: "airhand.Host") -> str:
    marks = [mark for mark, on in (("connected", host.connected), ("chosen", host.chosen)) if on]
    return f"{host.name or '?'} ({host.address})" + (f" [{', '.join(marks)}]" if marks else "")


def _host_row(host: Any, hosts: "list[airhand.Host]") -> Check | None:
    """A failure when capabilities.host is one the dongle cannot choose, so the session would stop with E0501."""
    if host is None:
        return None
    if not isinstance(host, str) or not host.strip():
        return Check(_BLE_HOSTS, "fail", f"capabilities.host must be a device name or address, not {host!r}",
                     "Set capabilities.host to a paired device's name or address.")
    airhand = _airhand()
    try:
        airhand.find_host(hosts, host)
    except airhand.Refused as exc:
        return Check(_BLE_HOSTS, "fail", str(exc), "Pair the device with airhand once, or fix capabilities.host.")
    return None


def check_usb_screen(usb_caps: dict | None, ble_caps: dict | None) -> list[Check]:
    """Whether usb_screenshot finds its tool and one phone, and takes a screenshot the size of the ble frame."""
    if usb_caps is None:
        return []
    if not isinstance(usb_caps, dict):
        return [Check(_USB_SCREEN, "fail", f"usb_screenshot capabilities must be a mapping, not {usb_caps!r}",
                      "Set capabilities to keys such as serial: or remove them.")]
    ble_caps = ble_caps if isinstance(ble_caps, dict) else {}
    from optics_framework.common.image_decode import image_size
    from optics_framework.engines.elementsources import usb_screenshot

    platform = usb_caps.get("platform") or ble_caps.get("platform")
    usb = usb_screenshot.PLATFORMS.get(platform)
    if usb is None:
        return [Check(_USB_SCREEN, "fail", f"platform {platform} has no USB screenshots",
                      "Set capabilities.platform to android or ios, or use camera_screenshot.")]
    if shutil.which(usb.tool) is None:
        return [Check(_USB_SCREEN, "fail", usb.missing, "")]
    try:
        source = usb_screenshot.UsbScreenshot({"capabilities": {**usb_caps, "platform": platform}})
        width, height = image_size(source.capture_screenshot_bytes())
    except OpticsError as exc:
        return [Check(_USB_SCREEN, "fail", exc.message or str(exc), usb.hint)]
    frame = ble_caps.get("frame") if isinstance(ble_caps.get("frame"), dict) else None
    if frame is not None and (frame.get("width"), frame.get("height")) != (width, height):
        return [Check(_USB_SCREEN, "fail", f"the screenshot is {width}x{height}, but the ble frame is {frame.get('width')}x{frame.get('height')}",
                      f"Set the ble frame to {{width: {width}, height: {height}}}.")]
    return [Check(_USB_SCREEN, "ok", f"{width}x{height} from {source.serial}")]


def _enabled_caps(stack: dict, section: str, name: str) -> dict | None:
    """The capabilities of the enabled ``name`` entry of a stack's ``section``, None when the stack enables none."""
    cfg = _enabled_entries(stack.get(section)).get(name)
    return None if cfg is None else cfg.get("capabilities") or {}


def _appium_problems(caps: dict) -> tuple[list[str], bool]:
    """The missing capabilities, and whether one stops the session from starting."""
    caps = promote_appium_options(caps)
    desktop = _desktop_problem(caps)
    if desktop is not None:
        return desktop
    problems = [f"{key} missing in capabilities" for key in ("deviceName", "platformName") if not _cap(caps, key)]
    platform = str(_cap(caps, "platformName") or "android").lower()
    # iOS launches apps by bundleId — without one XCUITest has nothing to
    # launch, so it is a hard failure; Android keeps the historical
    # appPackage/appActivity requirements at their existing severity.
    if platform == "ios":
        stops = not _cap(caps, "bundleId")
        return problems + (["bundleId missing in capabilities"] if stops else []), stops
    return problems + _app_problems(caps, platform), False


def _app_problems(caps: dict, platform: str) -> list[str]:
    """The app a session opens: an LG TV by appId or app, native Android by package and activity unless browserName or app starts it."""
    if platform == "lgtv":
        return [] if _cap(caps, "appId") or _cap(caps, "app") else ["appId or app missing in capabilities"]
    if platform != "android" or _cap(caps, "browserName") or _cap(caps, "app"):
        return []
    return [f"{key} missing in capabilities" for key in ("appPackage", "appActivity") if not _cap(caps, key)]


_NO_CONFIG_HINT = ("Run `optics quickstart` to create a project, "
                   "or pass a project folder")

_DRIVER_ROW_NAMES = {
    "selenium": (_SELENIUM_WEBDRIVER,),
    "playwright": (_PLAYWRIGHT_BROWSER,),
    "chrome": (_CHROME_BRIDGE,),
    "ble": (_BLE_DONGLE, _BLE_DEVICE),
    "tn3270": (_TN3270_HOST,),
}


def _engine_row_names_by_driver() -> dict[str, str]:
    """Map driver config keys (engine extras) to their Engines row names."""
    return {engine.extra: engine.name for engine in ALL_ENGINES.values()}


def _mandatory_hints(rows: list[Check], required: set[str]) -> list[str]:
    """Return deduplicated warning hints for an enabled driver's required rows (excluding optional extras)."""
    hints: list[str] = []
    for row in rows:
        if row.name in required and row.status == "warn" and row.hint and row.hint not in hints:
            hints.append(row.hint)
    return hints


def _required_rows(stack: dict) -> set[str]:
    """Return report row names a stack cannot run without (client, server, and target-specific tools)."""
    drivers = set(_drivers(stack))
    engine_rows = _engine_row_names_by_driver()
    required = {engine_rows[driver] for driver in drivers if driver in engine_rows}
    required.update(name for driver, names in _DRIVER_ROW_NAMES.items() if driver in drivers for name in names)
    if "appium" in drivers:
        required.update((_APPIUM_SERVER, *_target_rows().get(_appium_platform(stack), ())))
    return required


def _target_rows() -> dict[str, tuple[str, ...]]:
    platforms = _appium_platforms()
    desktops = platforms.DESKTOP if platforms else ()
    return {"android": (_ADB, _ADB_DEVICES), **{name: (_XA11Y_DRIVER, _DESKTOP_HOST) for name in desktops}}


def _appium_platform(stack: dict) -> str:
    """The stack's appium platformName, lower case; a stack with no platformName gets the Android checks."""
    caps = promote_appium_options(_drivers(stack).get("appium", {}).get("capabilities") or {})
    return str(_cap(caps, "platformName") or "android").strip().lower()


def _appium_sessions(stacks: dict[str, dict]) -> list[tuple[tuple[str, int], str]]:
    """The server address and the platform of each stack that drives appium, each pair once; a local Android device with none."""
    sessions = [(_split_host_port(_drivers(stack)["appium"].get("url")) or _DEFAULT_APPIUM, _appium_platform(stack))
                for stack in stacks.values() if "appium" in _drivers(stack)]
    return list(dict.fromkeys(sessions)) or [(_DEFAULT_APPIUM, "android")]


def _appium_urls(stacks: dict[str, dict]) -> dict[tuple[tuple[str, int], str], str]:
    """The URL that config.yaml gives for each appium session: a server address and a platform."""
    urls = ((_drivers(stack)["appium"].get("url"), _appium_platform(stack)) for stack in stacks.values() if "appium" in _drivers(stack))
    return {(address, target): url for url, target in urls if (address := _split_host_port(url))}


def _playwright_browser(stacks: dict[str, dict]) -> str | None:
    """The browser every enabled playwright entry brings, so no Chromium download is needed: a remote one or an Electron app."""
    brought = [_brought_browser(_drivers(stack)["playwright"]) for stack in stacks.values() if "playwright" in _drivers(stack)]
    return " and ".join(dict.fromkeys(brought)) if brought and all(brought) else None


def _brought_browser(cfg: dict) -> str | None:
    if cfg.get("url"):
        return "remote browser"
    caps = cfg.get("capabilities")
    return "Electron app" if isinstance(caps, dict) and caps.get("app") else None


def _split_host_port(url: object) -> tuple[str, int] | None:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        # "//" (not http://) lets urlparse read a bare host:port as a netloc.
        parsed = urlparse(url if "://" in url else f"//{url}")
        # A URL with a scheme and no port goes to the port of the scheme, as the session does; a bare host is Appium's 4723.
        return parsed.hostname or "127.0.0.1", parsed.port or {"http": 80, "https": 443}.get(parsed.scheme, 4723)
    except ValueError:
        return None


def _row_text(row: Check, name_width: int, glyphs: _Glyphs) -> Text:
    """Render one check as a plain line without table borders so narrow terminals wrap cleanly."""
    glyph = glyphs.status.get(row.status, "•")
    style = _STATUS_STYLE.get(row.status, "")
    return Text.assemble(
        "  ",
        (glyph, style),
        " " * max(1, glyphs.width - cell_len(glyph)),
        row.name.ljust(name_width),
        "  ",
        row.detail,
    )


def _hint_text(hint: str, arrow: str) -> Text:
    text = Text(f"      {arrow} ", style="dim")
    text.append(hint, style="dim")
    return text


def _print_section(title: str, rows: list[Check], name_width: int, glyphs: _Glyphs) -> None:
    if not rows:
        return
    _console.print(f"[bold]{title}[/bold]")
    for row in rows:
        _console.print(_row_text(row, name_width, glyphs))
        if row.hint:
            _console.print(_hint_text(row.hint, glyphs.arrow))
    _console.print()


def print_report(sections: list[tuple[str, list[Check]]],
                   mandatory_hints: list[str]) -> None:
    """Print grouped left-aligned lines (not a bordered table, which wraps poorly on narrow terminals) and replace the reassurance line when ``mandatory_hints`` is non-empty."""
    rows = [row for _, section_rows in sections for row in section_rows]
    name_width = min(max((len(row.name) for row in rows), default=0),
                      _MAX_NAME_COLUMN)

    glyphs = _glyphs()
    _console.print(f"[bold]{glyphs.title}[/bold]\n")
    for title, section_rows in sections:
        _print_section(title, section_rows, name_width, glyphs)

    counts = {status: sum(1 for r in rows if r.status == status)
              for status in ("ok", "warn", "fail")}
    _console.print(
        f"{counts['ok']} ok, {counts['warn']} warning(s), {counts['fail']} failure(s)")
    if counts["fail"]:
        _console.print(f"[red]Fix the {glyphs.status['fail']} rows above, then re-run optics doctor.[/red]")
    elif counts["warn"]:
        if mandatory_hints:
            _console.print(f"[yellow]{glyphs.status['warn']} Before your first real run:[/yellow]")
            for hint in mandatory_hints:
                _console.print(Text("  • ").append(hint))
        else:
            _console.print(
                f"Good enough to start — {glyphs.status['warn']} rows are optional extras you can add later.")
    else:
        _console.print("[green]Everything looks good — happy testing![/green]")


class Diagnosis(NamedTuple):
    """Outcome of a doctor run, cached so callers can print and act without re-running subprocess/socket probes."""

    sections: list[tuple[str, list[Check]]]
    blocking: list[str]
    failed: bool

    @property
    def ready(self) -> bool:
        return not self.failed and not self.blocking


def diagnose(folder: str | None = None) -> Diagnosis:
    """Run all checks without printing; with ``folder`` validates its config and probes its Appium URLs, otherwise warns if the current folder holds no config."""
    stacks = _project(folder)[0] if folder else {}
    sections = [("Core", check_core()), ("Engines", check_engines()), *_machine_sections(stacks)]
    if folder:
        sections.append(("Project", validate_project(folder)))
    else:
        sections.extend(_here_section())
    rows = [row for _, section_rows in sections for row in section_rows]
    required = {name for identifier, stack in stacks.items()
                for row in _required_rows(stack) for name in (row, f"{identifier}: {row}")}
    # Hints read the raw row names, so a secret that matches a name cannot hide a blocking warning.
    blocking = [_literal(hint) for hint in _mandatory_hints(rows, required)]
    sections = [(title, [_literal_check(row) for row in section_rows]) for title, section_rows in sections]
    return Diagnosis(sections, blocking, any(row.status == "fail" for row in rows))


def _here_section() -> list[tuple[str, list[Check]]]:
    """The Project section for the current folder, which is a warning only when it holds no config at all.

    Finds the config as a run finds it, so a folder whose config carries a name
    of its own is not reported as having none; a file a run refuses is a file,
    so it is not reported as missing either."""
    try:
        here = _resolve_config_path(os.getcwd()).path
    except ProjectConfigRefused as exc:
        here = exc.path
    if here is not None:
        return []
    return [("Project", [Check("project", "warn",
                               f"No {' or '.join(PROJECT_CONFIG_NAMES)} found here, and no file here holds a config",
                               _NO_CONFIG_HINT)])]


def _machine_sections(stacks: dict[str, dict]) -> list[tuple[str, list[Check]]]:
    """The checks of this machine for what the stacks drive; with no stack, for a local Android device."""
    sessions = _appium_sessions(stacks)
    (host, port), *others = dict.fromkeys(address for address, _ in sessions)
    desktops = [session for session in sessions if session[1] in _DESKTOP_SYSTEMS] or sessions[:1]
    urls = _appium_urls(stacks)
    desktop_rows = [row for address, target in desktops
                    for row in check_desktop(*address, target=target, url=urls.get((address, target)))]
    bluetooth: list[Check] = []
    usb_only: list[Check] = []
    mainframe: list[Check] = []
    for identifier, stack in stacks.items():
        tn3270 = _enabled_entries(stack.get("driver_sources")).get("tn3270")
        if isinstance(tn3270, dict):
            mainframe.extend(_named(identifier, row) for row in check_mainframe(tn3270))
        ble_caps = _enabled_caps(stack, "driver_sources", "ble")
        rows = check_usb_screen(_enabled_caps(stack, "elements_sources", "usb_screenshot"), ble_caps)
        target, rows = (usb_only, rows) if ble_caps is None else (bluetooth, check_ble(ble_caps) + rows)
        target.extend(_named(identifier, row) for row in rows)
    sections = [
        ("Mobile", check_mobile(host, port) + [_appium_row(*address) for address in others]),
        ("Desktop", list(dict.fromkeys(desktop_rows))),
        ("Web", check_web(_playwright_browser(stacks))),
        ("Bluetooth", bluetooth),
        ("Screen over USB", usb_only),
        ("Mainframe", mainframe),
    ]
    return [section for section in sections if section[1]]


def _literal(text: str) -> str:
    return escape_control(mask_secrets(text))


def _literal_check(row: Check) -> Check:
    """``row`` with secrets masked and control characters escaped, since project files supply its text."""
    return row._replace(name=_literal(row.name), detail=_literal(row.detail), hint=_literal(row.hint))


def print_diagnosis(diagnosis: Diagnosis) -> None:
    print_report(diagnosis.sections, diagnosis.blocking)


def run_doctor(folder: str | None = None, check: bool = False) -> int:
    """Diagnose and print; return 1 under ``check=True`` only on project-config failures (environment gaps stay warnings)."""
    diagnosis = diagnose(folder)
    print_diagnosis(diagnosis)
    return 1 if check and diagnosis.failed else 0
