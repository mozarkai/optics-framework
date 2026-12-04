"""Whether a program started here can open a window: a headed browser or an Electron app needs one.

On Linux a window needs an X server or a Wayland compositor that answers. ``DISPLAY`` alone does not prove
one: over SSH without X forwarding, or after the X server stopped, it names a display that nobody serves.
Only Linux is checked: macOS and Windows have no DISPLAY or socket to test, so the check passes there.
"""

import os
import re
import shlex
import socket
import sys
from collections.abc import Mapping, Sequence

from optics_framework.common.error import Code, OpticsError

_X11_SOCKETS = "/tmp/.X11-unix"  # nosec B108 - the X server's own socket directory, only connected to
_X11_TCP_BASE = 6000
_TIMEOUT_S = 1.0
_DISPLAY_NUMBER = re.compile(r"\d+", re.ASCII)  # Match ASCII digits only.
# libwayland's socket when WAYLAND_DISPLAY is unset, which Chromium finds on its own.
_WAYLAND_DEFAULT = "wayland-0"
# The variables that decide which display a program opens its window on.
_DISPLAY_VARIABLES = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
)
# What Chromium, Playwright and Electron print when they start with no display to open a window on.
_NO_DISPLAY_SIGNS = (
    "Missing X server or $DISPLAY",
    "without having a XServer running",
    "Failed to connect to Wayland display",
    "cannot open display",
)


def no_display_hint(
    electron: bool,
    project: str | None = None,
    app_env: Mapping[str, str] | None = None,
    args: Sequence[object] = (),
) -> str:
    """The fix for a window that cannot open: ``xvfb-run`` for ``project``, or in front of the command that ran.

    xvfb-run gives an X display and sets DISPLAY, so it cannot help an Electron app that ``--ozone-platform=wayland``
    keeps off X, or one whose ``capabilities.env`` sets its own display variable; the fix names each of those first."""
    xvfb = (
        f"xvfb-run -a optics execute {shlex.quote(project)}"
        if project
        else "put xvfb-run -a in front of the optics command"
    )
    pinned = [
        f"{name}={value}"
        for name, value in (app_env or {}).items()
        if name in _DISPLAY_VARIABLES
    ]
    blockers = []
    if electron and ozone_platform(args) == "wayland":
        blockers.append(
            "capabilities.args has --ozone-platform=wayland, which keeps it off X: remove that flag or make it "
            "--ozone-platform=x11"
        )
    if electron and pinned:
        blockers.append(
            f"capabilities.env sets {', '.join(pinned)}, which xvfb-run cannot override: remove it there or point "
            "it at a display that answers"
        )
    if blockers:
        return (
            f"The Electron app cannot use the X display that xvfb-run gives while {'; and '.join(blockers)}. "
            f"Then, with no display at all, run under a virtual display: {xvfb}"
        )
    if electron:
        return f"This machine has no display, and an Electron app always opens a window. Run under a virtual display: {xvfb}"
    return (
        "This machine has no display, so a browser cannot open a window. Set headless: true under capabilities "
        f"on the playwright entry in config.yaml, or run under a virtual display: {xvfb}"
    )


def app_env(env: object) -> dict[str, str]:
    """``capabilities.env`` of an Electron app as names to values: a mapping or a list of name/value pairs."""
    try:
        pairs = dict(env or {})  # type: ignore[call-overload]
    except (TypeError, ValueError) as exc:
        raise OpticsError(
            Code.E0503,
            "capabilities.env must map names to values, as in env: {LANG: en_US.UTF-8}",
            cause=exc,
        ) from exc
    return {str(name): str(value) for name, value in pairs.items()}


def electron_env(env: object) -> dict[str, str]:
    """The environment an Electron app starts with: Optics' own, less ELECTRON_RUN_AS_NODE, plus ``capabilities.env``."""
    own = {k: v for k, v in os.environ.items() if k != "ELECTRON_RUN_AS_NODE"}
    return own | app_env(env)


def ozone_platform(args: Sequence[object]) -> str | None:
    """The display backend that Chromium's ``--ozone-platform=`` in ``args`` forces (the last one wins), or None."""
    forced = [
        str(arg).split("=", 1)[1]
        for arg in args
        if str(arg).startswith("--ozone-platform=")
    ]
    return forced[-1] if forced else None


def missing_display(
    env: Mapping[str, str] | None = None,
    electron: bool = False,
    args: Sequence[object] = (),
) -> str | None:
    """Why no window can open on this machine for a program started with ``env`` (Optics' own by default), or None.

    Chromium uses Wayland when its socket answers, ``wayland-0`` when WAYLAND_DISPLAY is unset. An Electron app
    uses Wayland only in a Wayland session (XDG_SESSION_TYPE=wayland) and X otherwise, unless its ``args`` force
    one with ``--ozone-platform=x11`` or ``--ozone-platform=wayland``."""
    if not sys.platform.startswith("linux"):
        return None
    env = os.environ if env is None else env
    forced = ozone_platform(args) if electron else None
    # As in libwayland, an unset WAYLAND_DISPLAY means wayland-0 and an empty one means no Wayland at all.
    wayland = env.get("WAYLAND_DISPLAY", _WAYLAND_DEFAULT)
    if (
        wayland
        and _uses_wayland(env, electron, forced)
        and _wayland_answers(wayland, env.get("XDG_RUNTIME_DIR", ""))
    ):
        return None
    display = env.get("DISPLAY")
    if forced != "wayland" and display and _x11_answers(display):
        return None
    return _why_no_display(env, electron, forced)


def _uses_wayland(env: Mapping[str, str], electron: bool, forced: str | None) -> bool:
    if forced is not None:
        return forced == "wayland"
    return not electron or env.get("XDG_SESSION_TYPE") == "wayland"


def _why_no_display(env: Mapping[str, str], electron: bool, forced: str | None) -> str:
    wayland, display = env.get("WAYLAND_DISPLAY"), env.get("DISPLAY")
    if forced == "wayland":
        if wayland == "":
            where = "(WAYLAND_DISPLAY is empty)"
        else:
            where = f"at {wayland or _WAYLAND_DEFAULT}"
        return f"--ozone-platform=wayland is set, but no Wayland compositor answers {where}"
    if display:
        return f"DISPLAY={display} is set, but no X server answers there"
    if not wayland:
        return "neither DISPLAY nor WAYLAND_DISPLAY is set"
    if _uses_wayland(env, electron, forced):
        return f"WAYLAND_DISPLAY={wayland} is set, but nothing answers there"
    if forced == "x11":
        return "DISPLAY is not set, and --ozone-platform=x11 makes the Electron app use X, not WAYLAND_DISPLAY"
    return "DISPLAY is not set, and an Electron app uses WAYLAND_DISPLAY only when XDG_SESSION_TYPE=wayland"


def shows_no_display(output: str) -> bool:
    """Whether a browser's or an Electron app's startup output says it found no display."""
    return any(sign in output for sign in _NO_DISPLAY_SIGNS)


def _wayland_answers(name: str, runtime_dir: str) -> bool:
    if not os.path.isabs(name) and not runtime_dir:
        return False
    return _unix_answers(
        name if os.path.isabs(name) else os.path.join(runtime_dir, name)
    )


def _x11_answers(display: str) -> bool:
    """``:1``, ``:1.0`` or ``unix:1`` is a local socket; ``host:10.0`` (SSH X forwarding) is TCP port 6000 + 10."""
    host, _, rest = display.rpartition(":")
    number = rest.split(".", 1)[0]
    if not _DISPLAY_NUMBER.fullmatch(number):
        return False
    if host in ("", "unix"):
        return _unix_answers(os.path.join(_X11_SOCKETS, f"X{number}"))
    try:
        socket.create_connection(
            (host, _X11_TCP_BASE + int(number)), timeout=_TIMEOUT_S
        ).close()
    except (OSError, ValueError, OverflowError):
        return False
    return True


def _unix_answers(path: str) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(_TIMEOUT_S)
        try:
            sock.connect(path)
        except (OSError, ValueError):
            return False
    return True
