"""Chromium-family browser discovery, on-disk profiles and launching, per platform."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import subprocess  # nosec B404
import sys
from dataclasses import dataclass
from typing import Any

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.processes import pid_alive, reap_in_background
from optics_framework.engines.drivers.chrome_bridge.protocol import HOST_NAME, detached_popen_kwargs, extension_id

_GOOGLE_CHROME_REG = r"Software\Google\Chrome\NativeMessagingHosts"
_LINUX_SESSION_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "XDG_SESSION_TYPE", "DBUS_SESSION_BUS_ADDRESS")


_DISPLAY_NAMES = {
    "chrome": "Google Chrome",
    "chrome-beta": "Google Chrome Beta",
    "chrome-for-testing": "Google Chrome for Testing",
    "chromium": "Chromium",
    "brave": "Brave Browser",
    "msedge": "Microsoft Edge",
}
BROWSER_KEYS: tuple[str, ...] = tuple(_DISPLAY_NAMES)
_EXTENSIONS_PAGES = {"brave": "brave://extensions", "msedge": "edge://extensions"}


@dataclass(frozen=True)
class BrowserSpec:
    """Where one Chromium-family browser keeps its data, binary and native host registration on one platform."""

    key: str
    user_data_rel: str
    binaries: tuple[str, ...] = ()
    process_hints: tuple[str, ...] = ()
    win_reg_subkey: str = ""
    native_host_rel: str = ""
    honours_chrome_config_home: bool = False

    @property
    def display_name(self) -> str:
        return _DISPLAY_NAMES[self.key]


@dataclass(frozen=True)
class DiskProfile:
    """One profile listed in a browser's ``Local State``."""

    browser: str
    browser_name: str
    directory: str
    name: str
    email: str
    extension_installed: bool

    def matches(self, selector: str) -> bool:
        wanted = selector.strip().casefold()
        return bool(wanted) and wanted in (self.directory.casefold(), self.name.casefold(), self.email.casefold())


@dataclass(frozen=True)
class DetectedBrowser:
    """An installed Chromium-family browser and its on-disk profiles."""

    key: str
    display_name: str
    binary: str | None
    user_data_dir: pathlib.Path
    native_host_dir: pathlib.Path
    manifest_path: pathlib.Path
    manifest_installed: bool
    win_reg_subkey: str
    extensions_url: str
    unsupported: str
    profiles: tuple[DiskProfile, ...]

    @property
    def extension_installed(self) -> bool:
        return any(p.extension_installed for p in self.profiles)


# On macOS the app bundle, its executable and the process hint all follow the display name.
_BROWSER_SPECS: dict[str, tuple[BrowserSpec, ...]] = {
    "darwin": (
        BrowserSpec("chrome", "Google/Chrome"),
        BrowserSpec("chrome-beta", "Google/Chrome Beta"),
        BrowserSpec("chrome-for-testing", "Google/ChromeForTesting"),
        BrowserSpec("chromium", "Chromium"),
        # brave-core's PreSandboxStartup points DIR_USER_NATIVE_MESSAGING at Chrome's folder on macOS.
        BrowserSpec("brave", "BraveSoftware/Brave-Browser", native_host_rel="Google/Chrome/NativeMessagingHosts"),
        BrowserSpec("msedge", "Microsoft Edge"),
    ),
    "linux": (
        BrowserSpec("chrome", "google-chrome", ("google-chrome", "google-chrome-stable"), ("/opt/google/chrome/",),
                    honours_chrome_config_home=True),
        BrowserSpec("chrome-beta", "google-chrome-beta", ("google-chrome-beta",), ("/opt/google/chrome-beta/",),
                    honours_chrome_config_home=True),
        BrowserSpec("chrome-for-testing", "google-chrome-for-testing", (), ("chrome-for-testing", "/chrome-linux64/chrome"),
                    honours_chrome_config_home=True),
        BrowserSpec("chromium", "chromium", ("chromium", "chromium-browser"), ("/chromium/", "/chromium-browser/"),
                    honours_chrome_config_home=True),
        BrowserSpec("brave", "BraveSoftware/Brave-Browser", ("brave-browser", "brave"), ("/brave.com/brave/",)),
        BrowserSpec("msedge", "microsoft-edge", ("microsoft-edge", "microsoft-edge-stable"), ("/microsoft/msedge/",)),
    ),
    # Chromium's launch_context_win.cc reads only the Google Chrome key (and the Chromium key first in
    # Chromium-branded builds such as Brave), whatever the channel; Edge adds its own key.
    "win32": (
        BrowserSpec("chrome", "Google/Chrome/User Data", ("Google/Chrome/Application/chrome.exe",),
                    ("/google/chrome/application/",), _GOOGLE_CHROME_REG),
        BrowserSpec("chrome-beta", "Google/Chrome Beta/User Data", ("Google/Chrome Beta/Application/chrome.exe",),
                    ("/google/chrome beta/application/",), _GOOGLE_CHROME_REG),
        BrowserSpec("chromium", "Chromium/User Data", ("Chromium/Application/chrome.exe",),
                    ("/chromium/application/",), r"Software\Chromium\NativeMessagingHosts"),
        BrowserSpec("brave", "BraveSoftware/Brave-Browser/User Data", ("BraveSoftware/Brave-Browser/Application/brave.exe",),
                    ("/bravesoftware/brave-browser/application/",), _GOOGLE_CHROME_REG),
        BrowserSpec("msedge", "Microsoft/Edge/User Data", ("Microsoft/Edge/Application/msedge.exe",),
                    ("/microsoft/edge/application/",), r"Software\Microsoft\Edge\NativeMessagingHosts"),
    ),
}


def platform_key(platform: str | None = None) -> str:
    """Normalize ``sys.platform`` into ``darwin``, ``linux`` or ``win32``."""
    raw = platform or sys.platform
    return "linux" if raw.startswith("linux") else raw


def browser_specs(platform: str | None = None) -> tuple[BrowserSpec, ...]:
    """Supported Chromium-family browser specs for ``platform``."""
    return _BROWSER_SPECS.get(platform_key(platform), _BROWSER_SPECS["linux"])


def browser_named(key: str, display_name: str, wanted: str | None) -> bool:
    """Whether ``wanted`` (a browser key or display name, any case) names this browser; ``None`` names every browser."""
    if not wanted:
        return True
    name = wanted.strip().casefold()
    return name in (key.casefold(), display_name.casefold())


def find_browser(detected: list[DetectedBrowser], wanted: str | None) -> DetectedBrowser | None:
    """The detected browser ``wanted`` names; with none, the one with the extension and a binary, else any with a binary."""
    if wanted:
        return next((b for b in detected if browser_named(b.key, b.display_name, wanted)), None)
    usable = [b for b in detected if b.binary and not b.unsupported]
    return next((b for b in usable if b.extension_installed), usable[0] if usable else None)


def _config_root(spec: BrowserSpec, plat: str, home: pathlib.Path, env: dict[str, str]) -> pathlib.Path:
    if plat == "win32":
        return pathlib.Path(env.get("LOCALAPPDATA") or home / "AppData" / "Local")
    if plat == "darwin":
        return home / "Library" / "Application Support"
    chrome_home = env.get("CHROME_CONFIG_HOME") if spec.honours_chrome_config_home else None
    return pathlib.Path(chrome_home or env.get("XDG_CONFIG_HOME") or home / ".config")


def _native_host_dir(spec: BrowserSpec, plat: str, root: pathlib.Path, user_data: pathlib.Path) -> pathlib.Path:
    if spec.native_host_rel:
        return root / spec.native_host_rel
    if plat == "win32":
        return user_data.parent / "NativeMessagingHosts"
    return user_data / "NativeMessagingHosts"


def _binary_candidates(spec: BrowserSpec, plat: str, home: pathlib.Path, env: dict[str, str]) -> list[str]:
    if plat == "darwin":
        app = f"{spec.display_name}.app/Contents/MacOS/{spec.display_name}"
        return [str(base / app) for base in (pathlib.Path("/Applications"), home / "Applications")]
    if plat == "win32":
        # Windows reads a variable by any case, and a copy of os.environ holds each name in capitals.
        named = {name.upper(): value for name, value in env.items()}
        bases = [named.get(name) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        return [str(pathlib.PureWindowsPath(base, rel)) for rel in spec.binaries for base in bases if base]
    return [found for name in spec.binaries if (found := shutil.which(name, path=env.get("PATH")))]


def resolve_binary(candidates: list[str]) -> str | None:
    """The first candidate that is an executable file."""
    return next((c for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), None)


def _unsupported_reason(binary: str | None) -> str:
    if not binary:
        return ""
    real = os.path.realpath(binary)
    if binary.startswith("/snap/") or real.startswith("/snap/"):
        return "snap packages cannot start native messaging hosts"
    if "/flatpak/" in real:
        return "flatpak packages cannot start native messaging hosts"
    return ""


def _extension_enabled(entry: Any) -> bool:
    # Chromium dropped the "state" pref in 2025-08; disabled now means a non-empty "disable_reasons".
    return isinstance(entry, dict) and not entry.get("disable_reasons") and entry.get("state", 1) != 0


def _profile_has_extension(profile_dir: pathlib.Path, ext_id: str) -> bool:
    for filename in ("Secure Preferences", "Preferences"):
        try:
            data = json.loads((profile_dir / filename).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        settings = (data.get("extensions") or {}).get("settings") if isinstance(data, dict) else None
        if isinstance(settings, dict) and ext_id in settings:
            return _extension_enabled(settings[ext_id])
    return False


def _profile_cache(user_data: pathlib.Path) -> dict[str, Any]:
    try:
        cache = json.loads((user_data / "Local State").read_text(encoding="utf-8"))["profile"]["info_cache"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return cache if isinstance(cache, dict) else {}


def _read_disk_profiles(spec: BrowserSpec, user_data: pathlib.Path, ext_id: str) -> tuple[DiskProfile, ...]:
    cache = _profile_cache(user_data) or ({"Default": {}} if (user_data / "Default").is_dir() else {})
    return tuple(
        DiskProfile(
            browser=spec.key,
            browser_name=spec.display_name,
            directory=str(directory),
            name=str(info.get("name") or directory),
            email=str(info.get("user_name") or ""),
            extension_installed=_profile_has_extension(user_data / str(directory), ext_id),
        )
        for directory, info in sorted(cache.items())
        if isinstance(info, dict)
    )


def _detect(spec: BrowserSpec, plat: str, home: pathlib.Path, env: dict[str, str], ext_id: str) -> DetectedBrowser | None:
    binary = resolve_binary(_binary_candidates(spec, plat, home, env))
    root = _config_root(spec, plat, home, env)
    user_data = root / spec.user_data_rel
    if not binary and not user_data.is_dir():
        return None
    override = env.get("OPTICS_CHROME_BRIDGE_HOST_DIR")
    host_dir = pathlib.Path(override) if override else _native_host_dir(spec, plat, root, user_data)
    manifest_path = host_dir / f"{HOST_NAME}.json"
    return DetectedBrowser(
        key=spec.key,
        display_name=spec.display_name,
        binary=binary,
        user_data_dir=user_data,
        native_host_dir=host_dir,
        manifest_path=manifest_path,
        manifest_installed=manifest_path.is_file(),
        win_reg_subkey=spec.win_reg_subkey,
        extensions_url=_EXTENSIONS_PAGES.get(spec.key, "chrome://extensions"),
        unsupported=_unsupported_reason(binary) if plat == "linux" else "",
        profiles=_read_disk_profiles(spec, user_data, ext_id) if user_data.is_dir() else (),
    )


def detect_installed_browsers(
    *,
    platform: str | None = None,
    home: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    ext_id: str | None = None,
) -> list[DetectedBrowser]:
    """Every Chromium-family browser whose binary or user-data folder exists on this machine."""
    plat = platform_key(platform)
    actual_env = dict(os.environ) if env is None else env
    actual_home = home or pathlib.Path.home()
    wanted_id = ext_id or extension_id()
    found = (_detect(spec, plat, actual_home, actual_env, wanted_id) for spec in browser_specs(plat))
    return [b for b in found if b is not None]


def parent_command(pid: int, *, platform: str | None = None) -> str:
    """The command line of process ``pid`` on Linux and macOS, or ``""`` when it cannot be read."""
    plat = platform_key(platform)
    if pid <= 1:
        return ""
    if plat == "linux":
        try:
            return pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "ignore")
        except OSError:
            return ""
    if plat == "darwin":
        try:
            return subprocess.check_output(  # nosec B603 B607
                ["ps", "-o", "command=", "-p", str(pid)], text=True, stderr=subprocess.DEVNULL, timeout=2
            ).strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return ""


def detect_parent_browser(cmdline: str, *, platform: str = sys.platform) -> tuple[str, str]:
    """``(browser_key, display_name)`` of the browser whose command line is ``cmdline``; Chromium when unknown."""
    raw = cmdline.casefold().replace("\\", "/")
    for spec in browser_specs(platform):
        hints = (f"/{spec.display_name.casefold()}.app/",) if platform_key(platform) == "darwin" else spec.process_hints
        if any(hint in raw for hint in hints):
            return (spec.key, spec.display_name)
    return ("chromium", "Chromium")


def is_browser_running(browser: DetectedBrowser, *, platform: str | None = None) -> bool:
    """Whether a browser process holds ``browser``'s user-data folder (Chromium's process-singleton lock)."""
    if platform_key(platform) == "win32":
        # process_singleton_win.cc opens "lockfile" with FILE_FLAG_DELETE_ON_CLOSE, so it exists only while running.
        return (browser.user_data_dir / "lockfile").exists()
    try:
        target = os.readlink(browser.user_data_dir / "SingletonLock")
    except OSError:
        return False
    host, _, pid = target.rpartition("-")
    if host != socket.gethostname():
        return True
    return pid.isdigit() and pid_alive(int(pid))


def _systemd_session_env(probe_env: dict[str, str]) -> dict[str, str]:
    try:
        out = subprocess.run(  # nosec B603 B607
            ["systemctl", "--user", "show-environment"],
            env=probe_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=2, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    pairs = (line.split("=", 1) for line in out.splitlines() if "=" in line)
    return {key: value for key, value in pairs if key in _LINUX_SESSION_KEYS}


def _session_probe(env: dict[str, str]) -> dict[str, str]:
    """``env`` with the user's runtime dir and session bus filled in, so ``systemctl --user`` can reach the manager."""
    probe = dict(env)
    getuid = getattr(os, "getuid", None)
    fallback = f"/run/user/{getuid()}" if callable(getuid) else ""
    runtime = probe.get("XDG_RUNTIME_DIR") or (fallback if fallback and os.path.isdir(fallback) else "")
    if runtime:
        probe["XDG_RUNTIME_DIR"] = runtime
        if not probe.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(f"{runtime}/bus"):
            probe["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    return probe


def launch_environment(env: dict[str, str] | None = None, *, platform: str | None = None) -> dict[str, str]:
    """``env`` plus the desktop-session variables an agent or service process lacks, recovered from systemd on Linux."""
    result = dict(os.environ) if env is None else dict(env)
    if platform_key(platform) != "linux":
        return result
    probe = _session_probe(result)
    for key, value in _systemd_session_env(probe).items():
        if not result.get(key):
            result[key] = value
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if not result.get(key) and probe.get(key):
            result[key] = probe[key]
    return result


def launch_browser(
    binary: str,
    *,
    profile_directory: str | None = None,
    url: str | None = None,
    restore_session: bool = False,
) -> int:
    """Start ``binary`` detached so it outlives Optics and return its pid; a running browser opens a window instead."""
    env = launch_environment()
    if platform_key() == "linux" and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        raise OpticsError(
            Code.E0102,
            "No graphical session to open the browser in: DISPLAY and WAYLAND_DISPLAY are unset here and in "
            "`systemctl --user show-environment`. Open the browser yourself, or run Optics inside the desktop session.",
        )
    args = [binary]
    if profile_directory:
        args.append(f"--profile-directory={profile_directory}")
    if restore_session:
        args.append("--restore-last-session")
    if url:
        args.append(url)
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    proc = subprocess.Popen(args, env=env, **quiet, **detached_popen_kwargs())  # nosec B603
    reap_in_background(proc)
    return proc.pid


def _clipboard_commands(plat: str, env: dict[str, str]) -> list[list[str]]:
    if plat == "darwin":
        return [["pbcopy"]]
    if plat == "win32":
        return [["clip"]]
    commands = [["wl-copy"]] if env.get("WAYLAND_DISPLAY") else []
    if env.get("DISPLAY"):
        commands += [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    return commands


def _run_clipboard_cmd(cmd: list[str], text: str) -> bool:
    if not shutil.which(cmd[0]):
        return False
    try:
        # xclip and wl-copy fork a child that keeps serving the selection; captured pipes would block until it exits.
        proc = subprocess.run(  # nosec B603
            cmd, input=text, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def copy_to_clipboard(text: str) -> bool:
    """Best-effort copy of ``text`` to the OS clipboard; True when a clipboard tool took it."""
    return any(_run_clipboard_cmd(cmd, text) for cmd in _clipboard_commands(platform_key(), dict(os.environ)))
