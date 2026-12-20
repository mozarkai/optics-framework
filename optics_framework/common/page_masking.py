"""Web password fields masked out of a page source, for every source that reads a page."""
import hashlib
from typing import Any, Tuple

from lxml import etree  # type: ignore

# A framework that writes the typed value back to the attribute (React does for a controlled input) puts the
# password in the HTML, so every web source reads a page through masked_page. Match autocomplete="*-password"
# too so a "show password" toggle that switches type="text" still keeps the value masked.
_FILLED_PASSWORDS = (
    "//input["
    "translate(@type, 'PASWORD', 'pasword') = 'password' or "
    "contains(translate(@autocomplete, 'PASWORD', 'pasword'), 'password')"
    "][@value != '']"
)
MASKED_VALUE = "****"


def mask_passwords(tree: Any) -> bool:
    """Replace the value of each filled password field of ``tree`` with ``****``; whether there was one."""
    fields = tree.xpath(_FILLED_PASSWORDS)
    for field in fields:
        field.set("value", MASKED_VALUE)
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


def _source_key(source: str) -> bytes:
    return hashlib.blake2b(source.encode("utf-8"), digest_size=16).digest()


def cached_masked_page(cache: dict, html: str) -> Tuple[Any, str]:
    """``masked_page(html)``, reusing the previous parse when the source is unchanged.

    ``cache`` is the caller's one-entry dict; a poll that re-reads the same page pays a
    hash instead of a full parse and password-masking pass.
    """
    key = _source_key(html)
    entry = cache.get("entry")
    if entry is not None and entry[0] == key:
        return entry[1]
    value = masked_page(html)
    cache["entry"] = (key, value)
    return value


def cached_masked_appium_source(cache: dict, driver: Any, source: str) -> Tuple[Any, str]:
    """``masked_appium_source(driver, source)`` with the same one-entry reuse as ``cached_masked_page``.

    The key includes the driver's web-page state, which selects the HTML vs XML parse.
    """
    is_web_page = getattr(driver, "is_web_page", None)
    web = bool(callable(is_web_page) and is_web_page())
    is_web_ui = getattr(driver, "is_web_ui", None)
    key = (_source_key(source), web, bool(web and callable(is_web_ui) and is_web_ui()))
    entry = cache.get("entry")
    if entry is not None and entry[0] == key:
        return entry[1]
    value = masked_appium_source(driver, source)
    cache["entry"] = (key, value)
    return value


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
