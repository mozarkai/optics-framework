"""CLAUDE.md `path:line` anchors must still point at the symbol they name."""
import pathlib
import re


ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "optics_framework"
TOLERANCE = 3

_SYMBOL = r"(?:[\w./]+\.py:)?@?[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\([^`]*\))?"
_ANCHOR = re.compile(
    rf"`(?P<symbol>{_SYMBOL})`\**(?: \(|, )`(?P<path>[\w./]+\.py)?:(?P<line>\d+)`"
)
_PATH = re.compile(r"[\w./]+\.py")
_BARE_LINE = re.compile(r"`:(\d+)`")


def _anchor_pairs():
    """Yield (md_line, symbol, path, line) for every line number CLAUDE.md gives.

    A `:line` without a path takes the last path written before it on the same
    line (None when there is none); a `:line` with no `symbol` before it yields
    symbol None, so it cannot drift unchecked."""
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    for md_line, line in enumerate(text.splitlines(), 1):
        anchored = set()
        for match in _ANCHOR.finditer(line):
            anchored.add(match.start("line"))
            paths = _PATH.findall(line, 0, match.start("line"))
            path = match["path"] or (paths[-1] if paths else None)
            yield md_line, match["symbol"], path, int(match["line"])
        for bare in _BARE_LINE.finditer(line):
            if bare.start(1) not in anchored:
                yield md_line, None, None, int(bare[1])


def _resolve(path: str) -> pathlib.Path | None:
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


def _points_at(source_line: str, name: str, at_call: bool) -> bool:
    return _defines(source_line, name) or (at_call and bool(re.search(rf"\b{re.escape(name)}\(", source_line)))


def test_claude_md_anchors_point_at_their_symbols():
    stale = []
    for md_line, symbol, path, line in _anchor_pairs():
        if symbol is None:
            stale.append(f"CLAUDE.md:{md_line} `:{line}` (no `symbol` before it to check)")
            continue
        if path is None:
            stale.append(f"CLAUDE.md:{md_line} `{symbol}` -> :{line} (no path before it on its line)")
            continue
        source = _resolve(path)
        if source is None:
            stale.append(f"CLAUDE.md:{md_line} `{symbol}` -> {path} (file not found)")
            continue
        lines = source.read_text(encoding="utf-8").splitlines()
        head, _, args = symbol.partition("(")
        name = head.rpartition(":")[2].lstrip("@").split(".")[-1]
        # `name(args)` with args may point at a call site (`raise OpticsError(Code.E0201, ...)`).
        at_call = bool(args.strip(")"))
        window = lines[max(line - 1 - TOLERANCE, 0): line + TOLERANCE]
        if not any(_points_at(src, name, at_call) for src in window):
            actual = [i for i, src in enumerate(lines, 1) if _points_at(src, name, at_call)]
            stale.append(f"CLAUDE.md:{md_line} `{symbol}` -> {path}:{line} (found at {actual})")
    assert not stale, "Stale CLAUDE.md anchors:\n" + "\n".join(stale)
