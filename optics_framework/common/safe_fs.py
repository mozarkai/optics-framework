"""Project file writes that never follow a symlink out of the intended tree."""
import errno
import os
import secrets
import shutil
import stat
from pathlib import Path

from optics_framework.common.error import Code, OpticsError

_NEW_FILE_MODE = 0o666
# Windows has no O_NOFOLLOW; there the lstat check in open_output is the guard.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_OPEN_FLAGS = {
    "w": os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
    "a": os.O_WRONLY | os.O_CREAT | os.O_APPEND,
    "r+": os.O_RDWR,
}


def _symlink_refused(path: str | os.PathLike) -> OpticsError:
    return OpticsError(
        Code.E0501, f"Refusing to write through the symlink {path}. Replace it with a real directory or file.")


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
            raise _symlink_refused(current)
    return target


def open_output(path: str | os.PathLike, mode: str = "w", **kwargs):
    """Open a run output (``w``, ``a`` or ``r+``, text or binary); a symlink at ``path`` is refused, never followed."""
    target = Path(path)
    if target.is_symlink():
        raise _symlink_refused(target)
    try:
        fd = os.open(target, _OPEN_FLAGS[mode.replace("b", "")] | _NOFOLLOW | getattr(os, "O_BINARY", 0), _NEW_FILE_MODE)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise _symlink_refused(target) from e
        raise
    return os.fdopen(fd, mode, **kwargs)


def _absolute(path: str | os.PathLike) -> Path:
    """``path`` made absolute with ``..`` collapsed, refusing a ``..`` that steps back out of a symlink.

    The OS reads ``link/..`` as the parent of the link's target, while ``abspath`` drops both, so a check of the
    collapsed path would vet a folder the raw path never reaches."""
    raw = Path(os.getcwd(), path)
    current = Path(raw.anchor)
    for part in raw.parts[1:]:
        if part == ".." and current.is_symlink():
            raise _symlink_refused(current)
        current = current / part
    return Path(os.path.abspath(raw))


def guard_output_dir(path: str | os.PathLike, root: str | os.PathLike) -> Path:
    """Create a run's output folder and refuse a symlink in it, or on the way to it, when it lies under ``root``.

    A run writes fixed names there (junit_output.xml, logs.json, the logs), so a symlink a cloned project brings in
    would turn a run, even a dry run, into a write anywhere the user can write. A folder outside ``root`` is the
    user's own choice and is only created. Write to the returned path: it is the one that was checked."""
    target = _absolute(path)
    if not target.is_relative_to(Path(os.path.abspath(root))):
        target.mkdir(parents=True, exist_ok=True)
        return target
    refuse_symlinks(target, root)
    target.mkdir(parents=True, exist_ok=True)
    for folder, dirs, files in os.walk(target):
        for name in (*dirs, *files):
            if os.path.islink(os.path.join(folder, name)):
                raise _symlink_refused(os.path.join(folder, name))
    return target


def contained_file(field: str, value: str | os.PathLike, root: str | os.PathLike) -> Path:
    """The file a config path ``field`` names, ``~`` expanded and made absolute, once it lies under ``root``.

    Unlike the output folder, whose file names the run picks, ``log_path`` and ``json_path`` name the file itself,
    so a project's config.yaml could aim them at any file the user can write (``~/.ssh/authorized_keys``)."""
    root_path = Path(os.path.abspath(root))
    target = _absolute(os.path.expanduser(value))
    if target == root_path or not target.is_relative_to(root_path):
        raise OpticsError(
            Code.E0501,
            f"{field} {str(value)!r} is outside the project folder {root_path}. Point it inside the project "
            f"(./execution_output/{target.name}), or leave it out to write into the run's output folder.",
        )
    return refuse_symlinks(target, root_path)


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
