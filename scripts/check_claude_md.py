"""Keep CLAUDE.md a short agent map: no line anchors, and only real files."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAX_LINES = 200
PYTHON_PATH = re.compile(r"`([\w./<>-]+\.py)`")
LINE_ANCHOR = re.compile(r"`(?:[^`\s]*\.py)?:\d+(?:-\d+)?`")
PLACEHOLDER = re.compile(r"[<>*]|\.\.\.")


def findings(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    found = []
    if len(lines) > MAX_LINES:
        found.append(f"{path}: {len(lines)} lines (limit {MAX_LINES}); move detail into the code, the docs site or a skill")
    for number, line in enumerate(lines, 1):
        if LINE_ANCHOR.search(line):
            found.append(f"{path}:{number}: line-number anchor; name the symbol instead")
        for named in PYTHON_PATH.findall(line):
            if not PLACEHOLDER.search(named) and not (ROOT / named).is_file():
                found.append(f"{path}:{number}: {named} does not exist")
    return found


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, help="files to check (default: CLAUDE.md)")
    args = parser.parse_args(argv)
    problems = [problem for path in (args.paths or [ROOT / "CLAUDE.md"]) for problem in findings(path)]
    if problems:
        print("\n".join(problems), file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
