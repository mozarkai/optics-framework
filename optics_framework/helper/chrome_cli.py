"""``optics chrome setup|status|default|where|uninstall``."""

from __future__ import annotations

import json
from typing import Any

from rich.markup import escape
from rich.text import Text

from optics_framework.engines.drivers.chrome_bridge.browsers import detect_installed_browsers, find_browser
from optics_framework.engines.drivers.chrome_bridge.client import BridgeClient, BridgeError
from optics_framework.engines.drivers.chrome_bridge.protocol import (
    endpoint_file,
    extension_id,
    installed_extension_dir,
    socket_path,
    state_dir,
    use_unix_socket,
)
from optics_framework.engines.drivers.chrome_bridge.install import (
    conn_matches_browser,
    describe,
    discover_browsers,
    guide_extension_load,
    install_native_hosts,
    is_interactive,
    launcher_path,
    matches_selector,
    native_host_problems,
    safe_connections,
    uninstall,
)
from optics_framework.helper.console import safe_console

_console = safe_console()
_WAIT_S = 120.0
_STATUS_STYLES = {
    "connected": ("connected", "green"),
    "installed": ("installed, browser closed", "cyan"),
    "needs_extension": ("needs the extension", "yellow"),
    "unsupported": ("unsupported", "red"),
}


def _say(text: str | Text, *, markup: bool = False) -> None:
    _console.print(text, markup=markup, highlight=False, soft_wrap=True)


def _print_install(info: dict[str, Any]) -> None:
    _say(f"[green]Installed the Optics Chrome Bridge[/green] (extension ID {info['extensionId']})", markup=True)
    _say(f"  Extension folder: {info['extensionDir']}")
    if info["hostDir"]:
        _say(f"  Native host manifest written to {info['hostDir']} (OPTICS_CHROME_BRIDGE_HOST_DIR)")
    else:
        _say(f"  Native host registered for: {', '.join(info['browsers']) or 'no browser found'}")
    for name, reason in info["unsupported"].items():
        _say(f"  {name} is skipped: {reason}")
    if info["extensionUpdated"] and not info["extensionsReloaded"]:
        _say("  The extension files changed; reload the extension in your browser.")


def _report_connected(browser: str | None) -> bool:
    connected = [c for c in safe_connections(BridgeClient(auto_start=False)) if conn_matches_browser(c, browser)]
    ready = [c for c in connected if c.get("controlEnabled") is not False]
    if ready:
        _say(f"\nAlready connected: {', '.join(describe(c) for c in ready)}. Ready to run with driver: chrome.")
    if len(ready) < len(connected):
        paused = ", ".join(describe(c) for c in connected if c not in ready)
        _say(f"\nPaused in the extension popup: {paused}. Turn on 'Allow Optics to control this profile' to run there.")
    return bool(connected)


def run_setup(*, browser: str | None = None, wait: bool = True, open_browser: bool = True) -> int:
    """Install the native host and guide loading the extension; opens and waits only when a person is at the terminal."""
    detected = detect_installed_browsers()
    _print_install(install_native_hosts(browsers=detected))
    target = find_browser(detected, browser)
    if browser and target is None:
        _say(f"[red]No installed browser is named {escape(repr(browser))}.[/red]", markup=True)
        return 1
    if _report_connected(browser):
        return 0
    interactive = is_interactive()
    timeout_s = _WAIT_S if wait and interactive else 0.0
    conn = guide_extension_load(
        target,
        predicate=lambda c: conn_matches_browser(c, browser),
        exclude_instance_ids=set(),
        timeout_s=timeout_s,
        printer=_say,
        open_browser=open_browser and interactive,
    )
    if timeout_s and conn is None:
        _say("[yellow]The extension did not connect. Run `optics chrome status` after loading it.[/yellow]", markup=True)
        return 1
    return 0


def _profile_text(entry: dict[str, Any]) -> str:
    name = entry["profile_name"] or entry["profile_directory"]
    if name and entry["email"]:
        return f"{name} ({entry['email']})"
    return name or entry["email"] or "(no profile)"


def _status_text(entry: dict[str, Any]) -> Text:
    label, style = _STATUS_STYLES[entry["status"]]
    if entry["is_default"]:
        label += " (default)"
    if entry["status"] == "connected":
        label += f", {entry['tabs_count']} tab(s)"
        if entry.get("control_enabled") is False:
            label += ", paused"
            style = "yellow"
    elif not entry["manifest_installed"]:
        label += ", native host missing"
    return Text(label, style=style)


def _status_line(entry: dict[str, Any]) -> Text:
    line = Text(f"{entry['browser_name']}  {_profile_text(entry)}  ")
    if entry["status"] == "connected":
        line.append(f"label {entry['label'] or '(no label)'}  ")
    line.append_text(_status_text(entry))
    line.append(f"  selector: {entry['selector'] or '(none)'}")
    return line


def run_status(*, as_json: bool = False) -> int:
    """Print the bridge state and every detected browser profile with the selector that picks it."""
    data = discover_browsers()
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        _print_status(data)
    return 0


def _print_status(data: dict[str, Any]) -> None:
    broker = "[green]running[/green]" if data["broker_running"] else "[dim]stopped[/dim]"
    _say(f"Broker: {broker}  Extension ID: {data['extension_id']}", markup=True)
    _say(f"Extension folder: {data['extension_dir']}\n")
    for entry in data["browsers"]:
        _say(_status_line(entry))
    if not data["browsers"]:
        _say("[yellow]No Chrome, Brave or Edge found on this machine.[/yellow]", markup=True)
    for problem in native_host_problems():
        _say(f"Needs `optics chrome setup`: {problem}")
    if data["connected_count"] == 0:
        _say("\nRun [bold]optics chrome setup[/bold] to connect a browser.", markup=True)


def run_set_default(selector: str) -> int:
    """Make the one connected browser that ``selector`` names the default for runs without a profile."""
    client = BridgeClient(auto_start=False)
    connected = safe_connections(client)
    detected = detect_installed_browsers()
    hits = [c for c in connected if matches_selector(c, selector, detected)]
    if len(hits) != 1:
        problem = "names more than one connected browser" if hits else "names no connected browser"
        candidates = ", ".join(f"{describe(c)} [{str(c.get('instanceId'))[:8]}]" for c in hits or connected) or "none"
        _say(f"{selector!r} {problem}. Connected: {candidates}.")
        return 1
    try:
        chosen = client.set_default(str(hits[0]["instanceId"]))
    except BridgeError as exc:
        _say(f"Could not set the default browser: {exc}")
        return 1
    _say(f"Default browser set to {describe(chosen)}.")
    return 0


def run_where() -> int:
    """Print the paths of the extension copy, native host launcher, manifests and broker endpoint."""
    ext_dir = installed_extension_dir()
    _say(f"extension_id: {extension_id()}")
    _say(f"extension:    {ext_dir}{'' if ext_dir.is_dir() else '  (not installed; run `optics chrome setup`)'}")
    _say(f"launcher:     {launcher_path()}")
    _say(f"broker:       {socket_path() if use_unix_socket() else endpoint_file()}")
    for browser in detect_installed_browsers():
        _say(f"manifest[{browser.key}]: {browser.manifest_path}  ({'installed' if browser.manifest_installed else 'missing'})")
    return 0


def run_uninstall() -> int:
    """Remove the native host manifests, stop the broker and delete the files setup wrote."""
    res = uninstall()
    for path in res["removedManifests"]:
        _say(f"Removed manifest: {path}")
    if res["stoppedBrokerPid"]:
        _say(f"Stopped broker (pid {res['stoppedBrokerPid']})")
    if res["removedDir"]:
        _say(f"Removed state folder: {res['removedDir']}")
    elif state_dir().is_dir():
        _say(f"Kept {state_dir()} because it holds files setup did not write.")
    _say("Last, remove the Optics Chrome Bridge extension on the extensions page of each browser.")
    return 0
