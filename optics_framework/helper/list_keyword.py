import sys
from typing import Optional

from optics_framework.common.expose_api import KeywordInfo, KeywordParameter, discover_keywords
from optics_framework.common.runner.keyword_register import keyword_not_found


def _column(index: int, param: KeywordParameter) -> str:
    if param.variadic:
        return f"  param_{index}...  {param.name}..."
    default = "" if param.required else f" = {param.default}"
    return f"  param_{index}  {param.name}{default}"


def describe(info: KeywordInfo) -> str:
    """One keyword as a suite writes it: its name, its params in CSV column order, then its docstring."""
    columns = [_column(i, p) for i, p in enumerate(info.parameters, 1)]
    if info.returns:
        columns.append("  store_as=<name>")
    return "\n".join([info.keyword, *columns, "", info.description])


def _format_keyword_sig(info: KeywordInfo) -> str:
    """Return a compact one-liner: keyword_name(param1, param2=default)."""
    parts = []
    for p in info.parameters:
        if p.variadic:
            parts.append(f"{p.name}...")
        elif p.required:
            parts.append(p.name)
        else:
            default = p.default if p.default is not None else ""
            # Always display the default, even when None/empty, matching describe()
            parts.append(f"{p.name}={default}" if default != "" else p.name)
    # Add store_as=<name> when the keyword returns a value, matching describe()
    keyword_name = info.keyword
    if parts:
        sig = f"{keyword_name}({', '.join(parts)})"
        if info.returns:
            sig += ", store_as=<name>"
        return sig
    return keyword_name


def main(name: Optional[str] = None) -> None:
    """Print every keyword a suite can call, or the parameters of the one named."""
    keywords = {k.keyword_slug: k for k in discover_keywords()}
    if name is None:
        # Print compact one-liner per keyword: name(param1, param2=default)
        # Filter out deprecated keywords, sort by keyword name
        kw_infos = [info for info in keywords.values() if not info.deprecated]
        kw_infos.sort(key=lambda k: k.keyword)
        print("\n".join(_format_keyword_sig(info) for info in kw_infos))
        return
    info = keywords.get("_".join(name.split()).lower())
    if info is None:
        sys.exit(keyword_not_found(name, keywords).message)
    print(describe(info))
