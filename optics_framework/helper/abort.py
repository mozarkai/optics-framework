"""Friendly startup-abort rendering shared by cli.py and execute.py."""

import shlex
import sys
from importlib.metadata import PackageNotFoundError, version
from typing import NoReturn

from optics_framework.helper.environment import (EnvKind, Environment, detect,
                                                 project_add_command)

HEADLESS_CV2 = "opencv-python-headless"
# Every OpenCV build on PyPI ships the same cv2 package.
CV2_DISTRIBUTIONS = (HEADLESS_CV2, "opencv-python", "opencv-contrib-python", "opencv-contrib-python-headless")


class MissingExtraError(RuntimeError):
    """A feature needs an optional extra that is not installed."""

    def __init__(self, feature: str, extra: str) -> None:
        super().__init__(f"{feature} needs the {extra} extra. Install it with:\n\n  optics setup --install {extra}")


def reinstall_command(env: Environment) -> str:
    """The command that reinstalls optics-framework in ``env``.

    A broken install is precisely the case where a hardcoded ``pip install`` is
    most likely to be wrong: uv and pipx environments have no pip to run, and a
    manager-owned one would discard the reinstall on its next sync."""
    package = "optics-framework"
    if env.kind is EnvKind.TOOL:
        return (f"pipx reinstall {package}" if env.manager == "pipx"
                else f"uv tool install --reinstall {package}")
    if env.kind is EnvKind.PROJECT:
        return f"{project_add_command(env)} {package}"
    if not env.has_pip and env.uv:
        return f"uv pip install --python {shlex.quote(env.python)} --reinstall {package}"
    return f"pip install --force-reinstall {package}"


def cv2_builds() -> dict[str, str]:
    """The installed OpenCV builds and their versions, read from package metadata without importing ``cv2``.

    pip does not remove ``opencv-python`` when an upgrade asks for
    ``opencv-python-headless`` instead, and the build that wrote ``cv2`` last
    wins, so a GUI build left behind fails to load on a machine without libxcb."""
    return {name: found for name in CV2_DISTRIBUTIONS if (found := _installed_version(name))}


def _installed_version(distribution: str) -> str | None:
    try:
        return version(distribution)
    except PackageNotFoundError:
        return None


def opencv_fix(env: Environment, builds: dict[str, str]) -> str:
    """Remove every build but the headless one, then reinstall it, whose ``cv2`` files the removal deleted."""
    if env.kind is EnvKind.TOOL:
        # pipx and uv rebuild a tool's environment, which keeps only the headless build optics asks for.
        return reinstall_command(env)
    others = " ".join(name for name in builds if name != HEADLESS_CV2)
    headless = f"{HEADLESS_CV2}=={builds[HEADLESS_CV2]}" if HEADLESS_CV2 in builds else HEADLESS_CV2
    if not env.has_pip and env.uv:
        python = shlex.quote(env.python)
        return (f"uv pip uninstall --python {python} {others}, "
                f"then uv pip install --python {python} --reinstall --no-deps {headless}")
    return f"pip uninstall -y {others}, then pip install --force-reinstall --no-deps {headless}"


def _raised_in_cv2(error: BaseException | None) -> bool:
    """Whether a frame of ``error``'s traceback runs in the cv2 package, as a GUI build's failed load does."""
    frame = error.__traceback__ if error is not None else None
    while frame is not None:
        module = frame.tb_frame.f_globals.get("__name__", "")
        if module == "cv2" or module.startswith("cv2."):
            return True
        frame = frame.tb_next
    return False


def reinstall_guidance(error: BaseException | None = None) -> tuple[str, ...]:
    """Advice for a startup that failed with ``error``, for the environment actually in use.

    When cv2 is what failed and two OpenCV builds are installed, reinstalling
    optics-framework would leave the GUI build in place, so the advice removes it
    instead. Where both builds load (macOS, Windows) they do no harm, so any other
    failure keeps the reinstall advice."""
    env = detect()
    builds = cv2_builds()
    if len(builds) > 1 and _raised_in_cv2(error):
        return (
            f"These OpenCV builds all write the cv2 module: {', '.join(builds)}. Keep only {HEADLESS_CV2}, then re-run:",
            "",
            f"  {opencv_fix(env, builds)}",
        )
    return (
        "Reinstall the package and its dependencies, then re-run:",
        "",
        f"  {reinstall_command(env)}",
    )


def abort_with_panel(lines: list[str], code: str | None = None, status: int = 1) -> NoReturn:
    """Show ``lines`` in the "Cannot start" panel, then exit with ``status``."""
    show_start_panel(lines, code)
    sys.exit(status)


def show_start_panel(lines: list[str], code: str | None = None) -> None:
    """Print ``lines`` in a red "Cannot start" panel on stderr, titled with ``code`` when given.

    rich is imported lazily: when the install is broken enough that rich
    itself is missing, the caller must still get the guidance, not a
    second traceback. Lines are rendered as plain text, not markup, since
    they carry test names, paths and exception messages verbatim.
    """
    text = _masked("\n".join(lines))
    try:
        from rich.console import Console
        from rich.panel import Panel
        from rich.text import Text

        title = f"Cannot start: {code}" if code else "Cannot start"
        Console(file=sys.stderr).print(
            Panel(Text(text), title=title, border_style="red"))
    except ImportError:
        print(f"{code}\n{text}" if code else text, file=sys.stderr)


def _masked(text: str) -> str:
    try:
        from optics_framework.common.logging_config import mask_secrets
    except ImportError:
        # An install that cannot load logging_config cannot have loaded a config, so it holds no secret.
        return text
    return mask_secrets(text)
