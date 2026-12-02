import sys
from typing import TextIO
from rich.console import Console
class _StdoutReplacingUnencodable:
    @property
    def encoding(self) -> str:
        return getattr(sys.stdout, "encoding", None) or "utf-8"
    def write(self, text: str) -> int:
        if sys.stdout is None:
            return len(text)
        return sys.stdout.write(text.encode(self.encoding, "replace").decode(self.encoding))
    def flush(self) -> None:
        if sys.stdout is not None:
            sys.stdout.flush()
    def isatty(self) -> bool:
        return sys.stdout is not None and sys.stdout.isatty()
    def fileno(self) -> int:
        if sys.stdout is None:
            raise OSError("sys.stdout is not set")
        return sys.stdout.fileno()
def safe_console() -> Console:
    return Console(file=_StdoutReplacingUnencodable())  # type: ignore[arg-type]
def can_encode(console: Console, text: str) -> bool:
    try:
        text.encode(console.encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def write_safe(text: str, stream: TextIO | None = None) -> None:
    """Write plain text to ``stream`` (default ``sys.stdout``), replacing unencodable characters."""
    target = sys.stdout if stream is None else stream
    if target is None:
        return
    try:
        target.write(text)
    except UnicodeEncodeError:
        encoding = getattr(target, "encoding", None) or "ascii"
        try:
            safe = text.encode(encoding, "replace").decode(encoding)
        except LookupError:
            safe = text.encode("ascii", "replace").decode("ascii")
        target.write(safe)
