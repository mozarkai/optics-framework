"""``optics doctor`` — environment and project health check.

Uses ``load_project_yaml`` instead of ``ConfigHandler`` so inspecting a project
never creates ``execution_output/`` as a side effect.
"""
import asyncio
import contextlib
import errno
import importlib
import importlib.util
import io
import json
import os
import pkgutil
import platform
import shutil
import socket
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlparse

import requests
import numpy as np
import yaml
from pydantic import TypeAdapter, ValidationError
from rich.cells import cell_len
from rich.text import Text

from optics_framework.common.config_handler import (
    config_from,
    expand_env,
    is_devices_block,
    load_project_yaml,
    resolve_config_file,
)
from optics_framework.common.error import OpticsError
from optics_framework.common.events import EventStatus
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.common.logging_config import (
    escape_control, execution_logger, internal_logger, mask_secrets, preserved_logging_state,
)
from optics_framework.common.utils import promote_appium_options, session_to_attach, walk_project
from optics_framework.engines.drivers.playwright_profile import PROFILE_MIGRATION_HINT, PROFILE_MOVED
from optics_framework.helper.console import can_encode, safe_console
from optics_framework.helper.environment import describe as describe_environment
from optics_framework.helper.environment import detect as detect_environment
from optics_framework.helper.execute import DryRunRunner, RunnerArgs, find_files, load_test_cases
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
_PROJECT_STEPS = "project: steps"
_FAILED = {EventStatus.FAIL.value, EventStatus.ERROR.value}
_BLE_DONGLE = "ble dongle"
_BLE_DEVICE = "ble paired device"
_BLE_HOSTS = "ble hosts"
_USB_SCREEN = "usb screenshot"
_BOARD_SOUND = "audio: airhand"
_HOST_SOUND = "audio: host_sound"
_CONFIG_AUDIO = "config: audio"
_SPEECH_KINDS = ("speech_to_text", "text_to_speech")
# Engines whose self-check downloads nothing and calls no server.
_TRIED_ENGINES = frozenset({"faster_whisper", "kokoro", "system_voice"})
_WHISPER_MB = {"tiny": 75, "base": 145, "small": 484, "medium": 1530, "large-v3": 3090, "turbo": 1620}
_KOKORO_MB = 120
_SELF_CHECK_PHRASE = "Testing one two three"
_LEVEL_S = 1.0
_OPEN_WAIT_S = 5.0
_REPLUG = "Replug the dongle, then run doctor again."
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
    return Check(_DESKTOP_HOST, "ok", f"{where}: ready ({', '.join(facts)}){_background_fact(status)}")


def _background_fact(status: dict) -> str:
    """What a session with ``background: true`` gets on this host; empty for a driver that does not tell."""
    told = status.get("background")
    if not isinstance(told, dict):
        return ""
    reason = f" ({told['reason']})" if told.get("reason") else ""
    if told.get("input") != "full":
        return f"; background: not possible{reason}"
    return "; background: input and screenshots" if told.get("screenshots") is True else f"; background: input, no screenshots{reason}"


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


def _load_project_yaml(folder: str) -> tuple[dict | None, Check | None]:
    """Read and resolve ``<folder>/config.yaml`` without constructing ``ConfigHandler`` (avoids creating ``execution_output/``)."""
    path = os.path.join(folder, "config.yaml")
    recreate = "Re-create the project with `optics quickstart`."
    if not os.path.isfile(path):
        return None, Check(_CONFIG_FILE, "fail", f"no config.yaml in {folder}", recreate)
    try:
        data = load_project_yaml(path) or {}
    except (yaml.YAMLError, OSError) as exc:
        return None, Check(_CONFIG_FILE, "fail", f"could not parse config.yaml: {exc}", recreate)
    if not isinstance(data, dict):
        return None, Check(_CONFIG_FILE, "fail", "config.yaml is not a mapping", recreate)
    try:
        return resolve_config_file(data, folder), None
    except OpticsError as exc:
        return None, Check("config: references", "fail", exc.message,
                           "Set the variable or add the file, then re-run.")


def _enabled_entries(section: object) -> dict[str, dict]:
    """Map name to entry for each ``enabled: true`` item in a dependency section."""
    enabled: dict[str, dict] = {}
    for entry in section or []:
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


def _project(folder: str) -> tuple[dict[str, dict], list[Check]]:
    """The stack of each device by its identifier (one unnamed stack with no devices block), and the rows about no single device."""
    data, problem = _load_project_yaml(folder)
    if problem:
        return {}, [problem]
    if not is_devices_block(data.get("devices")):
        ignored = [Check(_CONFIG_DEVICES, "info", "not a devices block, so the run ignores it",
                         "A devices block is a map of identifiers, of which one entry at least holds driver_sources.")]
        return {"": data}, ignored if "devices" in data else []
    try:
        config = config_from(data)
    except OpticsError as exc:
        return {}, [Check(_CONFIG_FILE, "fail", exc.message, "Correct this value in config.yaml.")]
    return {identifier: config.for_device(identifier).model_dump() for identifier in config.devices}, []


def validate_project(folder: str) -> list[Check]:
    """Lint ``<folder>/config.yaml`` structurally; failing rows cause ``run_doctor(check=True)`` to exit non-zero."""
    stacks, shared = _project(folder)
    rows = [_named(identifier, row) for identifier, stack in stacks.items() for row in _stack_rows(stack, folder)]
    if stacks and all(row.status == "ok" for row in rows):
        rows.append(Check("config: project", "ok",
                          "driver, element sources and settings look runnable"))
    rows += shared
    if stacks and all(row.status != "fail" for row in rows):
        rows += _step_rows(folder)
    return rows


def _step_rows(folder: str) -> list[Check]:
    """What ``optics dry_run`` finds in the steps, from its own checks; nothing for a project with no test case yet.

    The dry run writes its report into a temporary folder, and its panel and logs are not shown: doctor leaves the
    project as it found it and shows only its own rows.
    """
    see_why = f"Run optics dry_run {folder} to see every step it refuses."
    with (tempfile.TemporaryDirectory() as output, contextlib.redirect_stderr(io.StringIO()),
          contextlib.redirect_stdout(io.StringIO()), _logs_set_aside()):
        try:
            if not load_test_cases(find_files(folder)[0]):
                return []
            args = RunnerArgs(folder_path=folder, use_printer=False, output=OutputMode.NONE, output_dir=output)
            # Without run_until_stopped's stop handlers: a stop must end doctor, not read as a project that cannot start.
            results = asyncio.run(DryRunRunner(args).execute())
        except OpticsError as exc:
            return [Check(_PROJECT_STEPS, "fail", exc.message, see_why)]
        except UnicodeDecodeError:
            # The decoder's position counts from the chunk it was reading, not from the start of the file.
            return [Check(_PROJECT_STEPS, "fail", "optics dry_run cannot read a project file that is not UTF-8",
                          see_why)]
        except SystemExit:
            return [Check(_PROJECT_STEPS, "fail", "optics dry_run cannot start this project", see_why)]
    failures = [failure for case in results.values() if (failure := _first_failure(case))]
    if not failures:
        return [Check(_PROJECT_STEPS, "ok", f"optics dry_run passes {len(results)} test case(s)")]
    detail, hint = failures[0]
    if len(failures) > 1:
        detail += f"; {len(failures) - 1} more test case(s) fail"
    return [Check(_PROJECT_STEPS, "fail", detail, " ".join(filter(None, [hint, see_why])))]


@contextlib.contextmanager
def _logs_set_aside() -> Iterator[None]:
    """Run the dry run with no handler of the process attached, then give back the handlers and levels it found.

    A handler attached before, such as the log file of an earlier run in this process, gets none of the dry run's
    records. The handlers the dry run opens are closed on the way out, before its temporary folder is removed: Windows
    cannot remove a folder that holds an open file.
    """
    with preserved_logging_state():
        for logger in (internal_logger, execution_logger):
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
        yield


def _first_failure(case: Any) -> tuple[str, str] | None:
    """The reason and hint of the first step of ``case`` that the dry run refused, naming where it is."""
    for module in case.modules:
        if module.status in _FAILED:
            step = next((keyword for keyword in module.keywords if keyword.status in _FAILED), module)
            return f"{step.reason} (test case {case.name}, module {module.name})", step.hint
    return None


def _named(identifier: str, row: Check) -> Check:
    """``row`` under its device's identifier in place of ``config``."""
    return row._replace(name=f"{identifier}: {row.name.removeprefix('config: ')}") if identifier else row


def _stack_rows(stack: dict, folder: str) -> list[Check]:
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
        rows.append(_settings_row(driver, cfg, folder))
    return rows + _audio_config_rows(stack)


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


def _settings_row(driver: str, cfg: dict, folder: str) -> Check:
    name = f"config: {driver} settings"
    caps = cfg.get("capabilities") or {}
    if driver == "playwright" and caps.get("profile"):
        return Check(name, "fail", PROFILE_MOVED, PROFILE_MIGRATION_HINT)
    problems, fatal = _driver_settings_problems(driver, cfg, caps, folder)
    if not problems:
        return Check(name, "ok", "required settings present")
    return Check(name, "fail" if fatal else "warn", "; ".join(problems),
                 "Edit config.yaml in this project folder.")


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


def check_ble(caps: Any, sound: bool = False) -> list[Check]:
    """The dongle the ble driver opens, whether a paired device holds an encrypted link to it, and with ``sound`` its sound links."""
    airhand = _airhand()
    # The settings row reports capabilities that are not a mapping.
    if airhand is None or not isinstance(caps, dict):
        return []
    serial, port = caps.get("serial"), caps.get("port")
    if serial is not None and port is not None:
        return []
    unchecked = [Check(_BOARD_SOUND, "info", "not checked, because the board did not open")] if sound else []
    try:
        dongle = airhand.Dongle(serial, port=port)
    except ValueError as exc:
        return [Check(_BLE_DONGLE, "warn", str(exc), "Set capabilities.serial in config.yaml."), *unchecked]
    except airhand.DongleLost as exc:
        return [_lost_dongle_row(exc), *unchecked]
    except airhand.WrongFirmware as exc:
        return [Check(_BLE_DONGLE, "warn", str(exc), "Run: airhand setup"), *unchecked]
    with dongle:
        try:
            status = dongle.status()
        except airhand.AirhandError as exc:
            return [Check(_BLE_DONGLE, "warn", str(exc), _REPLUG), *unchecked]
        rows = [Check(_BLE_DONGLE, "ok", dongle.identity)]
        try:
            hosts = dongle.hosts()
        except airhand.AirhandError as exc:
            return rows + [Check(_BLE_DEVICE, "warn", str(exc), _REPLUG), *unchecked]
        if sound:
            rows.append(_board_sound_row(airhand, dongle, hosts))
    host_row = _host_row(caps.get("host"), hosts)
    if host_row:
        rows.append(host_row)
    elif hosts:
        rows.append(Check(_BLE_HOSTS, "ok", ", ".join(_host_label(h) for h in hosts)))
    return rows + [_link_row(status, hosts)]


def _link_row(status: dict[str, str], hosts: "list[airhand.Host]") -> Check:
    if status.get("conn") != "yes":
        return Check(_BLE_DEVICE, "warn", "no device connected", "Select airhand HID in the device's Bluetooth settings. If it does not connect, forget the airhand rows there and run: airhand pair")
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


def _lost_dongle_row(exc: Exception) -> Check:
    """The dongle row when the board did not open; a board that a session holds is left to that session."""
    if isinstance(exc.__cause__, OSError) and exc.__cause__.errno == errno.EAGAIN:
        return Check(_BLE_DONGLE, "warn", "a running session or another program holds the board, so doctor does not open it",
                     "Stop that session, then run optics doctor again to check the board.")
    return Check(_BLE_DONGLE, "warn", str(exc), "Plug in the ESP32; airhand list shows the boards that are plugged in.")


def _board_sound_row(airhand: Any, dongle: "airhand.Dongle", hosts: "list[airhand.Host]") -> Check:
    """The phone's media and hands-free links to the board, the call channel, and one second of what the board hears."""
    try:
        links = dongle.audio_status()
        heard = _board_level(dongle) if links.get("a2dp", "idle") != "idle" or links.get("hfp", "idle") != "idle" else ""
    except airhand.WrongFirmware as exc:
        return Check(_BOARD_SOUND, "warn", str(exc), "Run: airhand setup")
    except airhand.AirhandError as exc:
        return Check(_BOARD_SOUND, "warn", str(exc), _REPLUG)
    media, voice = links.get("a2dp", "idle"), links.get("hfp", "idle")
    detail = (f"media link {media}, hands-free link {voice}, call channel {'open' if voice == 'audio' else 'closed'}"
              f", call {links.get('call', 'unknown')}" + (f"; {heard}" if heard else ""))
    phone = next((h for h in hosts if h.connected), None)
    peer = links.get("peer", "none")
    if media == voice == "idle":
        return Check(_BOARD_SOUND, "warn", detail, "In the phone's Bluetooth settings, select airhand audio, and turn on media audio and calls for it.")
    if phone is not None and peer.casefold() != phone.address.casefold():
        return Check(_BOARD_SOUND, "warn", f"{detail}; the sound links are with {peer}, not with {phone.name or phone.address}",
                     "Turn off Bluetooth on the other device, or set capabilities.host to the phone under test.")
    if media == "idle":
        return Check(_BOARD_SOUND, "warn", f"{detail}; the phone plays from its own speaker",
                     "In the phone's Bluetooth settings, select airhand audio, and turn on media audio for it.")
    if voice == "idle":
        return Check(_BOARD_SOUND, "warn", f"{detail}; Speak, the assistant and calls cannot run",
                     "In the phone's Bluetooth settings, select airhand audio, and turn on calls for it.")
    return Check(_BOARD_SOUND, "ok", f"{detail}; with {phone.name or phone.address if phone else peer}")


def _board_level(dongle: "airhand.Dongle") -> str:
    clip = dongle.record(_LEVEL_S, wait_for_audio_s=_LEVEL_S)
    return _level(np.frombuffer(clip.pcm, dtype="<i2") / 32768, "the phone plays nothing now")


def _level(samples: np.ndarray, quiet: str) -> str:
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    return f"peak {20 * np.log10(peak):.0f} dBFS in {_LEVEL_S:g} s" if peak > 0 else quiet


def _ble_uses_assistant(stack: dict) -> bool:
    caps = _enabled_caps(stack, "driver_sources", "ble")
    launch = caps.get("launch") if isinstance(caps, dict) else None
    return isinstance(launch, list) and "assistant" in launch and caps.get("platform") in ("android", "ios")


def _ble_assistant_row(stack: dict, sources: dict[str, dict]) -> list[Check]:
    if not (_ble_uses_assistant(stack) and "airhand" not in sources):
        return []
    return [Check(_CONFIG_AUDIO, "fail", "ble capabilities.launch uses assistant, which speaks through the airhand audio source, and airhand is not enabled",
                  "Enable airhand under audio_sources, or remove assistant from capabilities.launch.")]


def _caps(cfg: dict | None) -> dict:
    """The capabilities of an entry; a value that is not a mapping counts as none, and ``_bad_caps`` reports it."""
    caps = (cfg or {}).get("capabilities")
    return caps if isinstance(caps, dict) else {}


def _bad_caps(section: str, entries: dict[str, dict]) -> list[Check]:
    return [
        Check(_CONFIG_AUDIO, "fail", f"{name} capabilities must be a mapping, not {raw!r}",
              f"Set capabilities under {section} to a mapping, or remove it.")
        for name, cfg in entries.items()
        if (raw := (cfg or {}).get("capabilities")) is not None and not isinstance(raw, dict)
    ]


def _audio_source_rows(stack: dict, sources: dict[str, dict]) -> list[Check]:
    rows: list[Check] = []
    if "airhand" in sources and "ble" not in _drivers(stack):
        rows.append(Check(_CONFIG_AUDIO, "fail", "the airhand audio source records through the board of the ble driver, and no ble driver is enabled",
                          "Enable ble under driver_sources, or use host_sound."))
    caps = (sources.get("host_sound") or {}).get("capabilities")
    caps = {} if caps is None else caps
    # _bad_caps reports capabilities that are not a mapping.
    if "host_sound" in sources and isinstance(caps, dict) and not (caps.get("input") or caps.get("output")):
        rows.append(Check(_CONFIG_AUDIO, "fail", "host_sound has no capabilities.input and no capabilities.output",
                          "Set capabilities.input to hear the device and capabilities.output to speak to it."))
    return rows


def _audio_config_rows(stack: dict) -> list[Check]:
    """Problems in the audio part of config.yaml that stop the session or the audio step."""
    sources = _enabled_entries(stack.get("audio_sources"))
    assistant_row = _ble_assistant_row(stack, sources)
    if not sources and not assistant_row:
        return []
    rows = [_unknown_engine_row("audiosources", "audio_sources", name) for name in sources] + _bad_caps("audio_sources", sources)
    for kind in _SPEECH_KINDS:
        speech = _enabled_entries(stack.get(kind))
        rows += [_unknown_engine_row(kind, kind, name) for name in speech] + _bad_caps(kind, speech)
    rows += assistant_row + _audio_source_rows(stack, sources)
    kept = [row for row in rows if row is not None]
    return kept or [Check(_CONFIG_AUDIO, "ok", ", ".join(sources))]


def _unknown_engine_row(package: str, section: str, name: str) -> Check | None:
    known = _engine_names(package)
    if name in known:
        return None
    return Check(_CONFIG_AUDIO, "fail", f"{section} has no entry named '{name}'; the names are: {', '.join(known)}",
                 f"Correct the {section} entry in config.yaml.")


def _engine_names(package: str) -> list[str]:
    folder = importlib.import_module(f"optics_framework.engines.{package}")
    return sorted(module.name for module in pkgutil.iter_modules(folder.__path__))


def check_audio(stack: dict) -> list[Check]:
    """host_sound's devices and level, and the speech engines that the audio keywords of the stack use."""
    sources = _enabled_entries(stack.get("audio_sources"))
    if not sources:
        return []
    caps = _caps(sources.get("host_sound"))
    rows = [_host_sound_row(caps)] if caps.get("input") or caps.get("output") else []
    return rows + _speech_rows(stack)


def _host_sound_row(caps: dict) -> Check:
    if importlib.util.find_spec("sounddevice") is None:
        return Check(_HOST_SOUND, "warn", "the sounddevice package is not installed", "optics setup --install host_sound")
    from optics_framework.engines.audiosources.host_sound import HostSound

    try:
        HostSound(config={"capabilities": caps})
    except OpticsError as exc:
        if isinstance(exc.__cause__, OSError):
            return Check(_HOST_SOUND, "warn", exc.message, "Install the PortAudio library of the system, then run doctor again.")
        return Check(_HOST_SOUND, "fail", exc.message, "Set capabilities.input and capabilities.output to names from this list.")
    if not caps.get("input"):
        return Check(_HOST_SOUND, "ok", f"output '{caps['output']}' found; doctor plays nothing")
    output = f"; output '{caps['output']}' found" if caps.get("output") else ""
    allow = ("Allow the microphone for your terminal in System Settings > Privacy & Security > Microphone."
             if sys.platform == "darwin" else "Unmute the input, or check its cable.")
    recorded: list[Any] = []
    # macOS holds the open until the user answers its microphone prompt, which no one may see.
    worker = threading.Thread(target=lambda: recorded.append(_record_input(caps["input"])), daemon=True)
    worker.start()
    worker.join(_OPEN_WAIT_S)
    if not recorded:
        return Check(_HOST_SOUND, "warn", f"the input '{caps['input']}' did not open in {_OPEN_WAIT_S:g} s{output}", allow)
    if isinstance(recorded[0], Exception):
        return Check(_HOST_SOUND, "warn", f"the input '{caps['input']}' did not open: {recorded[0]}{output}",
                     "Stop the session or the program that uses it, then run doctor again.")
    heard = _level(recorded[0], "")
    if not heard:
        return Check(_HOST_SOUND, "warn", f"the input '{caps['input']}' gives only zeros{output}", allow)
    return Check(_HOST_SOUND, "ok", f"input '{caps['input']}': {heard}{output}")


def _record_input(name: str) -> np.ndarray | Exception:
    import sounddevice
    from optics_framework.engines.audiosources.host_sound import device_id

    try:
        index = device_id(name, "input")
        rate = int(sounddevice.query_devices(index)["default_samplerate"])
        return sounddevice.rec(int(_LEVEL_S * rate), samplerate=rate, channels=1, dtype="float32", device=index, blocking=True)[:, 0]
    except sounddevice.PortAudioError as exc:
        return exc


def _speech_rows(stack: dict) -> list[Check]:
    """The text-to-speech row, then the speech-to-text row, which transcribes the speech that the first one made."""
    voice_name, voice_cfg = _first_engine(stack, "text_to_speech")
    voice_row, speech = _engine_row("text_to_speech", voice_name, voice_cfg, _make_speech)
    speech_name, speech_cfg = _first_engine(stack, "speech_to_text")
    speech_row, _ = _engine_row("speech_to_text", speech_name, speech_cfg, lambda engine: _transcribe(engine, speech))
    return [row for row in (voice_row, speech_row) if row is not None]


def _first_engine(stack: dict, kind: str) -> tuple[str, dict | None]:
    """The engine the audio keywords use: the first enabled one, else the default, which has no configuration."""
    from optics_framework.api.audio_keyword import DEFAULT_ENGINES

    return next(iter(_enabled_entries(stack.get(kind)).items()), (DEFAULT_ENGINES[kind], None))


def _engine_row(kind: str, name: str, cfg: dict | None, run: Any) -> tuple[Check | None, Any]:
    """A row for one speech engine: installed, its model present, and the result of ``run`` on the engine where that is cheap.

    None for a name that no engine has, or for capabilities that are not a mapping; the config rows report both."""
    if name not in _engine_names(kind) or _bad_caps(kind, {name: cfg or {}}):
        return None, None
    row = f"audio: {kind.replace('_', ' ')}"
    label = name if cfg is not None else f"{name} (the default)"
    backend = next((engine for engine in ALL_ENGINES.values() if engine.extra == name), None)
    if backend is not None and not backend.installed():
        return Check(row, "warn", f"{label}: {backend.packages[0]} is not installed", f"optics setup --install {name}"), None
    if name not in _TRIED_ENGINES:
        return Check(row, "info", f"{label}: doctor does not try it"), None
    caps = _caps(cfg)
    missing = _missing_model(name, caps)
    if missing:
        return Check(row, "info", f"{label}: {missing}"), None
    from optics_framework.common.factories import SpeechToTextFactory, TextToSpeechFactory

    factory = SpeechToTextFactory if kind == "speech_to_text" else TextToSpeechFactory
    try:
        engine = factory.get_driver([{name: cfg or {}}]).instances[0]
        detail, result = run(engine)
    except OpticsError as exc:
        return Check(row, "warn", f"{label}: {exc.message}", exc.hint or f"Correct {kind} in config.yaml."), None
    return Check(row, "ok", f"{label}: {detail}"), result


def _missing_model(name: str, caps: dict) -> str:
    """What the first speech step downloads, when the engine's model is not on this computer yet."""
    if name == "kokoro":
        from optics_framework.common.optics_home import optics_home
        from optics_framework.engines.text_to_speech.kokoro import MODEL, VOICES

        if all(os.path.exists(os.path.join(optics_home(), "kokoro", file)) for file, _ in (MODEL, VOICES)):
            return ""
        return f"its model is not on this computer; the first Speak downloads it (about {_KOKORO_MB} MB)"
    if name != "faster_whisper":
        return ""
    from faster_whisper.utils import download_model
    from huggingface_hub.errors import LocalEntryNotFoundError

    model = caps.get("model", "base")
    if not isinstance(model, str) or model not in _WHISPER_MB:
        return ""
    try:
        download_model(model, local_files_only=True)
    except LocalEntryNotFoundError:
        return f"the '{model}' model is not on this computer; the first speech step downloads it (about {_WHISPER_MB[model]} MB)"
    return ""


def _make_speech(engine: Any) -> tuple[str, tuple[np.ndarray, int]]:
    started = time.monotonic()
    samples, rate = engine.synthesize(_SELF_CHECK_PHRASE)
    return f"made {len(samples) / rate:.1f} s of speech in {time.monotonic() - started:.1f} s", (samples, rate)


def _transcribe(engine: Any, speech: tuple[np.ndarray, int] | None) -> tuple[str, None]:
    """What the engine hears in the speech of the voice row, else in one second of silence."""
    samples, rate = speech or (np.zeros(16000, dtype=np.float32), 16000)
    started = time.monotonic()
    heard = engine.transcribe(samples, rate)
    took = time.monotonic() - started
    if speech is None:
        return f"read one second of silence in {took:.1f} s", None
    return f"heard '{heard}' for '{_SELF_CHECK_PHRASE}' in {took:.1f} s", None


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


def _is_module_file(path: str) -> bool:
    from optics_framework.helper.execute import identify_file_content

    if not path.lower().endswith((".csv", ".yml", ".yaml")):
        return False
    try:
        return "modules" in identify_file_content(path)
    except (OSError, OpticsError, yaml.YAMLError):
        return False


def _speaks_step(step: str, params: list[str]) -> bool:
    name = "".join(step.lower().split()).replace("_", "")
    return name == "speak" and not (params and params[0].strip().lower().endswith(".wav"))


def _project_speaks(folder: str | None) -> bool:
    """True when a module in ``folder`` calls Speak with text rather than a WAV file."""
    if not folder or not os.path.isdir(folder):
        return False
    from optics_framework.helper.execute import load_modules

    files = [os.path.join(root, name) for root, _, names in walk_project(folder) for name in names
             if _is_module_file(os.path.join(root, name))]
    if not files:
        return False
    try:
        modules = load_modules(files).modules
    except (OSError, OpticsError, ValueError, yaml.YAMLError):
        return False
    return any(_speaks_step(step, params) for steps in modules.values() for step, params in steps)


def _required_rows(stack: dict, speaks: bool = False) -> set[str]:
    """Return report row names a stack cannot run without (client, server, and target-specific tools)."""
    drivers = set(_drivers(stack))
    engine_rows = _engine_row_names_by_driver()
    required = {engine_rows[driver] for driver in drivers if driver in engine_rows}
    required.update(name for driver, names in _DRIVER_ROW_NAMES.items() if driver in drivers for name in names)
    if "appium" in drivers:
        required.update((_APPIUM_SERVER, *_target_rows().get(_appium_platform(stack), ())))
    sources = _enabled_entries(stack.get("audio_sources"))
    required.update(f"audio: {name}" for name in sources)
    if sources:
        required.update(f"audio: {kind.replace('_', ' ')}" for kind in _SPEECH_KINDS if _enabled_entries(stack.get(kind)))
        if speaks or _ble_uses_assistant(stack):
            required.add("audio: text to speech")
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
    """Run all checks without printing; with ``folder`` validates its config and probes its Appium URLs, otherwise warns if cwd has no config.yaml."""
    stacks = _project(folder)[0] if folder else {}
    sections = [("Core", check_core()), ("Engines", check_engines()), *_machine_sections(stacks)]
    if folder:
        sections.append(("Project", validate_project(folder)))
    elif not os.path.isfile(os.path.join(os.getcwd(), "config.yaml")):
        sections.append(("Project", [Check("project", "warn",
                                           "No config.yaml found here",
                                           _NO_CONFIG_HINT)]))
    rows = [row for _, section_rows in sections for row in section_rows]
    speaks = _project_speaks(folder)
    required = {name for identifier, stack in stacks.items()
                for row in _required_rows(stack, speaks=speaks) for name in (row, f"{identifier}: {row}")}
    # Hints read the raw row names, so a secret that matches a name cannot hide a blocking warning.
    blocking = [_literal(hint) for hint in _mandatory_hints(rows, required)]
    sections = [(title, [_literal_check(row) for row in section_rows]) for title, section_rows in sections]
    return Diagnosis(sections, blocking, any(row.status == "fail" for row in rows))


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
    audio: list[Check] = []
    for identifier, stack in stacks.items():
        tn3270 = _enabled_entries(stack.get("driver_sources")).get("tn3270")
        if isinstance(tn3270, dict):
            mainframe.extend(_named(identifier, row) for row in check_mainframe(tn3270))
        ble_caps = _enabled_caps(stack, "driver_sources", "ble")
        rows = check_usb_screen(_enabled_caps(stack, "elements_sources", "usb_screenshot"), ble_caps)
        if ble_caps is not None:
            rows = check_ble(ble_caps, sound=_enabled_caps(stack, "audio_sources", "airhand") is not None) + rows
        board = [row for row in rows if row.name == _BOARD_SOUND]
        target = usb_only if ble_caps is None else bluetooth
        target.extend(_named(identifier, row) for row in rows if row not in board)
        audio.extend(_named(identifier, row) for row in board + check_audio(stack))
    sections = [
        ("Mobile", check_mobile(host, port) + [_appium_row(*address) for address in others]),
        ("Desktop", list(dict.fromkeys(desktop_rows))),
        ("Web", check_web(_playwright_browser(stacks))),
        ("Bluetooth", bluetooth),
        ("Screen over USB", usb_only),
        ("Mainframe", mainframe),
        ("Audio", audio),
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
