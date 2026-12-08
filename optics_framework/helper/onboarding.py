"""First-run onboarding banner, ``~/.optics/.onboarded`` marker, and post-init CLI guidance."""
import json
import os

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from optics_framework.common.optics_home import optics_home
from optics_framework.helper.environment import shell_join
from optics_framework.helper.version import VERSION

_console = Console()
_CMD_STYLE = "cyan bold"


def _marker_path() -> str:
    """Path of ``~/.optics/.onboarded``, resolved lazily so tests can monkeypatch ``HOME``."""
    return os.path.join(optics_home(), ".onboarded")


def is_first_run() -> bool:
    """True until a valid JSON-object marker exists; corrupt or unreadable markers fail open to first-run."""
    try:
        with open(_marker_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return True
    return not isinstance(data, dict)


def mark_onboarded() -> None:
    """Best-effort write of the version-stamped first-run marker, swallowing filesystem errors for read-only HOME."""
    try:
        os.makedirs(os.path.dirname(_marker_path()), exist_ok=True)
        with open(_marker_path(), "w", encoding="utf-8") as fh:
            json.dump({"version": VERSION}, fh)
    except OSError:
        pass


def blank_line() -> None:
    """Print a blank line to separate consecutive rich wizard prompts."""
    _console.print()


def welcome(first_run: bool = False) -> None:
    """Print the welcome banner (with a greeting when ``first_run`` is True)."""
    body = Text()
    if first_run:
        body.append("👋 First time here? We'll walk you through it.\n\n")
    body.append("Optics drives real phones and browsers with plain-English "
                "test steps — no code required.\n\n")
    body.append("Golden path:\n", style="bold")
    body.append("  optics quickstart", style=_CMD_STYLE)
    body.append("   Create a project, pick your platform, get a ready config.\n")
    body.append("  optics doctor", style=_CMD_STYLE)
    body.append("      Check your environment and project setup.\n")
    body.append("  optics --help", style=_CMD_STYLE)
    body.append("       See everything else optics can do.")
    _console.print(Panel(body, title="Optics Framework",
                         subtitle=f"v{VERSION}", border_style="cyan"))


def print_what_next(project_path: str) -> None:
    """Print the short closing panel shown after a passing first run."""
    body = Text()
    body.append("That was a real run — the same steps work everywhere else.\n\n")
    body.append("Keep building\n", style="bold")
    body.append("  optics live", style=_CMD_STYLE)
    body.append(f" {shell_join([project_path])}\n", style="yellow")
    body.append("      Try steps interactively against a live target.\n")
    body.append("  optics list", style=_CMD_STYLE)
    body.append("\n      Every step you can put in a test.\n\n")
    body.append("Drive Optics from elsewhere\n", style="bold")
    body.append("  optics serve", style=_CMD_STYLE)
    body.append("      Run keywords over HTTP.\n")
    body.append("  optics mcp", style=_CMD_STYLE)
    body.append("        Let an AI agent drive your app.")
    _console.print(Panel(body, title="What next", border_style="green"))


def print_next_steps(project_path: str, *, configured: bool = False) -> None:
    """Print next CLI steps, leading with ``optics configure`` when ``configured`` is False."""
    where = shell_join([project_path])
    body = Text()
    if not configured:
        body.append("  optics configure", style=_CMD_STYLE)
        body.append(f" {where}\n", style="yellow")
        body.append("      Answer a few questions to generate config.yaml.\n")
    body.append("  optics dry_run", style=_CMD_STYLE)
    body.append(f" {where}\n", style="yellow")
    body.append("      Validate your test steps without touching a device.\n")
    if configured:
        body.append("  optics execute", style=_CMD_STYLE)
        body.append(f" {where}\n", style="yellow")
        body.append("      Run your tests for real.")
    else:
        body.rstrip()
    _console.print(Panel(body, title="Next steps", border_style="green"))
