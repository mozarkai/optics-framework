"""Browser discovery against folder layouts and command lines taken from each browser's documentation."""
from __future__ import annotations

import subprocess  # nosec B404
import sys

import pytest

from optics_framework.engines.drivers.chrome_bridge import browsers, protocol

from .conftest import chrome_user_data, seed_profiles

MAC = "Library/Application Support"
CHROME_KEY = r"Software\Google\Chrome\NativeMessagingHosts"

# Chromium docs/user_data_dir.md, the native messaging guide (developer.chrome.com/docs/extensions/develop/concepts/native-messaging),
# brave-core brave_main_delegate.cc (Brave reads Chrome's NativeMessagingHosts on macOS and Chrome's registry key on Windows)
# and Chromium chrome/browser/extensions/api/messaging/launch_context_win.cc (Chrome Beta reads Chrome's key).
HOST_LOCATIONS = [
    ("darwin", "chrome", f"{MAC}/Google/Chrome", {}, f"{MAC}/Google/Chrome/NativeMessagingHosts"),
    ("darwin", "chrome-beta", f"{MAC}/Google/Chrome Beta", {}, f"{MAC}/Google/Chrome Beta/NativeMessagingHosts"),
    ("darwin", "chromium", f"{MAC}/Chromium", {}, f"{MAC}/Chromium/NativeMessagingHosts"),
    ("darwin", "brave", f"{MAC}/BraveSoftware/Brave-Browser", {}, f"{MAC}/Google/Chrome/NativeMessagingHosts"),
    ("darwin", "msedge", f"{MAC}/Microsoft Edge", {}, f"{MAC}/Microsoft Edge/NativeMessagingHosts"),
    ("linux", "chrome", ".config/google-chrome", {}, ".config/google-chrome/NativeMessagingHosts"),
    ("linux", "chrome-beta", ".config/google-chrome-beta", {}, ".config/google-chrome-beta/NativeMessagingHosts"),
    ("linux", "chromium", ".config/chromium", {}, ".config/chromium/NativeMessagingHosts"),
    ("linux", "brave", ".config/BraveSoftware/Brave-Browser", {}, ".config/BraveSoftware/Brave-Browser/NativeMessagingHosts"),
    ("linux", "msedge", ".config/microsoft-edge", {}, ".config/microsoft-edge/NativeMessagingHosts"),
    ("linux", "chrome", "xdg/google-chrome", {"XDG_CONFIG_HOME": "xdg"}, "xdg/google-chrome/NativeMessagingHosts"),
    ("win32", "chrome", "AppData/Local/Google/Chrome/User Data", {}, CHROME_KEY),
    ("win32", "chrome-beta", "AppData/Local/Google/Chrome Beta/User Data", {}, CHROME_KEY),
    ("win32", "chromium", "AppData/Local/Chromium/User Data", {}, r"Software\Chromium\NativeMessagingHosts"),
    ("win32", "brave", "AppData/Local/BraveSoftware/Brave-Browser/User Data", {}, CHROME_KEY),
    ("win32", "msedge", "AppData/Local/Microsoft/Edge/User Data", {}, r"Software\Microsoft\Edge\NativeMessagingHosts"),
]


@pytest.mark.parametrize(("platform", "key", "user_data", "env", "host_location"), HOST_LOCATIONS)
def test_native_host_locations_per_platform(bridge_env, platform, key, user_data, env, host_location):
    home = bridge_env.home
    seed_profiles(home / user_data, {"Default": ("Main", "", {"state": 1})})
    environ = {name: str(home / value) for name, value in env.items()}
    environ["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    found = {b.key: b for b in browsers.detect_installed_browsers(platform=platform, home=home, env=environ)}
    assert key in found, f"{key} was not detected from {user_data}"
    if platform == "win32":
        assert found[key].win_reg_subkey == host_location
    else:
        assert found[key].native_host_dir == home / host_location


@pytest.mark.parametrize("name", ["ProgramFiles", "PROGRAMFILES"], ids=["as_Windows_writes_it", "as_a_copy_of_os_environ_holds_it"])
def test_windows_looks_under_program_files_however_its_name_is_written(bridge_env, monkeypatch, name):
    looked: list[str] = []
    monkeypatch.setattr(browsers, "resolve_binary", looked.extend)
    browsers.detect_installed_browsers(platform="win32", home=bridge_env.home, env={name: "C:\\Program Files"})
    assert "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" in looked


@pytest.mark.parametrize(("entry", "installed"), [
    ({"state": 1}, True),
    ({"path": "optics-extension"}, True),
    ({"disable_reasons": []}, True),
    ({"state": 0}, False),
    ({"disable_reasons": [1]}, False),
    (None, False),
])
def test_extension_counts_as_installed_only_when_enabled(bridge_env, entry, installed):
    seed_profiles(chrome_user_data(bridge_env.home), {"Default": ("Main", "", entry)})
    found = {b.key: b for b in browsers.detect_installed_browsers(ext_id=protocol.extension_id())}
    assert found["chrome"].extension_installed is installed


@pytest.mark.parametrize(("platform", "cmdline", "key"), [
    ("darwin", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "chrome"),
    ("darwin", "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta", "chrome-beta"),
    ("darwin", "/Applications/Chromium.app/Contents/MacOS/Chromium", "chromium"),
    ("darwin", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser", "brave"),
    ("darwin", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "msedge"),
    ("linux", "/opt/google/chrome/chrome --type=renderer", "chrome"),
    ("linux", "/opt/google/chrome-beta/chrome", "chrome-beta"),
    ("linux", "/usr/lib/chromium/chromium", "chromium"),
    ("linux", "/opt/brave.com/brave/brave", "brave"),
    ("linux", "/opt/microsoft/msedge/msedge", "msedge"),
    ("win32", r"C:\Program Files\Google\Chrome\Application\chrome.exe", "chrome"),
    ("win32", r"C:\Program Files\Google\Chrome Beta\Application\chrome.exe", "chrome-beta"),
    ("win32", r"C:\Users\me\AppData\Local\Chromium\Application\chrome.exe", "chromium"),
    ("win32", r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe", "brave"),
    ("win32", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "msedge"),
])
def test_detect_parent_browser_per_platform(platform, cmdline, key):
    assert browsers.detect_parent_browser(cmdline=cmdline, platform=platform)[0] == key


SYSTEMD_ENV = "DISPLAY=:1\nWAYLAND_DISPLAY=wayland-0\nXAUTHORITY=/run/user/1000/xauth\nHOME=/elsewhere\n"


@pytest.mark.skipif(sys.platform == "win32", reason="the fake systemctl is a shell script")
@pytest.mark.parametrize(("given", "expected"), [
    ({}, {"DISPLAY": ":1", "WAYLAND_DISPLAY": "wayland-0", "XAUTHORITY": "/run/user/1000/xauth"}),
    ({"DISPLAY": ":9"}, {"DISPLAY": ":9", "WAYLAND_DISPLAY": "wayland-0", "XAUTHORITY": "/run/user/1000/xauth"}),
    ({"DISPLAY": ""}, {"DISPLAY": ":1", "WAYLAND_DISPLAY": "wayland-0", "XAUTHORITY": "/run/user/1000/xauth"}),
])
def test_linux_launch_recovers_the_desktop_session_from_systemd(monkeypatch, launches, tmp_path, given, expected):
    monkeypatch.setattr(subprocess, "Popen", launches.real_popen)
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "systemctl").write_text(f"#!/bin/sh\nprintf '{SYSTEMD_ENV}'\n", encoding="utf-8")
    (tools / "systemctl").chmod(0o755)
    runtime = tmp_path / "run"
    runtime.mkdir()
    (runtime / "bus").touch()
    env = {"PATH": str(tools), "XDG_RUNTIME_DIR": str(runtime), **given}
    launched = browsers.launch_environment(env, platform="linux")
    assert launched == {**env, **expected, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"}
    assert browsers.launch_environment(env, platform="darwin") == env
