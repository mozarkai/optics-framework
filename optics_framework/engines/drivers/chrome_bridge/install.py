"""Native host registration, extension copy, profile selection and the one-time extension guide."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import secrets
import shlex
import shutil
import signal
import sys
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Literal

from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_home import optics_home
from optics_framework.common.safe_fs import refuse_symlinks, write_text
from optics_framework.engines.drivers.chrome_bridge.browsers import (
    DetectedBrowser,
    DiskProfile,
    browser_named,
    copy_to_clipboard,
    detect_installed_browsers,
    launch_browser,
    platform_key,
)
from optics_framework.engines.drivers.chrome_bridge.broker import wait_for_lock_release
from optics_framework.engines.drivers.chrome_bridge.client import BridgeClient, BridgeError, wait_for_broker_stop
from optics_framework.engines.drivers.chrome_bridge.protocol import (
    HOST_NAME,
    bundled_extension_dir,
    default_file,
    endpoint_file,
    extension_id,
    installed_extension_dir,
    launcher_path,
    lock_file,
    socket_path,
    state_dir,
    use_unix_socket,
)

_HOST_MODULE = "optics_framework.engines.drivers.chrome_bridge.native_host"
_PICKER_HINTS = {
    "darwin": "In the folder picker press Cmd+Shift+G and paste the path; Finder hides the folder otherwise.",
    "linux": "In the folder picker press Ctrl+L and paste the path.",
    "win32": "Paste the path into the folder field of the picker.",
}

Status = Literal["connected", "installed", "needs_extension", "unsupported"]


@dataclass(frozen=True)
class BrowserStatusEntry:
    """One row of ``discover_browsers()``: a live connection or an on-disk profile."""

    browser: str
    browser_name: str
    status: Status
    is_default: bool = False
    instance_id: str = ""
    label: str = ""
    profile_directory: str = ""
    profile_name: str = ""
    email: str = ""
    tabs_count: int = 0
    manifest_installed: bool = False
    binary: str | None = None
    selector: str = ""
    control_enabled: bool = True


def is_interactive() -> bool:
    """Whether a person can answer at this terminal; ``CI`` and ``OPTICS_NON_INTERACTIVE`` say no."""
    if os.environ.get("CI") or os.environ.get("OPTICS_NON_INTERACTIVE"):
        return False
    return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())


def describe(conn: dict[str, Any]) -> str:
    """A connection as people read it, e.g. ``Google Chrome (Work)``."""
    name = str(conn.get("browserName") or conn.get("browser") or "Chromium")
    who = conn.get("label") or conn.get("profileEmail")
    return f"{name} ({who})" if who else name


def conn_matches_browser(conn: dict[str, Any], wanted: str | None) -> bool:
    """Whether a live connection belongs to the browser ``wanted`` names (key or display name)."""
    return browser_named(str(conn.get("browser") or ""), str(conn.get("browserName") or ""), wanted)


def resolve_disk_profile(conn: dict[str, Any], detected: list[DetectedBrowser]) -> DiskProfile | None:
    """The on-disk profile of a connection: the only one in its browser whose ``Local State`` email is its ``profileEmail``."""
    email = str(conn.get("profileEmail") or "").strip().casefold()
    if not email:
        return None
    hits = [
        p for b in detected if b.key == conn.get("browser") for p in b.profiles if p.email.casefold() == email
    ]
    return hits[0] if len(hits) == 1 else None


def matches_selector(conn: dict[str, Any], selector: str, detected: list[DetectedBrowser]) -> bool:
    """Whether ``selector`` names this connection: instance id or a 6+ character prefix, label, email, or its disk profile."""
    wanted = selector.strip().casefold()
    if not wanted:
        return False
    instance = str(conn.get("instanceId") or "").casefold()
    if wanted == instance or (len(wanted) >= 6 and instance.startswith(wanted)):
        return True
    if wanted in (str(conn.get(k) or "").strip().casefold() for k in ("label", "profileEmail")):
        return True
    profile = resolve_disk_profile(conn, detected)
    return profile is not None and profile.matches(selector)


def safe_connections(client: BridgeClient) -> list[dict[str, Any]]:
    """Live broker connections, or none when the broker cannot be reached."""
    try:
        return client.connections(timeout_s=2.0)
    except BridgeError:
        return []


def wait_for_connection(
    predicate: Callable[[dict[str, Any]], bool],
    *,
    exclude_instance_ids: set[str],
    timeout_s: float,
) -> dict[str, Any] | None:
    """Poll the broker until a connection outside ``exclude_instance_ids`` satisfies ``predicate``; None at the deadline."""
    client = BridgeClient(auto_start=True)
    deadline = time.monotonic() + timeout_s
    while True:
        for conn in safe_connections(client):
            if str(conn.get("instanceId") or "") not in exclude_instance_ids and predicate(conn):
                return conn
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(0.5, remaining))


def _launcher_env(stamp: dict[str, str]) -> list[tuple[str, str]]:
    endpoint = ("OPTICS_CHROME_BRIDGE_SOCKET", stamp["socket"]) if "socket" in stamp else (
        "OPTICS_CHROME_BRIDGE_ENDPOINT", stamp["endpoint"])
    return [("OPTICS_HOME", optics_home()), ("OPTICS_CHROME_BRIDGE_HOME", stamp["stateHome"]), endpoint]


def _launcher_source(stamp: dict[str, str]) -> str:
    env = _launcher_env(stamp)
    if platform_key() == "win32":
        # cmd.exe reads a batch file in the console code page; the file is UTF-8, so a non-ASCII path needs 65001.
        lines = ["@echo off", "chcp 65001 >nul", *(f'set "{k}={v.replace("%", "%%")}"' for k, v in env)]
        lines.append(f'"{stamp["python"].replace("%", "%%")}" -P -m {_HOST_MODULE} %*')
    else:
        lines = ["#!/bin/sh", "# Written by Optics Chrome Bridge setup.", *(f"export {k}={shlex.quote(v)}" for k, v in env)]
        # The stamp is this user's own install.json beside the launcher, and every value is quoted.
        lines.append(f'exec {shlex.quote(stamp["python"])} -P -m {_HOST_MODULE} "$@"')  # NOSONAR
    # Text-mode writes turn these newlines into CRLF on Windows, which cmd.exe expects.
    return "\n".join(lines) + "\n"


def native_host_manifest(launcher: pathlib.Path) -> dict[str, Any]:
    """The Native Messaging host manifest; only the bundled extension may connect."""
    return {
        "name": HOST_NAME,
        "description": "Optics Chrome Bridge native messaging host",
        "path": str(launcher),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension_id()}/"],
    }


def _manifest_text() -> str:
    return json.dumps(native_host_manifest(launcher_path()), indent=2) + "\n"


def _extension_files(root: pathlib.Path) -> list[pathlib.Path]:
    return sorted(p.relative_to(root) for p in root.rglob("*") if p.is_file())


def _extension_hash() -> str:
    src = bundled_extension_dir()
    digest = hashlib.sha256()
    for rel in _extension_files(src):
        digest.update(rel.as_posix().encode() + b"\0" + (src / rel).read_bytes() + b"\0")
    return digest.hexdigest()


def _stale_extension_files() -> list[pathlib.Path]:
    src, dst = bundled_extension_dir(), installed_extension_dir()
    return [rel for rel in _extension_files(src) if not _same_bytes(src / rel, dst / rel)]


def _same_bytes(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return b.is_file() and a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _refresh_extension_copy() -> bool:
    """Replace only the changed files of the copy Chrome loaded, each atomically; True when any changed."""
    stale = _stale_extension_files()
    src, dst = bundled_extension_dir(), installed_extension_dir()
    for rel in stale:
        target = refuse_symlinks(rel, dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
        shutil.copyfile(src / rel, tmp)
        os.replace(tmp, target)
    return bool(stale)


def _stamp_path() -> pathlib.Path:
    return state_dir() / "install.json"


def _read_stamp() -> dict[str, str]:
    try:
        data = json.loads(_stamp_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _is_executable(path: str | None) -> bool:
    """Whether ``path`` itself runs; on Windows ``which`` also finds a sibling whose name adds an extension."""
    found = shutil.which(str(path)) if path and os.path.isabs(str(path)) else None
    return found is not None and os.path.normcase(found) == os.path.normcase(str(path))


def _wanted_stamp(current: dict[str, str]) -> dict[str, str]:
    ext_hash = _extension_hash()
    pinned = current.get("python")
    # Keep the pinned interpreter while it exists and ships this extension, so python/python3 or uvx/venv runs don't flip it.
    keep = current.get("extensionHash") == ext_hash and _is_executable(pinned)
    endpoint = {"socket": str(socket_path())} if use_unix_socket() else {"endpoint": str(endpoint_file())}
    return {
        "extensionHash": ext_hash,
        "python": str(pinned) if keep else os.path.abspath(sys.executable),
        "stateHome": str(state_dir()),
        **endpoint,
    }


def _registered_value(subkey: str) -> str | None:
    import winreg  # type: ignore[import-not-found]

    try:
        return winreg.QueryValue(winreg.HKEY_CURRENT_USER, rf"{subkey}\{HOST_NAME}")
    except OSError:
        return None


def _registry_targets(detected: list[DetectedBrowser]) -> dict[str, pathlib.Path]:
    """Each distinct HKCU key to write and the manifest it names; none when the host folder is overridden."""
    if os.environ.get("OPTICS_CHROME_BRIDGE_HOST_DIR"):
        return {}
    targets: dict[str, pathlib.Path] = {}
    for browser in detected:
        if browser.win_reg_subkey and not browser.unsupported:
            targets.setdefault(browser.win_reg_subkey, browser.manifest_path)
    return targets


def _launcher_problem(stamp: dict[str, str], wanted: dict[str, str]) -> str | None:
    launcher = launcher_path()
    if not launcher.is_file():
        return f"native host launcher missing: {launcher}"
    if not stamp:
        return f"native host install record missing: {_stamp_path()}"
    if not _is_executable(stamp.get("python")):
        return f"native host interpreter missing: {stamp.get('python')}"
    if (stamp.get("stateHome"), stamp.get("socket"), stamp.get("endpoint")) != (
        wanted["stateHome"], wanted.get("socket"), wanted.get("endpoint")
    ):
        return f"native host launcher points at another broker: {stamp.get('socket') or stamp.get('endpoint')}"
    if launcher.read_text(encoding="utf-8") != _launcher_source(wanted):
        return f"native host launcher is out of date: {launcher}"
    return None


def _manifest_problems(detected: list[DetectedBrowser]) -> list[str]:
    text = _manifest_text()
    problems: list[str] = []
    for browser in detected:
        if browser.unsupported:
            continue
        try:
            current = browser.manifest_path.read_text(encoding="utf-8")
        except OSError:
            problems.append(f"{browser.display_name}: native host manifest missing at {browser.manifest_path}")
            continue
        if current != text:
            problems.append(f"{browser.display_name}: native host manifest is out of date at {browser.manifest_path}")
    if platform_key() == "win32":
        problems += [
            rf"registry key HKCU\{subkey}\{HOST_NAME} does not name {path}"
            for subkey, path in _registry_targets(detected).items()
            if _registered_value(subkey) != str(path)
        ]
    return problems


def _install_problems(detected: list[DetectedBrowser]) -> list[str]:
    stamp = _read_stamp()
    launcher = _launcher_problem(stamp, _wanted_stamp(stamp))
    problems = [launcher] if launcher else []
    if _stale_extension_files():
        problems.append(f"extension copy is out of date: {installed_extension_dir()}")
    return problems + _manifest_problems(detected)


def native_host_problems() -> list[str]:
    """What stops Chrome from starting the native host here; empty when the install is current."""
    return _install_problems(detect_installed_browsers())


def _write_registry(subkey: str, manifest_path: pathlib.Path) -> None:
    import winreg  # type: ignore[import-not-found]

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{subkey}\{HOST_NAME}") as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(manifest_path))


def _delete_registry(subkey: str) -> None:
    import winreg  # type: ignore[import-not-found]

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, rf"{subkey}\{HOST_NAME}")
    except FileNotFoundError:
        return


def _override_manifest() -> pathlib.Path | None:
    override = os.environ.get("OPTICS_CHROME_BRIDGE_HOST_DIR")
    return pathlib.Path(override) / f"{HOST_NAME}.json" if override else None


def _write_manifests(detected: list[DetectedBrowser]) -> list[str]:
    text = _manifest_text()
    paths = [b.manifest_path for b in detected if not b.unsupported]
    override = _override_manifest()
    if override is not None:
        paths.append(override)
    written = list(dict.fromkeys(paths))
    for path in written:
        if not _same_text(path, text):
            write_text(path, text)
    for subkey, path in _registry_targets(detected).items():
        _write_registry(subkey, path)
    return [str(p) for p in written]


def _same_text(path: pathlib.Path, text: str) -> bool:
    try:
        return path.read_text(encoding="utf-8") == text
    except OSError:
        return False


def _request_extension_reload() -> bool:
    try:
        reloaded = BridgeClient(auto_start=False).reload_extensions()
    except BridgeError:
        reloaded = 0
    if not reloaded:
        internal_logger.warning("[Chrome] The Optics extension files changed; reload the extension in your browser.")
    return reloaded > 0


def install_native_hosts(*, browsers: list[DetectedBrowser] | None = None) -> dict[str, Any]:
    """Install or repair the extension copy, launcher and native host manifests for every detected browser."""
    detected = detect_installed_browsers() if browsers is None else browsers
    state_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = _wanted_stamp(_read_stamp())
    loaded_before = (installed_extension_dir() / "manifest.json").is_file()
    updated = _refresh_extension_copy() and loaded_before
    launcher = write_text(launcher_path(), _launcher_source(stamp), root=state_dir())
    if platform_key() != "win32":
        os.chmod(launcher, 0o700)
    manifests = _write_manifests(detected)
    write_text(_stamp_path(), json.dumps(stamp, indent=2) + "\n", root=state_dir())
    return {
        "extensionDir": str(installed_extension_dir()),
        "extensionId": extension_id(),
        "launcher": str(launcher),
        "manifests": manifests,
        "browsers": [b.display_name for b in detected if not b.unsupported],
        "unsupported": {b.display_name: b.unsupported for b in detected if b.unsupported},
        "hostDir": os.environ.get("OPTICS_CHROME_BRIDGE_HOST_DIR"),
        "extensionUpdated": updated,
        "extensionsReloaded": updated and _request_extension_reload(),
    }


def ensure_bootstrapped(*, browsers: list[DetectedBrowser] | None = None) -> dict[str, Any] | None:
    """Install or repair the bridge when anything is missing or stale; None when it was already current."""
    detected = detect_installed_browsers() if browsers is None else browsers
    if not _install_problems(detected):
        return None
    return install_native_hosts(browsers=detected)


def _query_live_connections(client: BridgeClient | None) -> tuple[bool, list[dict[str, Any]]]:
    try:
        health = (client or BridgeClient(auto_start=False)).health(timeout_s=1.5)
    except BridgeError:
        return False, []
    return True, list(health.get("connections") or [])


def _profile_fields(conn: dict[str, Any], detected: list[DetectedBrowser]) -> dict[str, str]:
    profile = resolve_disk_profile(conn, detected)
    if profile is None:
        return {"email": str(conn.get("profileEmail") or "")}
    return {"profile_directory": profile.directory, "profile_name": profile.name, "email": profile.email}


def _live_row(conn: dict[str, Any], detected: list[DetectedBrowser]) -> BrowserStatusEntry:
    key = str(conn.get("browser") or "chromium")
    browser = next((b for b in detected if b.key == key), None)
    return BrowserStatusEntry(
        browser=key,
        browser_name=str(conn.get("browserName") or key),
        status="connected",
        is_default=bool(conn.get("isDefault")),
        instance_id=str(conn.get("instanceId") or ""),
        label=str(conn.get("label") or ""),
        tabs_count=int(conn.get("tabsCount") or 0),
        manifest_installed=browser is None or browser.manifest_installed,
        binary=browser.binary if browser else None,
        control_enabled=conn.get("controlEnabled") is not False,
        **_profile_fields(conn, detected),
    )


def _disk_status(browser: DetectedBrowser, profile: DiskProfile | None) -> Status:
    if browser.unsupported:
        return "unsupported"
    return "installed" if profile is not None and profile.extension_installed else "needs_extension"


def _disk_rows(browser: DetectedBrowser, claimed: set[tuple[str, str]], connected: bool) -> list[BrowserStatusEntry]:
    base = {"browser": browser.key, "browser_name": browser.display_name,
            "manifest_installed": browser.manifest_installed, "binary": browser.binary}
    if not browser.profiles:
        return [] if connected else [BrowserStatusEntry(status=_disk_status(browser, None), **base)]
    return [
        BrowserStatusEntry(status=_disk_status(browser, p), profile_directory=p.directory,
                           profile_name=p.name, email=p.email, **base)
        for p in browser.profiles
        if (browser.key, p.directory) not in claimed
    ]


def _with_selectors(rows: list[tuple[BrowserStatusEntry, Callable[[str], bool]]]) -> list[BrowserStatusEntry]:
    """Give each row the first of its names that picks only that row: among all rows, else among those of its browser."""
    named: list[BrowserStatusEntry] = []
    everyone = [match for _, match in rows]
    for row, own in rows:
        peers = [match for other, match in rows if other.browser == row.browser]
        ids = [row.instance_id[:n] for n in range(6, len(row.instance_id) + 1)]
        candidates = [c for c in (row.profile_name, row.profile_directory, row.label, *ids) if c]
        selector = next((c for scope in (everyone, peers) for c in candidates if own(c) and sum(match(c) for match in scope) == 1), "")
        named.append(BrowserStatusEntry(**{**asdict(row), "selector": selector}))
    return named


def discover_browsers(*, client: BridgeClient | None = None) -> dict[str, Any]:
    """Every detected browser profile and live connection, each row with a ``selector`` for ``capabilities.profile``."""
    detected = detect_installed_browsers()
    broker_running, live = _query_live_connections(client)
    rows: list[tuple[BrowserStatusEntry, Callable[[str], bool]]] = []
    for conn in live:
        rows.append((_live_row(conn, detected), lambda s, c=conn: matches_selector(c, s, detected)))
    claimed = {(r.browser, r.profile_directory) for r, _ in rows if r.profile_directory}
    for browser in detected:
        connected = any(r.browser == browser.key for r, _ in rows)
        profiles = {p.directory: p for p in browser.profiles}
        for row in _disk_rows(browser, claimed, connected):
            profile = profiles.get(row.profile_directory)
            rows.append((row, profile.matches if profile else lambda _s: False))
    ext_dir = installed_extension_dir() if installed_extension_dir().is_dir() else bundled_extension_dir()
    return {
        "broker_running": broker_running,
        "extension_id": extension_id(),
        "extension_dir": str(ext_dir),
        "connected_count": len(live),
        "browsers": [asdict(row) for row in _with_selectors(rows)],
    }


def _print_guide(name: str, url: str, copied: bool, printer: Callable[[str], None]) -> None:
    ext_dir = installed_extension_dir() if installed_extension_dir().is_dir() else bundled_extension_dir()
    on_clipboard = " (it is on your clipboard)" if copied else ""
    printer(f"\nLoad the Optics Chrome Bridge extension in {name} (one time):")
    printer(f"  1. Paste {url} into the address bar{on_clipboard}; browsers do not open it from the command line.")
    printer("  2. Turn on Developer mode (top right).")
    printer(f"  3. Click Load unpacked and choose this folder:\n       {ext_dir}")
    printer(f"     {_PICKER_HINTS.get(platform_key(), _PICKER_HINTS['linux'])}")
    printer(f"  Extension ID: {extension_id()}")


def _launchable_binary(browser: DetectedBrowser | None) -> str | None:
    return browser.binary if browser and not browser.unsupported else None


def guide_extension_load(
    browser: DetectedBrowser | None,
    *,
    predicate: Callable[[dict[str, Any]], bool],
    exclude_instance_ids: set[str],
    timeout_s: float,
    printer: Callable[[str], None],
    open_browser: bool,
    profile_directory: str | None = None,
) -> dict[str, Any] | None:
    """Print the load steps and wait up to ``timeout_s`` (0 = don't wait); only a person at the terminal gets the copy and the browser."""
    url = browser.extensions_url if browser else "chrome://extensions"
    interactive = is_interactive()
    copied = interactive and copy_to_clipboard(url)
    binary = _launchable_binary(browser)
    if interactive and open_browser and binary:
        launch_browser(binary, profile_directory=profile_directory)
    _print_guide(browser.display_name if browser else "your Chromium browser", url, copied, printer)
    if timeout_s <= 0:
        return None
    printer(f"\nWaiting up to {timeout_s:g} s for the extension to connect (Ctrl+C to cancel)...")
    conn = wait_for_connection(predicate, exclude_instance_ids=exclude_instance_ids, timeout_s=timeout_s)
    if conn is not None:
        printer(f"Connected to {describe(conn)}.")
    return conn


def _stop_broker() -> int | None:
    """Ask the broker to stop, the only clean way on Windows; kill it only when it keeps answering."""
    client = BridgeClient(auto_start=False)
    try:
        pid = client.health(timeout_s=1.0).get("pid")
    except BridgeError:
        return None
    if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
        return None
    with contextlib.suppress(BridgeError):
        client.shutdown()
    if not wait_for_broker_stop(pid, 5.0):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        wait_for_broker_stop(pid, 2.0)
    # Its files are safe to delete (and on Windows deletable at all) only once the process has exited.
    wait_for_lock_release(3.0)
    return pid


def _remove_state_entries() -> list[str]:
    removed: list[str] = []
    if installed_extension_dir().is_dir():
        shutil.rmtree(installed_extension_dir())
        removed.append(str(installed_extension_dir()))
    sock = socket_path()
    if sock.is_socket():
        sock.unlink()
        removed.append(str(sock))
    return removed + _remove_files([_stamp_path(), endpoint_file(), lock_file(), default_file()])


def _remove_files(paths: list[pathlib.Path]) -> list[str]:
    removed = [path for path in paths if path.is_file() and not path.is_symlink()]
    for path in removed:
        path.unlink()
    return [str(path) for path in removed]


def uninstall() -> dict[str, Any]:
    """Remove the manifests and registry keys, stop the broker and delete the files setup wrote."""
    detected = detect_installed_browsers()
    override = _override_manifest()
    manifests = dict.fromkeys([*(b.manifest_path for b in detected), *([override] if override else [])])
    removed_manifests = [str(p) for p in manifests if p.is_file()]
    for path in removed_manifests:
        pathlib.Path(path).unlink()
    if platform_key() == "win32":
        for subkey in _registry_targets(detected):
            _delete_registry(subkey)
    # Before the broker stops: a native host that finds no launcher exits instead of starting a new broker.
    removed = _remove_files([launcher_path()])
    stopped = _stop_broker()
    removed += _remove_state_entries()
    root = state_dir()
    emptied = root.is_dir() and not any(root.iterdir())
    if emptied:
        root.rmdir()
    return {
        "removedManifests": removed_manifests,
        "stoppedBrokerPid": stopped,
        "removedEntries": removed,
        "removedDir": str(root) if emptied else None,
    }
