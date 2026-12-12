"""Project file writes that never follow a symlink out of the intended tree."""
import os
import secrets
import shutil
import stat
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
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if existing is not None:
            os.chmod(tmp, existing)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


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


def _verified_write_target(
    name: str | os.PathLike, desired: str, old: str | None,
    root: str | os.PathLike,
) -> Path:
    """Validate one target and its initial, exact-text snapshot."""
    target = refuse_symlinks(name, root)
    if not isinstance(desired, str):
        raise TypeError(f"Planned contents for {target} must be text")
    if old is not None and not isinstance(old, str):
        raise TypeError(f"Before snapshot for {target} must be text or None")
    if target.exists() and not target.is_file():
        raise OpticsError(Code.E0501, f"Refusing non-file write target: {target}")
    current = _read_raw_text(target) if target.exists() else None
    if current != old:
        raise OpticsError(Code.E0501, f"Project file changed since it was loaded: {target}")
    return target


def _checked_write_targets(
    root: str | os.PathLike,
    planned: dict[str | os.PathLike, str],
    before: dict[str | os.PathLike, str | None],
) -> list[tuple[Path, str, str | None]]:
    """Build the complete plan before modifying any project file."""
    if set(planned) != set(before):
        raise ValueError("before must describe exactly the planned files")
    targets: list[tuple[Path, str, str | None]] = []
    seen: set[Path] = set()
    for name, desired in planned.items():
        old = before[name]
        target = _verified_write_target(name, desired, old, root)
        if target in seen:
            raise OpticsError(Code.E0501, f"Duplicate write target: {target}")
        seen.add(target)
        targets.append((target, desired, old))
    return targets


def _write_if_unchanged(
    target: Path, desired: str, old: str | None, root: str | os.PathLike,
) -> None:
    refuse_symlinks(target, root)
    current = _read_raw_text(target) if target.exists() else None
    if current != old:
        raise OpticsError(Code.E0501, f"Project file changed during save: {target}")
    write_text(target, desired, root=root)


def _restore_if_unchanged(
    target: Path, desired: str, old: str | None, root: str | os.PathLike,
) -> bool:
    """Return False when another writer changed or removed the file."""
    refuse_symlinks(target, root)
    current = _read_raw_text(target) if target.exists() else None
    if current != desired:
        return False
    if old is None:
        target.unlink()
    else:
        write_text(target, old, root=root)
    return True


def _rollback_writes(
    written: list[tuple[Path, str, str | None]], root: str | os.PathLike,
) -> list[str]:
    """Restore only files whose content still equals this batch's write."""
    conflicts: list[str] = []
    for target, desired, old in reversed(written):
        try:
            if not _restore_if_unchanged(target, desired, old, root):
                conflicts.append(str(target))
        except Exception:
            conflicts.append(str(target))
    return conflicts


def write_files(
    root: str | os.PathLike,
    planned: dict[str | os.PathLike, str],
    before: dict[str | os.PathLike, str | None],
) -> list[Path]:
    """Write multiple files with preflight stale-checks and conflict-safe rollback.

    A batch is best-effort, not an OS-level atomic transaction across processes.
    """
    targets = _checked_write_targets(root, planned, before)
    written: list[tuple[Path, str, str | None]] = []
    try:
        for target, desired, old in targets:
            _write_if_unchanged(target, desired, old, root)
            written.append((target, desired, old))
    except Exception as exc:
        conflicts = _rollback_writes(written, root)
        message = "Multi-file project save failed"
        if conflicts:
            message += "; could not roll back externally changed or inaccessible files: " + ", ".join(conflicts)
        raise OpticsError(Code.E0501, message=message, cause=exc) from exc
    return [target for target, _, _ in targets]


def _read_raw_text(path: Path) -> str:
    """Read exact line endings so a stale check detects CRLF changes too."""
    with path.open("r", encoding="utf-8", newline="") as stream:
        return stream.read()
