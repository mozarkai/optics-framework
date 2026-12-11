"""Project file writes that never follow a symlink out of the intended tree."""
import os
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
    if current.is_symlink() or current.is_junction():
        raise OpticsError(Code.E0501, f"Refusing to write through the link {current}.")
    for part in target.relative_to(root_path).parts:
        current = current / part
        if current.is_symlink() or current.is_junction():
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


def write_text(
    path: str | os.PathLike, text: str, root: str | os.PathLike | None = None, *, newline: str | None = None,
) -> Path:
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
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(text)
        if existing is not None:
            os.chmod(tmp, existing)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def snapshot(path: str | os.PathLike, root: str | os.PathLike) -> str | None:
    """Read an exact UTF-8 snapshot of a project file, or None if it is missing."""
    target = refuse_symlinks(path, root)
    try:
        if not stat.S_ISREG(target.lstat().st_mode):
            raise OpticsError(Code.E0501, f"{target} is not a regular file.")
        with target.open(encoding="utf-8", newline="") as stream:
            return stream.read()
    except FileNotFoundError:
        return None


def _check_snapshot(path: Path, root: Path, expected: str | None) -> None:
    if snapshot(path, root) != expected:
        raise OpticsError(Code.E0501, f"{path} changed on disk while preparing the save. Review the file and retry.")


def _roll_back_file(path: Path, root: Path, written: str, previous: str | None) -> bool:
    """Restore only a matching snapshot. An edit between the read and mutation can race with rollback."""
    try:
        current = snapshot(path, root)
        if current is None and previous is None:
            return True
        if current != written:
            return False
        if previous is None:
            path.unlink()
        else:
            write_text(path, previous, root, newline="")
        return True
    except (OSError, UnicodeError, OpticsError):
        return False


def write_files(
    root: str | os.PathLike, planned: Mapping[str, str], before: Mapping[str, str | None],
) -> None:
    """Write files in order, restoring each unchanged write if a later write fails.

    Saving and rollback compare snapshots before changing a file. An external edit
    after the check can still race with replacement or deletion. Individual file
    replacements are atomic, and rollback across the batch is best effort.
    """
    root_path = Path(root)
    targets: dict[Path, tuple[str, str, str | None]] = {}
    for name, content in planned.items():
        target = refuse_symlinks(name, root_path)
        if target in targets:
            raise OpticsError(Code.E0501, f"More than one planned write targets {target}.")
        previous = before[name]
        _check_snapshot(target, root_path, previous)
        targets[target] = name, content, previous

    written: list[Path] = []
    try:
        for path, (_, content, previous) in targets.items():
            if content != previous:
                _check_snapshot(path, root_path, previous)
                write_text(path, content, root_path, newline="")
                written.append(path)
    except (OSError, UnicodeError, OpticsError) as exc:
        kept = []
        for path in reversed(written):
            name, content, previous = targets[path]
            if not _roll_back_file(path, root_path, content, previous):
                kept.append(name)
        if kept:
            raise OpticsError(
                Code.E0501, f"Project save failed. These files were not rolled back: {', '.join(kept)}.",
                cause=exc,
            ) from exc
        raise


def replace_tree(source: str | os.PathLike, destination: str | os.PathLike, root: str | os.PathLike) -> Path:
    """Replace the directory ``destination`` under ``root`` with a copy of ``source``."""
    target = refuse_symlinks(destination, root)
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    return target


def _regular_mode(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return stat.S_IMODE(info.st_mode) if stat.S_ISREG(info.st_mode) else None
