"""CLAUDE.md is the agent map: short, naming code instead of line numbers."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
CLAUDE_MD = ROOT / "CLAUDE.md"
MAX_LINES = 200
_PYTHON_PATH = re.compile(r"`([\w./<>-]+\.py)`")
_LINE_ANCHOR = re.compile(r"`[^`\s]*\.py:\d+(?:-\d+)?`")
_PLACEHOLDER = re.compile(r"[<>*]|\.\.\.")


def _lines() -> list[str]:
    return CLAUDE_MD.read_text(encoding="utf-8").splitlines()


def test_claude_md_stays_short():
    lines = _lines()
    assert len(lines) <= MAX_LINES, (
        f"CLAUDE.md has {len(lines)} lines (limit {MAX_LINES}). It loads into every "
        "agent session: move detail into the code, the docs site or a skill."
    )


def test_claude_md_names_symbols_not_line_numbers():
    anchors = [
        f"line {number}: {line.strip()}"
        for number, line in enumerate(_lines(), 1)
        if _LINE_ANCHOR.search(line)
    ]
    assert not anchors, "CLAUDE.md must not carry line-number anchors:\n" + "\n".join(anchors)


def test_claude_md_python_paths_exist():
    missing = [
        f"line {number}: {path}"
        for number, line in enumerate(_lines(), 1)
        for path in _PYTHON_PATH.findall(line)
        if not _PLACEHOLDER.search(path) and not (ROOT / path).is_file()
    ]
    assert not missing, "CLAUDE.md names files that do not exist:\n" + "\n".join(missing)
