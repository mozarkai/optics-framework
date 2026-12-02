"""Project file writes that never follow a symlink out of the intended tree."""
import os
import re
import secrets
import shutil
import stat
from collections.abc import Mapping
from pathlib import Path

from optics_framework.common.error import Code, OpticsError

_NEW_FILE_MODE = 0o666


def refuse_symlinks(path: str | os.PathLike, root: str | os.PathLike) -> Path:
    """Return ``path`` once it lies under ``root`` with no symlink at or below ``root``."""
    root_path = Path(os.path.abspath(root))
    target = Path(os.path.abspath(os.path.join(root_path, path)))
    if not target.is_relative_to(root_path):
        raise OpticsError(Code.E0501, f"Refusing to write {target}: it is outside {root_path}.")
    current = root_path
    for part in target.relative_to(root_path).parts:
        current = current / part
        if current.is_symlink():
            raise OpticsError(
                Code.E0501,
                f"Refusing to write through the symlink {current}. Replace it with a real directory or file.",
            )
    return target


def make_dirs(path: str | os.PathLike, root: str | os.PathLike) -> Path:
    """Create ``path`` under ``root``, refusing symlinked components."""
    target = refuse_symlinks(path, root)
    target.mkdir(parents=True, exist_ok=True)
    return target


def write_text(path: str | os.PathLike, text: str, root: str | os.PathLike | None = None) -> Path:
    """Atomically replace ``path`` with ``text``; a symlink at ``path`` is replaced, never written through."""
    target = Path(path)
    if root is not None:
        target = refuse_symlinks(target.parent, root) / target.name
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    existing = _regular_mode(target)
    # O_EXCL refuses a planted file or symlink; a new file gets the user's umask, as open() would.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _NEW_FILE_MODE if existing is None else 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if existing is not None:
            os.chmod(tmp, existing)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


class RestoreFailed(OSError):
    """``replace_dir`` failed and could not put the previous directory back; it is still at ``kept_at``."""

    def __init__(self, message: str, kept_at: Path):
        super().__init__(message)
        self.kept_at = kept_at


def _sibling(target: Path, kind: str) -> Path:
    return target.with_name(f".{target.name}.{secrets.token_hex(8)}.{kind}")


def in_replace_dir_sibling(path: Path, target: Path) -> bool:
    """Whether ``path`` lies in a ``.new`` or ``.old`` folder that ``replace_dir`` made beside ``target``."""
    if not path.is_relative_to(target.parent) or path.parent == target.parent:
        return False
    folder = path.relative_to(target.parent).parts[0]
    return re.fullmatch(rf"\.{re.escape(target.name)}\.[0-9a-f]{{16}}\.(?:new|old)", folder) is not None


def replace_dir(files: Mapping[str, str | os.PathLike], destination: str | os.PathLike, root: str | os.PathLike) -> Path:
    """Replace the directory ``destination`` under ``root`` with one that holds each source file under its name.

    The new directory is filled in a hidden ``.new`` sibling, so a failed copy leaves the old one as it was.
    The old one is then renamed to a hidden ``.old`` sibling and the new one renamed into its place: two
    renames, not one atomic step. If the second fails the old one is renamed back; if that fails too,
    ``RestoreFailed`` says where it is. A sibling that cannot be removed, or that a crash leaves, stays;
    ``in_replace_dir_sibling`` tells readers which files to skip.
    """
    target = refuse_symlinks(destination, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = _sibling(target, "new")
    staging.mkdir()
    old: Path | None = None
    try:
        for name, source in files.items():
            shutil.copy2(source, staging / name)
        if target.exists():
            old = _sibling(target, "old")
            os.rename(target, old)
        os.rename(staging, target)
    except BaseException as error:
        shutil.rmtree(staging, ignore_errors=True)
        if old is None or target.exists():
            raise
        try:
            os.rename(old, target)
        except OSError as restore_error:
            note = f"The previous {target.name} could not be put back ({restore_error}) and is in {old}."
            if isinstance(error, Exception):
                raise RestoreFailed(f"{error}. {note}", old) from error
            error.add_note(note)
            raise error
        raise
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)
    return target


def remove_tree(path: str | os.PathLike, root: str | os.PathLike) -> None:
    """Delete the directory ``path`` under ``root`` if it is there, refusing symlinked components."""
    target = refuse_symlinks(path, root)
    if target.is_dir():
        shutil.rmtree(target)


def _regular_mode(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return stat.S_IMODE(info.st_mode) if stat.S_ISREG(info.st_mode) else None
