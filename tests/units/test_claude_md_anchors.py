"""CLAUDE.md `path:line` anchors must still point at the symbol they name.

Anchors come in three forms, all of which this test checks:
  - full:              `symbol` (`path.py:123`)
  - bare, short:        `symbol` (`:123`) - the file was named earlier
  - path-in-symbol:     `path.py:Symbol` (`:123`) - the file sits inside
                         the backticked symbol itself, not the location
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "optics_framework"
TOLERANCE = 3

_PAIR = re.compile(
    r"`(?:(?P<path2>[\w./]+\.py):)?@?(?P<symbol>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?:\([^`]*\))?`"
    r" \(`(?:(?P<path>[\w./]+\.py))?:(?P<line>\d+)`\)"
)


def _anchor_pairs():
    """Yields (md_line, symbol, explicit_path, recent_paths, line) per anchor.

    ``explicit_path`` is the file the anchor itself names - directly in
    the location (`path.py:123`) or embedded in the symbol
    (`path.py:Symbol`) - or ``None`` for a bare (`:123`) anchor.

    ``recent_paths`` is every file named by an earlier anchor anywhere in
    the document, most recently named first. A bare anchor's file isn't
    simply "the nearest one on this line" - a line can legitimately
    mention a different file in passing (e.g. the target of a method
    call) before returning to its own file in a later bullet - so the
    caller tries each recent candidate and keeps whichever one actually
    defines the symbol near the given line, rather than trusting
    position alone.
    """
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    recent: list[str] = []
    for md_line, line in enumerate(text.splitlines(), 1):
        for match in _PAIR.finditer(line):
            explicit = match["path"] or match["path2"]
            if explicit is not None:
                if explicit in recent:
                    recent.remove(explicit)
                recent.insert(0, explicit)
            yield md_line, match["symbol"], explicit, list(recent), int(match["line"])


def _resolve(path: str | None) -> pathlib.Path | None:
    if path is None:
        return None
    for candidate in (ROOT / path, PACKAGE / path):
        if candidate.is_file():
            return candidate
    matches = [p for p in PACKAGE.rglob("*.py") if p.as_posix().endswith("/" + path)]
    return matches[0] if len(matches) == 1 else None


def _defines(source_line: str, name: str) -> bool:
    n = re.escape(name)
    return bool(re.search(
        rf"^\s*(?:async\s+)?def {n}\b|^\s*class {n}\b|^\s*(?:self\.)?{n}\s*(?::[^=]*)?=",
        source_line,
    ))


def _window_defines(path: str, line: int, name: str) -> bool:
    source = _resolve(path)
    if source is None:
        return False
    lines = source.read_text(encoding="utf-8").splitlines()
    window = lines[max(line - 1 - TOLERANCE, 0): line + TOLERANCE]
    return any(_defines(src, name) for src in window)


def test_claude_md_anchors_point_at_their_symbols():
    stale = []
    for md_line, symbol, explicit_path, recent_paths, line in _anchor_pairs():
        name = symbol.split(".")[-1]
        candidates = [explicit_path] if explicit_path is not None else recent_paths

        path = next((p for p in candidates if _window_defines(p, line, name)), None)
        if path is None:
            # Nothing candidate resolves it; report the most plausible
            # file anyway so the failure message points somewhere useful.
            path = explicit_path or (recent_paths[0] if recent_paths else None)

        if path is None:
            stale.append(
                f"CLAUDE.md:{md_line} `{symbol}` -> "
                f"(no candidate file names this symbol near line {line})"
            )
            continue
        source = _resolve(path)
        if source is None:
            stale.append(f"CLAUDE.md:{md_line} `{symbol}` -> {path} (file not found)")
            continue
        if not _window_defines(path, line, name):
            lines = source.read_text(encoding="utf-8").splitlines()
            actual = [i for i, src in enumerate(lines, 1) if _defines(src, name)]
            stale.append(f"CLAUDE.md:{md_line} `{symbol}` -> {path}:{line} (defined at {actual})")

    assert not stale, "Stale CLAUDE.md anchors:\n" + "\n".join(stale)
