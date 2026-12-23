"""Scroll, for the drivers that ask the page: Playwright and Selenium run one rule, kept in a script file."""

from pathlib import Path

_SCROLL_RULE_JS = (Path(__file__).resolve().with_name("chrome_extension") / "scroll.js").read_text(encoding="utf-8")
# Takes a direction (up, down, left or right) and returns whether anything moved; scroll.js says what it scrolls.
SCROLL_JS = f"(direction) => {{\n{_SCROLL_RULE_JS}\nreturn opticsScroll(direction);\n}}"
