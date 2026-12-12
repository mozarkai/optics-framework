"""Friendly startup-abort rendering shared by cli.py and execute.py."""

import shlex
import sys
from typing import NoReturn

from optics_framework.helper.environment import (EnvKind, detect,
                                                 project_add_command)


class MissingExtraError(RuntimeError):
    """A feature needs an optional extra that is not installed."""

    def __init__(self, feature: str, extra: str) -> None:
        super().__init__(f"{feature} needs the {extra} extra. Install it with:\n\n  optics setup --install {extra}")


def reinstall_guidance() -> tuple[str, ...]:
    """Reinstall advice for the environment actually in use.

    A broken install is precisely the case where a hardcoded ``pip install`` is
    most likely to be wrong: uv and pipx environments have no pip to run, and a
    manager-owned one would discard the reinstall on its next sync."""
    env = detect()
    package = "optics-framework"
    if env.kind is EnvKind.TOOL:
        command = (f"pipx reinstall {package}" if env.manager == "pipx"
                   else f"uv tool install --reinstall {package}")
    elif env.kind is EnvKind.PROJECT:
        command = f"{project_add_command(env)} {package}"
    elif not env.has_pip and env.uv:
        command = (f"uv pip install --python {shlex.quote(env.python)} "
                   f"--reinstall {package}")
    else:
        command = f"pip install --force-reinstall {package}"
    return (
        "Reinstall the package and its dependencies, then re-run:",
        "",
        f"  {command}",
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
        body = Text(text)
        console = Console(file=sys.stderr)
        # Not console.is_terminal: FORCE_COLOR makes Rich call a redirected stderr a terminal.
        if not (sys.stderr and sys.stderr.isatty()):
            # A log has no screen edge, and a path folded at 80 columns breaks between the panel's borders.
            body.expand_tabs(console.tab_size)
            console.width = max([console.width, *(line.cell_len + 4 for line in body.split("\n"))])
        console.print(Panel(body, title=title, border_style="red"))
    except ImportError:
        print(f"{code}\n{text}" if code else text, file=sys.stderr)


def _masked(text: str) -> str:
    try:
        from optics_framework.common.logging_config import mask_secrets
    except ImportError:
        # An install that cannot load logging_config cannot have loaded a config, so it holds no secret.
        return text
    return mask_secrets(text)
