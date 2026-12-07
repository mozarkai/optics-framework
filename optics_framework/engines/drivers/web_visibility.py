"""What a web page shows, for the drivers that ask the page: one rule, which the Chrome extension loads from the same file."""

from pathlib import Path

_RULE = (Path(__file__).resolve().with_name("chrome_extension") / "visible-rects.js").read_text(encoding="utf-8")
# Per element [left, top, right, bottom] of what shows (with onScreen, the part the window shows now), or null.
VISIBLE_RECTS_JS = f"(els, onScreen) => {{\n{_RULE}\nreturn opticsVisibleRects(els, onScreen);\n}}"
VISIBLE_FLAGS_JS = f"(els, onScreen) => ({VISIBLE_RECTS_JS})(els, onScreen).map((part) => part !== null)"
# The rule itself, for a script that clips by its functions: the element lists' BOUNDS_JS.
VISIBILITY_RULE_JS = _RULE
