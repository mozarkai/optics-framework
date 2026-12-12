"""Web password fields masked out of a page source, for every source that reads a page."""
from typing import Any, Tuple

from lxml import etree  # type: ignore

from optics_framework.common.logging_config import MASK

# A framework that writes the typed value back to the attribute (React does for a controlled input) puts the
# password in the HTML, so every web source reads a page through masked_page. Match autocomplete="*-password"
# too so a "show password" toggle that switches type="text" still keeps the value masked.
_FILLED_PASSWORDS = (
    "//input["
    "translate(@type, 'PASWORD', 'pasword') = 'password' or "
    "contains(translate(@autocomplete, 'PASWORD', 'pasword'), 'password')"
    "][@value != '']"
)


def mask_passwords(tree: Any) -> bool:
    """Replace the value of each filled password field of ``tree`` with ``****``; whether there was one."""
    fields = tree.xpath(_FILLED_PASSWORDS)
    for field in fields:
        field.set("value", MASK)
    return bool(fields)


def masked_page(html: str) -> Tuple[Any, str]:
    """``html`` parsed and as text, with the value of each filled password field replaced by ``****``."""
    parser = etree.HTMLParser(encoding="utf-8", huge_tree=True)
    tree = etree.HTML(html.encode("utf-8"), parser=parser)
    if tree is None:
        return tree, html
    masked = mask_passwords(tree)
    depth_error = any("depth" in (entry.message or "").lower() for entry in parser.error_log)
    if not masked and not depth_error:
        return tree, html
    return tree, etree.tostring(tree.getroottree(), method="html", encoding="unicode")


def masked_appium_source(driver: Any, source: str) -> Tuple[Any, str]:
    """An Appium page source parsed and as text, with each filled web password field masked.

    A browser session answers HTML. A TV app's DOM comes as XML (``tv_page_source``), and a native tree has no web field."""
    is_web_page = getattr(driver, "is_web_page", None)
    if callable(is_web_page) and is_web_page() and not driver.is_web_ui():
        tree, source = masked_page(source)
        return (tree.getroottree() if tree is not None else None), source
    tree = etree.ElementTree(etree.fromstring(source.encode("utf-8")))
    if mask_passwords(tree):
        source = etree.tostring(tree, encoding="unicode")
    return tree, source
