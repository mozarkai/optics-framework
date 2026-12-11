"""Discover packaged sample names without importing project initialization."""

from pathlib import Path


# Files/directories that must never be copied out of a sample template.
TEMPLATE_SKIP_NAMES = {"__pycache__"}


def is_template_junk(name: str) -> bool:
    """True for hidden files (e.g. .DS_Store) and build cruft."""
    return name.startswith(".") or name in TEMPLATE_SKIP_NAMES


def samples_dir() -> Path:
    return Path(__file__).parent.parent / "samples"


def available_templates() -> list[str]:
    """Sample project names shippable via ``optics init --template``, discovered
    from the packaged ``samples/`` directory. Single source of truth for the
    ``--template`` help text and the shell-completion candidate lists."""
    samples = samples_dir()
    if not samples.is_dir():
        return []
    return sorted(
        p.name for p in samples.iterdir()
        if p.is_dir() and not is_template_junk(p.name)
    )
