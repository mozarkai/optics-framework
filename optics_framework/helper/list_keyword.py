import re
import sys
from typing import Optional

from optics_framework.common.expose_api import KeywordInfo, KeywordParameter, discover_keywords
from optics_framework.common.runner.keyword_register import keyword_not_found

# Sphinx field lists and roles in a keyword's docstring, rendered readable for `optics list`.
_PARAM_LINE = re.compile(r"^:param\s+([A-Za-z_]\w*):\s*(.*)$")
_RETURN_LINE = re.compile(r"^:returns?:\s*(.*)$")
_RAISES_LINE = re.compile(r"^:raises?\s+([A-Za-z_][\w.]*):\s*(.*)$")
_RTYPE_LINE = re.compile(r"^:rtype:\s*(.*)$")
_ROLE = re.compile(r":(?:meth|func|class|data|mod|obj|attr|exc|const|pep):`([^`<]+)(?:<[^`>]+>)?`")


def _readable(text: str) -> str:
    """A keyword's docstring without raw Sphinx markup: field lists readable, roles plain."""
    rendered = []
    for raw in text.splitlines():
        line = raw.strip()
        param = _PARAM_LINE.match(line)
        if param:
            rendered.append(f"{param.group(1)}: {param.group(2)}".rstrip())
            continue
        if returns := _RETURN_LINE.match(line):
            rendered.append(f"Returns: {returns.group(1)}".rstrip())
            continue
        if raises := _RAISES_LINE.match(line):
            rendered.append(f"Raises {raises.group(1)}: {raises.group(2)}".rstrip())
            continue
        if rtype := _RTYPE_LINE.match(line):
            rendered.append(f"Return type: {rtype.group(1)}".rstrip())
            continue
        rendered.append(_ROLE.sub(r"\1", raw))
    return "\n".join(rendered)

# A signature wider than this is elided: the whole listing stays scannable in a narrow
# terminal, and the columns left out are one `optics list <keyword>` away.
SIGNATURE_WIDTH = 72


def _column(index: int, param: KeywordParameter) -> str:
    if param.variadic:
        return f"  param_{index}...  {param.name}..."
    default = "" if param.required else f" = {param.default}"
    return f"  param_{index}  {param.name}{default}"


def _inline(param: KeywordParameter) -> str:
    if param.variadic:
        return f"{param.name}..."
    return param.name if param.required else f"{param.name}={param.default}"


def signature(info: KeywordInfo, width: int = SIGNATURE_WIDTH) -> str:
    """One keyword on one line: its name and the columns it takes, in CSV column order.

    Keywords that take more columns than fit in ``width`` end in ``...``; the first
    column is always shown, however long it is.
    """
    params = [_inline(p) for p in info.parameters]
    whole = f"{info.keyword}({', '.join(params)})"
    if len(whole) <= width or len(params) <= 1:
        return whole
    budget = width - len(info.keyword) - len("(, ...)")
    kept: list[str] = []
    for param in params:
        if kept and sum(len(k) + 2 for k in kept) + len(param) > budget:
            break
        kept.append(param)
    return f"{info.keyword}({', '.join(kept)}, ...)"


def describe(info: KeywordInfo) -> str:
    """One keyword as a suite writes it: its name, its params in CSV column order, then its docstring."""
    columns = [_column(i, p) for i, p in enumerate(info.parameters, 1)]
    return "\n".join([info.keyword, *columns, "", _readable(info.description)])


def main(name: Optional[str] = None) -> None:
    """Print every keyword a suite can call, or the parameters of the one named."""
    keywords = {k.keyword_slug: k for k in discover_keywords()}
    if name is None:
        visible = sorted((k for k in keywords.values() if not k.deprecated), key=lambda k: k.keyword)
        print("\n".join(signature(k) for k in visible))
        return
    info = keywords.get("_".join(name.split()).lower())
    if info is None:
        sys.exit(keyword_not_found(name, keywords).message)
    print(describe(info))
