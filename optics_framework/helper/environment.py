"""Where an engine install is allowed to write.

*Can* we write here and *may* we are independent questions: uv tool and pipx
environments ship no pip, lock-managed project venvs undo anything installed
behind their manager's back, and PEP 668 base interpreters refuse outright — and
the environments without pip are disproportionately the ones that forbid
mutation, so "fall back to uv when pip is missing" answers the wrong one.

Classification uses stdlib signals only, no subprocesses, so ``abort`` can
import this while the rest of the package is still failing to load.
"""
import configparser
import os
import shlex
import shutil
import sys
import sysconfig
from dataclasses import dataclass
from enum import StrEnum
from importlib.util import find_spec
from pathlib import Path
from subprocess import list2cmdline  # nosec B404

_PEP668_FALLBACK = (
    "This interpreter is managed by your operating system or Python installer, "
    "so it refuses package installs.")

_LOCKFILES = {
    "uv.lock": "uv",
    "poetry.lock": "poetry",
    "pdm.lock": "pdm",
    "Pipfile.lock": "pipenv",
}

_ACTIVE_MANAGER_VARS = {
    "POETRY_ACTIVE": "poetry",
    "PIPENV_ACTIVE": "pipenv",
    "PDM_PROJECT_ROOT": "pdm",
}

_ADD_COMMANDS = {
    "uv": "uv add",
    "poetry": "poetry add",
    "pdm": "pdm add",
    "pipenv": "pipenv install",
}

# Stands in for a real requirement when the caller only wants to know whether
# an environment refuses installs, so the rendered command reads as a template.
_PLACEHOLDER_SPEC = "optics-framework[<engine>]"

_MAKE_VENV_POSIX = ("python3 -m venv .venv && . .venv/bin/activate && "
                    "pip install optics-framework")
_MAKE_VENV_WINDOWS = ("python -m venv .venv; .venv\\Scripts\\Activate.ps1; "
                      "pip install optics-framework")


def _make_venv_hint() -> str:
    """Platform-appropriate virtualenv creation command (PowerShell vs POSIX)."""
    return _MAKE_VENV_WINDOWS if os.name == "nt" else _MAKE_VENV_POSIX


class EnvKind(StrEnum):
    """How the running interpreter is owned."""

    VENV = "venv"
    PROJECT = "project"
    TOOL = "tool"
    SYSTEM_MANAGED = "system-managed"
    SYSTEM = "system"
    CONDA = "conda"


@dataclass(frozen=True)
class Environment:
    kind: EnvKind
    python: str
    prefix: str
    has_pip: bool
    writable: bool
    creator: str | None = None
    manager: str | None = None
    uv: str | None = None
    pep668_error: str | None = None


@dataclass(frozen=True)
class InstallPlan:
    """Either a runnable ``command`` or a refusal carrying a ``manual`` command for the user."""

    command: list[str] | None
    note: str = ""
    manual: str | None = None

    def describe(self) -> str:
        if self.manual:
            return f"{self.note}\n\n{self.manual}" if self.note else self.manual
        return self.note


def _pyvenv_creator(prefix: Path) -> str | None:
    """Tool that built this venv from ``pyvenv.cfg`` (uv, virtualenv, or stdlib), or ``None`` if not a venv."""
    try:
        text = (prefix / "pyvenv.cfg").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        key, separator, _ = line.partition("=")
        if separator and key.strip() in ("uv", "virtualenv"):
            return key.strip()
    return "venv"


def _pep668_error(in_venv: bool) -> str | None:
    """Text of PEP 668 ``EXTERNALLY-MANAGED`` marker for base interpreters only (venvs inherit the base stdlib dir)."""
    if in_venv:
        return None
    stdlib = sysconfig.get_path("stdlib", sysconfig.get_default_scheme())
    try:
        text = (Path(stdlib) / "EXTERNALLY-MANAGED").read_text(encoding="utf-8")
    except OSError:
        return None
    parser = configparser.ConfigParser()
    try:
        parser.read_string(text)
    except configparser.Error:
        return _PEP668_FALLBACK
    error = parser.get("externally-managed", "Error", fallback="").strip()
    return error or _PEP668_FALLBACK


def _project_manager(prefix: Path) -> str | None:
    """Dependency manager owning this venv via active env vars or an adjacent lockfile, else ``None``."""
    for variable, manager in _ACTIVE_MANAGER_VARS.items():
        if os.environ.get(variable):
            return manager
    for lockfile, manager in _LOCKFILES.items():
        if (prefix.parent / lockfile).is_file():
            return manager
    return None


def _tool_manager(prefix: Path) -> str | None:
    """Tool installer owning this environment (receipt file or ephemeral ``uvx`` cache path), else ``None``."""
    if (prefix / "uv-receipt.toml").is_file():
        return "uv"
    if (prefix / "pipx_metadata.json").is_file():
        return "pipx"
    if "archive-v0" in prefix.parts:
        return "uv"
    return None


def detect() -> Environment:
    prefix = Path(sys.prefix)
    in_venv = sys.prefix != sys.base_prefix
    shared = {
        "python": sys.executable,
        "prefix": str(prefix),
        "has_pip": find_spec("pip") is not None,
        "writable": os.access(sysconfig.get_path("purelib"), os.W_OK),
        "uv": os.environ.get("UV") or shutil.which("uv"),
    }

    if (prefix / "conda-meta").is_dir():
        return Environment(kind=EnvKind.CONDA, manager="conda", **shared)

    tool = _tool_manager(prefix)
    if tool:
        return Environment(kind=EnvKind.TOOL, manager=tool, **shared)

    creator = _pyvenv_creator(prefix)
    if in_venv:
        manager = _project_manager(prefix)
        return Environment(
            kind=EnvKind.PROJECT if manager else EnvKind.VENV,
            creator=creator, manager=manager, **shared)

    error = _pep668_error(in_venv)
    return Environment(
        kind=EnvKind.SYSTEM_MANAGED if error else EnvKind.SYSTEM,
        creator=creator, pep668_error=error, **shared)


# cmd.exe ends or redirects a command at these outside double quotes, while list2cmdline quotes only whitespace.
_CMD_SPECIAL = frozenset("&|<>^()")


def shell_join(args: list[str]) -> str:
    """One command line that the shell of this OS splits back into ``args``."""
    if os.name != "nt":
        return shlex.join(args)
    return " ".join(_cmd_arg(arg) for arg in args)


def _cmd_arg(arg: str) -> str:
    quoted = list2cmdline([arg])
    if quoted.startswith('"') or not _CMD_SPECIAL & set(arg):
        return quoted
    # Backslashes before the closing quote would escape it, so they are doubled, as list2cmdline does when it quotes.
    trailing = len(quoted) - len(quoted.rstrip("\\"))
    return '"' + quoted + "\\" * trailing + '"'


def project_add_command(env: Environment) -> str:
    """The command that adds a dependency through this environment's manager."""
    return _ADD_COMMANDS.get(env.manager or "uv", "uv add")


def _tool_manual(manager: str, specs: list[str]) -> str:
    """Reinstall command for a tool environment (``uv --with`` or ``pipx inject``)."""
    head, *rest = (shlex.quote(spec) for spec in specs)
    if manager == "uv":
        companions = "".join(f" --with {spec}" for spec in rest)
        return f"  uv tool install {head}{companions}"
    lines = [f"  pipx install --force {head}"]
    if rest:
        lines.append(f"  pipx inject optics-framework {' '.join(rest)}")
    return "\n".join(lines)


def _direct_plan(env: Environment, specs: list[str]) -> InstallPlan:
    if not env.writable:
        return InstallPlan(
            None,
            f"{env.prefix} is read-only, so nothing can be installed into it.",
            f"  {_make_venv_hint()}")
    if env.has_pip:
        # --disable-pip-version-check: pip's "a new release is available"
        # notice is noise in the middle of a guided first install.
        return InstallPlan([env.python, "-m", "pip", "install",
                            "--disable-pip-version-check", *specs])
    if env.uv:
        return InstallPlan(
            [env.uv, "pip", "install", "--python", env.python, *specs],
            "This environment has no pip; installing with uv instead.")
    return InstallPlan(
        None,
        "This environment has neither pip nor uv, so engines cannot be "
        "installed into it.",
        f"  {_make_venv_hint()}")


def plan_install(env: Environment, specs: list[str]) -> InstallPlan:
    """Plan how to install ``specs`` in ``env``, refusing manager-owned environments whose next sync would undo it."""
    quoted = " ".join(shlex.quote(spec) for spec in specs)

    if env.kind is EnvKind.CONDA:
        return InstallPlan(
            None,
            "Conda is not supported: easyocr and optics-framework need "
            "conflicting numpy majors under Conda.",
            f"  {_make_venv_hint()}")

    if env.kind is EnvKind.TOOL:
        manager = env.manager or "uv"
        if manager == "uv" and env.uv and "archive-v0" not in Path(env.prefix).parts and os.name != "nt":
            head, *rest = specs
            return InstallPlan(
                [env.uv, "tool", "install", "--force", head, *(arg for spec in rest for arg in ("--with", spec))],
                "This is a uv tool environment, so uv installs the tool again with these packages.")
        return InstallPlan(
            None,
            f"This is a {manager} tool environment, which {manager} rebuilds on "
            "every upgrade — anything installed into it directly is lost.",
            _tool_manual(manager, specs))

    if env.kind is EnvKind.PROJECT:
        manager = env.manager or "uv"
        return InstallPlan(
            None,
            f"This environment is managed by {manager}, which prunes packages "
            "its lockfile does not list.",
            f"  {project_add_command(env)} {quoted}")

    if env.kind is EnvKind.SYSTEM_MANAGED:
        return InstallPlan(
            None, env.pep668_error or _PEP668_FALLBACK, f"  {_make_venv_hint()}")

    return _direct_plan(env, specs)


_UPGRADE_COMMANDS = {
    "uv": "uv sync --upgrade-package optics-framework",
    "poetry": "poetry add optics-framework@latest",
    "pdm": "pdm update --unconstrained optics-framework",
    "pipenv": "pipenv update optics-framework",
}


def _tool_upgrade(env: Environment) -> InstallPlan:
    """A tool installer upgrades its own environment; Windows locks the running ``optics`` executable."""
    manager = env.manager or "uv"
    if "archive-v0" in Path(env.prefix).parts:
        return InstallPlan(None, "uvx runs a cached release.", "  uvx optics-framework@latest")
    command = ["uv", "tool", "upgrade", "optics-framework"] if manager == "uv" else ["pipx", "upgrade", "optics-framework"]
    found = env.uv if manager == "uv" else shutil.which("pipx")
    if os.name == "nt" or not found:
        return InstallPlan(None, f"This is a {manager} tool environment; upgrade it with:", f"  {shell_join(command)}")
    return InstallPlan([found, *command[1:]])


def _project_upgrade(manager: str, spec: str, latest: str) -> str:
    """The manager's upgrade command; uv keeps a pin on ``uv sync``, so a known release is added as the new floor."""
    if manager == "uv" and latest:
        return f'uv add "{spec}>={latest}"'
    return _UPGRADE_COMMANDS.get(manager, _UPGRADE_COMMANDS["uv"])


def plan_upgrade(env: Environment, spec: str = "optics-framework", latest: str = "") -> InstallPlan:
    """Decide how optics-framework moves to its newest release in ``env``; ``spec`` names the extras to keep."""
    if env.kind is EnvKind.TOOL:
        return _tool_upgrade(env)
    if env.kind is EnvKind.PROJECT:
        manager = env.manager or "uv"
        return InstallPlan(
            None,
            f"This environment is managed by {manager}; upgrade through it so the lockfile keeps the new version:",
            f"  {_project_upgrade(manager, spec, latest)}")
    plan = plan_install(env, ["--upgrade", spec])
    if os.name == "nt" and plan.command is not None:
        line = shell_join(plan.command)
        call = f"& {line}" if line.startswith('"') else line
        return InstallPlan(None, "Windows locks optics.exe while it runs; upgrade from PowerShell with:", f"  {call}")
    return plan


def describe(env: Environment) -> tuple[str, str, str] | None:
    """``(status, detail, hint)`` for ``optics doctor``, or ``None`` when installs work (doctor lists action items only)."""
    plan = plan_install(env, [_PLACEHOLDER_SPEC])
    if plan.command is not None:
        return None
    return "warn", f"{env.kind} — {plan.note}", plan.manual or ""
