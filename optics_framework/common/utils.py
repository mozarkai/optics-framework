from datetime import datetime
import difflib
import hashlib
import importlib
import re
import unicodedata
import os
import json
import base64
import threading
import time
import types
import numpy as np
from enum import Enum
from datetime import timezone, timedelta
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Callable, List, Optional, Protocol, Tuple, Any, Union, get_origin, get_args
from urllib.parse import urlsplit, urlunsplit
import ipaddress
import inspect
from functools import lru_cache
from optics_framework.common.logging_config import (
    SENSITIVE_PREFIX, internal_logger, execution_logger, register_secret, holding_logs_for_secret, mask_secrets,
    mask_secret_values, register_marked_secret,
)
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.text_match import holds_words, same_label

OUTPUT_PATH_NOT_SET_MSG = "output_dir is required. Pass it from the session's execution_output_path."


class LazyModule:
    """A module imported on first attribute access, so a command that never uses it does not pay for the import."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._module: Any = None

    def __getattr__(self, attribute: str) -> Any:
        if self._module is None:
            self._module = importlib.import_module(self._name)
        return getattr(self._module, attribute)


# OpenCV costs more than a tenth of a second to import, and the CLI imports this module for every command.
cv2 = LazyModule("cv2")
TEXT_ONLY_PREFIX = "text_only:"
XPATH_PREFIX = "xpath="
ID_PREFIX = "id:"
TERMINAL_LOCATOR_PREFIXES = ("field=", "label=", "pos=", "region=", "value=", "key=")
# A web field's innerText is empty; what it shows is its value.
TEXT_OR_VALUE_JS = "el => ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName) ? el.value : el.innerText"
# The Chrome extension can load only files of its own folder, so the one rule for what a page shows is there.
# Per element it gives [left, top, right, bottom] of what shows, or null; onScreen also clips to the viewport and to overflow ancestors.
@dataclass(frozen=True)
class VarRef:
    """One ``${name}`` in a text; ``escaped`` means it was written ``$${name}``, a literal."""
    start: int
    end: int
    name: str
    escaped: bool


def var_refs(text: str) -> Iterator[VarRef]:
    """The ``${name}`` references in ``text`` in one pass; nothing after an unclosed ``${`` can match."""
    pos = 0
    while (start := text.find("${", pos)) != -1:
        close = text.find("}", start + 2)
        if close == -1:
            return
        if close == start + 2:
            pos = start + 1
            continue
        yield VarRef(start, close + 1, text[start + 2:close], start > pos and text[start - 1] == "$")
        pos = close + 1


def substitute_vars(text: str, value: Callable[[VarRef], str], *, unescape: bool = False) -> str:
    """Replace each ``${name}`` in ``text`` with ``value(ref)``. An escaped ``$${name}`` reaches ``value`` too, with its
    ``$`` kept, unless ``unescape`` writes it as the literal ``${name}``."""
    parts, pos = [], 0
    for ref in var_refs(text):
        if unescape and ref.escaped:
            parts += (text[pos:ref.start - 1], text[ref.start:ref.end])
        else:
            parts += (text[pos:ref.start], value(ref))
        pos = ref.end
    parts.append(text[pos:])
    return "".join(parts)


def whole_var_name(param: Any) -> str | None:
    """The name in a param that is exactly one ``${name}``; ``${a} ${b}`` is not one."""
    if not isinstance(param, str):
        return None
    text = param.strip()
    ref = next(var_refs(text), None)
    return ref.name.strip() if ref and ref.start == 0 and ref.end == len(text) else None


STORE_AS = "store_as"
STORE_AS_PATTERN = re.compile(r"^\s*store_as\s*=\s*(.*)$", re.DOTALL)


def raw_param_indices(method: Any) -> set[int]:
    return set(getattr(method, "_raw_param_indices", ()))


_RECEIVER = object()


def _stops_unwrap(function: Any) -> bool:
    return hasattr(function, "__signature__") or isinstance(function, types.MethodType)


@lru_cache(maxsize=1024)
def _function_signature(function: types.FunctionType, bound: bool) -> Optional[inspect.Signature]:
    return _read_signature(types.MethodType(function, _RECEIVER) if bound else function)


def _read_signature(method: Callable) -> Optional[inspect.Signature]:
    try:
        return inspect.signature(method)
    except (TypeError, ValueError):
        return None


def cached_signature(method: Callable) -> Optional[inspect.Signature]:
    """``inspect.signature(method)``, remembered per plain function and whether it is bound.

    One step asks for the same keyword's signature several times, and each read walks every wrapper.
    The cache key is never the bound method or its wrapper: they hold the instance, so the cache would keep
    a whole session alive. Builtins, partials and other callables are read uncached.
    """
    try:
        target = inspect.unwrap(method, stop=_stops_unwrap)
    except ValueError:
        return None
    if isinstance(target, types.MethodType) and isinstance(target.__func__, types.FunctionType):
        return _function_signature(target.__func__, True)
    if isinstance(target, types.FunctionType):
        return _function_signature(target, False)
    return _read_signature(method)


class ElementStore(Protocol):
    """What the ``${name}`` helpers need from a project's elements; ``models.ElementData`` gives it."""
    secrets: set[str]

    def get_element(self, name: str) -> list[str] | None: ...

    def store(self, name: str, value: str) -> None: ...


def _inline_targets(method: Any, params: list) -> set[int]:
    if getattr(method, "_substitutes_own_vars", False):
        return set()
    raw = raw_param_indices(method)
    signature = cached_signature(method) if raw else None
    names = list(signature.parameters) if signature else []
    # As step_arguments binds them: name=value is the param it names, and the others fill the positional params in order.
    slots, position = [], 0
    for param in params:
        key = param.split("=", 1)[0].strip() if isinstance(param, str) else None
        if key in names:
            slots.append(names.index(key))
        else:
            slots.append(position)
            position += 1
    return {i for i, p in enumerate(params) if isinstance(p, str) and "${" in p and slots[i] not in raw}


def substitute_inline(method: Any, params: list, elements: ElementStore) -> list:
    """A whole-param ${name} is left for the fallback expansion; an unknown name fails the step."""
    def substitute(param: str) -> str:
        def value(ref: VarRef) -> str:
            written = f"${{{ref.name}}}"
            if ref.escaped:
                return written
            values = elements.get_element(ref.name.strip())
            if not values:
                raise OpticsError(Code.E0403, message=f"Variable '{written}' in '{param}' is not defined.")
            return str(values[0])
        return substitute_vars(param, value)

    targets = _inline_targets(method, params)
    return [substitute(p) if i in targets and whole_var_name(p) is None else p for i, p in enumerate(params)]


def with_known_values(elements: ElementStore, values: list[str]) -> list[str]:
    """``values`` with each ``${name}`` that ``elements`` holds replaced as the runner does; any other ``${...}`` stays as written."""
    def known(ref: VarRef) -> str:
        held = elements.get_element(ref.name.strip())
        return str(held[0]) if held else f"${{{ref.name}}}"
    found: list[str] = []
    for value in values:
        name = whole_var_name(value)
        held = elements.get_element(name) if name else None
        found.extend(held or [substitute_vars(value, known, unescape=True)])
    return found


def unescape_vars(method: Any, params: list) -> list:
    targets = _inline_targets(method, params)
    return [p.replace("$${", "${") if i in targets else p for i, p in enumerate(params)]


def split_store_as(params: list) -> tuple[list, str | None]:
    rest, name = [], None
    for param in params:
        match = STORE_AS_PATTERN.match(param) if isinstance(param, str) else None
        if match:
            name = whole_var_name(match.group(1)) or match.group(1).strip()
        else:
            rest.append(param)
    return rest, name


def store_name(written: str) -> str:
    """The name ``store_as`` keeps a value under, written bare or as ``${name}``."""
    name = whole_var_name(written) or written.strip()
    require_store_name(name)
    return name


def require_store_name(name: str) -> None:
    if not name:
        raise OpticsError(Code.E0403, message="store_as needs a name, e.g. store_as=balance.")


def nothing_to_store(name: str) -> OpticsError:
    """The error of a ``store_as`` on a keyword with no value, raised by a run and by a dry run alike."""
    return OpticsError(Code.E0403, message=f"Cannot store '{name}': the keyword returned no value.")


def store_result(elements: ElementStore, name: str, result: Any) -> str:
    require_store_name(name)
    if result is None:
        raise nothing_to_store(name)
    value = json.dumps(result) if isinstance(result, (dict, list)) else str(result)
    register_secret(elements.secrets, name, value)
    elements.store(name, value)
    return value


def call_and_store(elements: ElementStore, method: Callable, args: list, kwargs: dict, store_as: str | None) -> tuple[Any, dict[str, str]]:
    """Returns the keyword's result and, masked for reports, what store_as kept."""
    with holding_logs_for_secret(store_as):
        returned = method(*args, **kwargs)
        if store_as is None:
            return returned, {}
        return returned, {store_as: mask_secrets(store_result(elements, store_as, returned))}


# (start x, start y, end x, end y) as fractions of the screen; "down" brings later content into view.
SCROLL_FRACTIONS: dict[str, tuple[float, float, float, float]] = {
    "down": (0.5, 0.8, 0.5, 0.2),
    "up": (0.5, 0.2, 0.5, 0.8),
    "right": (0.8, 0.5, 0.2, 0.5),
    "left": (0.2, 0.5, 0.8, 0.5),
}


class SpecialKey(Enum):
    # Basic keys (supported by both BLE and Appium)
    ENTER = 'enter'
    TAB = 'tab'
    BACKSPACE = 'backspace'
    SPACE = 'space'
    ESCAPE = 'escape'

    # Arrow keys (BLE only)
    LEFT = 'left'
    RIGHT = 'right'
    UP = 'up'
    DOWN = 'down'

    # Navigation keys (BLE only)
    INSERT = 'insert'
    DELETE = 'delete'
    HOME = 'home'  # Supported by both BLE and Appium
    END = 'end'
    PAGE_UP = 'pageup'
    PAGE_DOWN = 'pagedown'

    # Function keys (BLE only)
    F1 = 'f1'
    F2 = 'f2'
    F3 = 'f3'
    F4 = 'f4'
    F5 = 'f5'
    F6 = 'f6'
    F7 = 'f7'
    F8 = 'f8'
    F9 = 'f9'
    F10 = 'f10'
    F11 = 'f11'
    F12 = 'f12'

    # System keys (BLE only)
    PRINT_SCREEN = 'printscreen'
    SCROLL_LOCK = 'scrolllock'
    PAUSE = 'pause'

    # Numpad keys (BLE only)
    NUM_LOCK = 'numlock'
    NUM_PAD_0 = 'numpad0'
    NUM_PAD_1 = 'numpad1'
    NUM_PAD_2 = 'numpad2'
    NUM_PAD_3 = 'numpad3'
    NUM_PAD_4 = 'numpad4'
    NUM_PAD_5 = 'numpad5'
    NUM_PAD_6 = 'numpad6'
    NUM_PAD_7 = 'numpad7'
    NUM_PAD_8 = 'numpad8'
    NUM_PAD_9 = 'numpad9'
    NUM_PAD_PLUS = 'numpadplus'
    NUM_PAD_MINUS = 'numpadminus'
    NUM_PAD_MULTIPLY = 'numpadmultiply'
    NUM_PAD_DIVIDE = 'numpaddivide'
    NUM_PAD_ENTER = 'numpadenter'
    NUM_PAD_DECIMAL = 'numpaddecimal'
    NUM_PAD_COMMA = 'numpadcomma'
    NUM_PAD_PERIOD = 'numpadperiod'
    NUM_PAD_EQUAL = 'numpadequal'

    # Mobile/System specific keys (Appium; BLE sends back and volume as media keys)
    BACK = 'back'
    MENU = 'menu'
    VOLUME_UP = 'volumeup'
    VOLUME_DOWN = 'volumedown'
    POWER = 'power'
    CAMERA = 'camera'
    SEARCH = 'search'


# Placeholder used when unescaping so that \\\\ is processed before \\n/\\r/\\t.
_UNESCAPE_PLACEHOLDER = "\x00"


def unescape_csv_value(s: str) -> str:
    """
    Interpret backslash escape sequences in CSV-originated strings (e.g. element IDs,
    locators, XPaths) so newlines and other characters can be represented in one line.
    Inverse of escape_csv_value: for CSV-escaped str s, escape_csv_value(unescape_csv_value(s)) == s.

    \\\\ must be processed first, not last. Processing \\\\ last would incorrectly
    turn \\\\n into newline (because \\n would match first); the correct behavior
    is backslash followed by the letter n. Order of operations:
    1. Replace \\\\ with a placeholder.
    2. Replace \\n, \\r, \\t with newline, carriage return, tab.
    3. Replace the placeholder with a single backslash.
    """
    if not isinstance(s, str):
        raise TypeError(f"unescape_csv_value expects str, got {type(s).__name__}")
    if not s:
        return s
    s = s.replace("\\\\", _UNESCAPE_PLACEHOLDER)
    s = s.replace("\\n", "\n").replace("\\r", "\r").replace("\\t", "\t")
    s = s.replace(_UNESCAPE_PLACEHOLDER, "\\")
    return s


def escape_csv_value(s: str) -> str:
    """
    Convert a string to one-line, CSV-friendly form for output (e.g. XPaths from
    get_interactive_elements). Inverse of unescape_csv_value: for any str s,
    unescape_csv_value(escape_csv_value(s)) == s.

    Order of operations (backslash first so sequences are not double-escaped):
    1. Replace \\ with \\\\. 2. Replace newline with \\n, \\r with \\r, \\t with \\t.
    """
    if not isinstance(s, str):
        raise TypeError(f"escape_csv_value expects str, got {type(s).__name__}")
    return s.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def xpath_literal(text: str) -> str:
    if '"' not in text:
        return f'"{text}"'
    if "'" not in text:
        return f"'{text}'"
    return "concat(" + ", '\"', ".join(f'"{p}"' for p in text.split('"')) + ")"


def dom_text_xpath(text: str) -> str:
    """The innermost HTML elements whose visible text, label, title or alt text is ``text``, spaces collapsed."""
    literal = xpath_literal(" ".join(text.split()))
    named = f"normalize-space()={literal} or @aria-label={literal} or @title={literal} or @alt={literal}"
    return f"//*[{named}][not(.//*[{named}])]"


def determine_element_type(element):
    element = element.strip()
    el = element.lower()

    if el.startswith((TEXT_ONLY_PREFIX, "text=")):
        return "Text"
    if el.startswith(ID_PREFIX):
        return "XPath"
    if el.endswith((".jpg", ".jpeg", ".png", ".bmp")):
        return "Image"
    if el.startswith("css="):
        return "CSS"
    if el.startswith(XPATH_PREFIX) or element.startswith(("/", "//", "(")):
        return "XPath"
    if el.startswith(("android.", "xcui")):
        return "Class"

    # Per CSS spec, a valid #id must start with a letter, underscore, or hyphen after #.
    # Strings that begin with a digit after # are not valid CSS selectors and fall through to Text. E.g. #91
    _css_tags = {"input", "button", "div", "span", "a", "img", "select", "textarea",
                 "form", "label", "p", "h1", "h2", "h3", "h4", "h5", "h6"}
    is_css_id  = element.startswith("#") and len(element) > 1 and (element[1].isalpha() or element[1] in "_-")
    is_css_tag = any(el.startswith(tag + c) for tag in _css_tags for c in ("[", "#", "."))
    if ("[" in element and "]" in element) or element.startswith(".") or is_css_id or is_css_tag:
        return "CSS"

    return "Text"


_NATIVE_CLASS = re.compile(r"\bandroidx?(?:\.[a-z0-9_]+)+\.[A-Z]|XCUIElementType")
_NATIVE_ATTRIBUTE = re.compile(
    r"@(?:resource-id|content-desc|text|package|bounds"
    r"|clickable|long-clickable|checkable|focusable|focused|scrollable"
    r"|displayed|enabled|password|hint|visible|accessible|label|traits|placeholderValue|hittable)(?![\w.-])"
)
_STRING_LITERAL = re.compile(r"'[^']*'|\"[^\"]*\"")
_DOM_TAGS = frozenset({
    "a", "abbr", "article", "aside", "audio", "b", "body", "button", "canvas", "circle", "code", "dd",
    "details", "dialog", "div", "dl", "dt", "em", "fieldset", "figure", "footer", "form", "g",
    "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "html", "i", "iframe", "img", "input", "label",
    "legend", "li", "main", "nav", "ol", "optgroup", "option", "p", "path", "picture", "pre", "rect",
    "section", "select", "small", "source", "span", "strong", "summary", "svg", "table", "tbody", "td",
    "textarea", "tfoot", "th", "thead", "tr", "u", "ul", "use", "video",
})
_XPATH_PREDICATE = re.compile(r"\[[^\[\]]*\]")
_XPATH_TOKEN = re.compile(r"[@$][\w.:-]+|[\w.-]+|::|\S")
_XPATH_NAME = re.compile(r"[A-Za-z_][\w.-]*")


def _name_tests(branch: str) -> set[str]:
    tokens = _XPATH_TOKEN.findall(branch)
    return {t for t, after in zip(tokens, tokens[1:] + [""]) if after not in ("::", "(") and _XPATH_NAME.fullmatch(t)}


def is_native_xpath(xpath: str) -> bool:
    """Whether ``xpath`` names an Android or iOS class or attribute outside its string literals."""
    if _NATIVE_CLASS.search(xpath):
        return True
    outside_literals = _STRING_LITERAL.sub("", xpath)
    return _NATIVE_ATTRIBUTE.search(outside_literals) is not None


def is_dom_only_xpath(xpath: str) -> bool:
    """Whether every branch of ``xpath`` names an HTML element, so only a web page's DOM can match it."""
    if is_native_xpath(xpath):
        return False
    spine = _STRING_LITERAL.sub("''", xpath[len(XPATH_PREFIX):] if xpath.lower().startswith(XPATH_PREFIX) else xpath)
    while (stripped := _XPATH_PREDICATE.sub("", spine)) != spine:
        spine = stripped
    return all(_DOM_TAGS & _name_tests(branch) for branch in spine.split("|"))


def _union_branches(xpath: str) -> list[str]:
    """The top-level ``|`` branches of ``xpath``, leaving those inside literals, predicates and calls."""
    branches, depth, quote, start = [], 0, "", 0
    for i, char in enumerate(xpath):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        elif char == "|" and depth == 0:
            branches.append(xpath[start:i])
            start = i + 1
    return [*branches, xpath[start:]]


def web_xpath(xpath: str) -> str | None:
    """The branches of ``xpath`` a web page's DOM can answer, or ``None`` when every branch is native."""
    web = [branch.strip() for branch in _union_branches(xpath) if not is_native_xpath(branch)]
    return " | ".join(web) or None


def xpath_problem(xpath: str) -> Optional[str]:
    """Why ``xpath`` is not valid XPath 1.0, or None when it is."""
    from lxml import etree

    xpath = xpath.strip()
    if xpath.lower().startswith(XPATH_PREFIX):
        xpath = xpath[len(XPATH_PREFIX):]
    try:
        etree.XPath(xpath)
    except etree.XPathSyntaxError as e:
        return str(e)
    return None


def resolve_locator(element: str) -> str:
    """``element``, with an ``id:`` locator written as the XPath that finds that id on the web, Android, iOS and desktop."""
    step = frame_step(element)
    if step:
        inner = resolve_locator(step[1])
        return element if inner == step[1] else f"{FRAME_PREFIX}{step[0]} >> {inner}"
    stripped = element.strip()
    if not stripped.lower().startswith(ID_PREFIX):
        return element
    element_id = stripped[len(ID_PREFIX):].strip()
    if not element_id:
        raise OpticsError(Code.E0205, message=f"'{element}' names no id; write it as id:<id>.")
    value = xpath_literal(element_id)
    return (
        f"//*[@id={value}]"
        f" | //*[@resource-id={value} or substring-after(@resource-id, ':id/')={value}]"
        f" | //*[starts-with(name(), 'XCUIElementType') and @name={value}]"
    )


def parse_text_only_prefix(element: str) -> Tuple[str, bool]:
    """Return (stripped_element, use_text_detection_only)."""
    if element.lower().startswith(TEXT_ONLY_PREFIX):
        return (element[len(TEXT_ONLY_PREFIX) :].lstrip(), True)
    return (element, False)


def is_terminal_locator(element: str) -> bool:
    """True when ``element`` uses a structured 3270 locator prefix."""
    return element.strip().lower().startswith(TERMINAL_LOCATOR_PREFIXES)


def to_bool(value: Any, default: bool = False) -> bool:
    """Coerce a flag that may cross the keyword boundary as a string to a bool.

    Recognizes true/1/yes/on case-insensitively; ``None`` yields ``default``. Needed
    because ``"false"`` is otherwise a truthy non-empty string.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def redact_url(url: str) -> str:
    """``url`` cut to scheme and host for logs, since credentials can ride in the userinfo, path or query."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparsable url>"
    return f"{parts.scheme}://{parts.hostname}"


def get_timestamp():
    try:
        current_utc_time = datetime.now(timezone.utc)
        desired_timezone = timezone(timedelta(hours=5, minutes=30))
        current_time_in_desired_timezone = current_utc_time.astimezone(desired_timezone)
        formatted_time = current_time_in_desired_timezone.strftime("%Y-%m-%dT%H:%M:%S.%f%z")
        return formatted_time[:-2] + ":" + formatted_time[-2:]
    except Exception as e:
        internal_logger.error('Unable to get current time', exc_info=e)
        return None

def encode_numpy_to_png_bytes(image: np.ndarray) -> bytes:
    """Encodes a NumPy image (OpenCV BGR format) to raw PNG bytes; raises ``ValueError`` if ``image`` is not a valid, non-empty array."""
    if image is None or not isinstance(image, np.ndarray):
        raise ValueError("Input image must be a valid NumPy array")

    if image.size == 0 or image.shape[0] == 0 or image.shape[1] == 0:
        raise ValueError("Input image is empty or has invalid dimensions")

    _, buffer = cv2.imencode('.png', image)
    return buffer.tobytes()


def encode_numpy_to_base64(image: np.ndarray) -> str:
    """Encodes a NumPy image (OpenCV BGR format) to a base64 string."""
    return base64.b64encode(encode_numpy_to_png_bytes(image)).decode('utf-8')


# Screenshot-bytes retry: backends whose driver exposes a base64-encoded screenshot
# (Appium, Selenium) share this fetch-and-decode-with-retry helper.
BASE64_SCREENSHOT_RETRY_ATTEMPTS = 2
# Delay between retries; a busy remote hub/grid node occasionally returns a
# truncated base64 payload, and an immediate retry tends to hit the same failure.
BASE64_SCREENSHOT_RETRY_BACKOFF_S = 0.5


def capture_base64_screenshot_bytes(get_base64: Callable[[], str], backend_name: str) -> bytes:
    """Fetch a base64-encoded screenshot via ``get_base64`` and decode it to PNG bytes,
    retrying on transient driver/decode failures.

    ``backend_name`` is used in log and error messages; raises ``RuntimeError`` if every attempt fails.
    """
    import binascii
    from selenium.common.exceptions import WebDriverException  # local: optional runtime dep

    last_exc: Optional[Exception] = None
    for attempt in range(BASE64_SCREENSHOT_RETRY_ATTEMPTS):
        try:
            return base64.b64decode(get_base64())
        except (WebDriverException, binascii.Error) as e:
            last_exc = e
            internal_logger.warning(
                "%s native screenshot bytes attempt %d/%d failed: %s",
                backend_name, attempt + 1, BASE64_SCREENSHOT_RETRY_ATTEMPTS, e,
            )
            if attempt < BASE64_SCREENSHOT_RETRY_ATTEMPTS - 1:
                time.sleep(BASE64_SCREENSHOT_RETRY_BACKOFF_S)
    raise RuntimeError(f"Error capturing {backend_name} screenshot bytes: {last_exc}") from last_exc


def compute_hash(xml_string):
    """Computes the SHA-256 hash of the XML string."""
    return hashlib.sha256(xml_string.encode('utf-8')).hexdigest()

def warn_if_ambiguous(element: str, count: int, index: int) -> None:
    if count > 1:
        execution_logger.warning(
            f"'{element}' matches {count} elements; using the one at index {index}. "
            "Pass index= or a more specific locator to pick another."
        )


def compare_text(given_text, target_text, strict: bool = False):
    """Whether ``given_text`` shows ``target_text``: the same text ignoring case, else, unless ``strict``,
    the same label once normalized or its words whole and side by side."""
    given, target = given_text.strip().lower(), target_text.strip().lower()
    if not given or not target:
        return False
    if given == target:
        return True
    return not strict and (same_label(given_text, target_text) or holds_words(given_text, target_text))


_stamp_lock = threading.Lock()
_last_stamp: datetime = datetime.min


def capture_time_stamp() -> str:
    """Local wall-clock time to the microsecond, or one microsecond past the last stamp if the clock has not passed it.

    Compares the wall time the name shows, so names keep capture order across a coarse tick, a clock step back or a DST fall-back.
    """
    global _last_stamp
    with _stamp_lock:
        _last_stamp = max(datetime.now(), _last_stamp + timedelta(microseconds=1))
        return _last_stamp.strftime('%Y-%m-%dT%H-%M-%S-%f')


# A capture file is ``{stamp}-{label}.{extension}``. The stamp is ``capture_time_stamp`` (the report reads the same
# 26 bytes), and the longest extension written this way is html. The jpg and the page source share one label, so the
# budget is the one that still fits the longer name. 255 bytes is one file name.
_CAPTURE_STAMP_BYTES = len("2000-01-01T00-00-00-000000")
_LONGEST_CAPTURE_EXTENSION = "html"
_FILE_NAME_MAX_BYTES = 255
_LABEL_MAX_BYTES = (
    _FILE_NAME_MAX_BYTES - _CAPTURE_STAMP_BYTES - len("-") - len(".") - len(_LONGEST_CAPTURE_EXTENSION)
)
_LABEL_HASH_CHARS = 8
# A device name after the case name gets at most this much, so the case name ahead of it has a budget that does not
# depend on the device: a repeat report does not know the device and looks for ``{case}_*``.
_SUFFIX_MAX_BYTES = 64
_HEAD_MAX_BYTES = _LABEL_MAX_BYTES - len("_") - _SUFFIX_MAX_BYTES


def _kept_in_label(ch: str) -> bool:
    # Marks (category M) too: a Devanagari vowel sign is no letter, and without it दिन and दान both read दन.
    return unicodedata.category(ch)[0] in "LMN" or ch == "_" or ch.isspace()


def _label_text(name: str) -> str:
    return "".join(ch for ch in name if _kept_in_label(ch))


def _shortened(label: str, budget: int) -> str:
    encoded = label.encode("utf-8")
    if len(encoded) <= budget:
        return label
    digest = hashlib.sha1(encoded, usedforsecurity=False).hexdigest()[:_LABEL_HASH_CHARS]
    start = encoded[: budget - _LABEL_HASH_CHARS - 1].decode("utf-8", errors="ignore")
    return f"{start}_{digest}"


def capture_file_label(name: str, suffix: str = "") -> str:
    """``name``, then ``_`` and ``suffix`` if given, as the label part of a capture's file name: its letters, marks and
    digits in any script, ``_`` and spaces.

    The runner writes failure captures under this label and the pool report finds them by it, so a test case named
    ``登录失败``, ``नमस्ते`` or ``Café`` keeps its name instead of sharing ``failure_`` with every other such case. A label
    whose ``{stamp}-{label}.{extension}`` would pass 255 bytes keeps its start and ends with ``_`` and a hash of the
    whole label, so the file can be written and two long names that start alike still get files of their own. A label
    that still fits, including an ASCII one, is kept as written. With a ``suffix`` (the device) that makes it too long,
    ``name`` and ``suffix`` are shortened each on its own, so the label starts with one of ``capture_label_heads(name)``.
    """
    whole = _label_text("_".join(filter(None, (name, suffix))))
    if not suffix or len(whole.encode("utf-8")) <= _LABEL_MAX_BYTES:
        return _shortened(whole, _LABEL_MAX_BYTES)
    return f"{_shortened(_label_text(name), _HEAD_MAX_BYTES)}_{_shortened(_label_text(suffix), _SUFFIX_MAX_BYTES)}"


def capture_label_heads(name: str) -> list[str]:
    """What ``capture_file_label(name, suffix)`` can start with before its ``_{suffix}``, for a reader that does not know the suffix."""
    label = _label_text(name)
    return list(dict.fromkeys((label, _shortened(label, _HEAD_MAX_BYTES))))


def _capture_file_path(name: str, output_dir: str, extension: str, time_stamp=None) -> str:
    name = capture_file_label(name)
    if time_stamp is None:
        time_stamp = capture_time_stamp()
    file_stamp = str(time_stamp).replace(":", "-")
    return os.path.join(output_dir, f"{file_stamp}-{name}.{extension}")


def is_html_source(page_source: str) -> bool:
    return page_source.lstrip().lower().startswith(("<html", "<!doctype"))


def save_page_source_file(page_source: str, name: str, output_dir: str, time_stamp=None) -> None:
    """Save a page source to its own file, named like ``save_screenshot`` names an image."""
    extension = "html" if is_html_source(page_source) else "xml"
    with open(_capture_file_path(name, output_dir, extension, time_stamp), "w", encoding="utf-8") as f:
        f.write(page_source)


def save_screenshot(img, name, output_dir, time_stamp=None) -> Optional[str]:
    """Save the screenshot with a timestamp and keyword in the filename, and return its path; None when nothing was written."""
    if img is None:
        internal_logger.debug("Image is empty. Cannot save screenshot.")
        raise ValueError("Image is empty. Cannot save screenshot.")
    if output_dir is None:
        internal_logger.info(OUTPUT_PATH_NOT_SET_MSG)
        return
    screenshot_file_path = _capture_file_path(name, output_dir, "jpg", time_stamp)
    try:
        if cv2.imwrite(screenshot_file_path, img):
            internal_logger.debug(f"Screenshot saved to :{screenshot_file_path}")
            return screenshot_file_path
    except Exception as e:
        internal_logger.debug(f"Error writing screenshot to file : {e}")
    return None


def save_capture_image(img, name: str, output_dir: Optional[str]) -> Optional[str]:
    """Write ``img`` as ``<name>.png`` in ``output_dir`` and return that file name; None when captures are off or the write fails."""
    if img is None or output_dir is None:
        return None
    filename = f"{name}.png"
    try:
        return filename if cv2.imwrite(os.path.join(output_dir, filename), img) else None
    except Exception as e:  # noqa: BLE001 - evidence is best effort
        internal_logger.debug(f"Could not write {filename}: {e}")
        return None


def save_capture_text(text: str, name: str, output_dir: Optional[str]) -> Optional[str]:
    """Write ``text`` as ``<name>.xml`` in ``output_dir`` and return that file name; None when captures are off or the write fails."""
    if output_dir is None:
        return None
    filename = f"{name}.xml"
    try:
        with open(os.path.join(output_dir, filename), "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        internal_logger.debug(f"Could not write {filename}: {e}")
        return None
    return filename


def annotate(screenshot, bboxes):
    # Iterate over each bounding box and annotate it on the image
    for bbox in bboxes:
        if bbox is None or len(bbox) != 2:
            internal_logger.debug(f"Invalid bounding box: {bbox}")
            continue

        top_left, bottom_right = bbox
        if top_left is None or bottom_right is None:
            internal_logger.debug(f"Invalid coordinates in bounding box: {bbox}")
            continue

        # Draw a rectangle around the bounding box
        cv2.rectangle(screenshot, tuple(top_left), tuple(
            bottom_right), color=(0, 255, 0), thickness=3)
        internal_logger.debug(f"Bounding box {top_left} to {bottom_right} annotated.")
    return screenshot

def is_black_screen(image):
    gray_image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    average_colour = np.mean(gray_image)
    black_threshold = 1
    return average_colour < black_threshold

# Genuine interactivity signals. NOTE: "enabled" is deliberately excluded —
# virtually every Android node carries enabled="true" (including pure layout
# wrappers), so treating it as "interesting" would defeat condensation. It
# remains a *shown* flag below when a node is kept for another reason.
_PS_INTERACTIVE_FLAGS = ("clickable", "long-clickable", "scrollable", "checkable", "editable")
_PS_SHOWN_FLAGS = ("clickable", "scrollable", "long-clickable", "checked", "selected",
                   "focused", "enabled")

# Text-bearing attribute names across platforms (Android, iOS, web).
_TEXT_ATTRS = ("text", "content-desc", "name", "label", "value", "title", "alt")
_ID_ATTRS = ("resource-id", "id", "accessibility-id")
_RECT_ATTRS = ("x", "y", "width", "height")  # iOS-style separate attributes


def _class_name(el) -> str:
    """Full class or tag, as an XPath over the page source names it."""
    return str(el.tag) or el.get("class") or "node"


def _is_interesting(el) -> bool:
    """Return True for nodes that carry user-visible text or are interactive.

    Platform-agnostic: checks common text and interactivity attributes across
    Android (Appium), iOS (XCUITest), and web (Selenium/Playwright) hierarchies.
    """
    # Has meaningful text?
    for attr in _TEXT_ATTRS:
        if (el.get(attr) or "").strip():
            return True
    # Is interactive?
    if any(el.get(flag) == "true" for flag in _PS_INTERACTIVE_FLAGS):
        return True
    # Platform-specific class heuristics for editable / password fields.
    cls = el.get("class") or el.tag or ""
    if cls.endswith(("EditText", "TextField", "SecureTextField")):
        return True
    if el.get("password") == "true":
        return True
    return False


def _descriptor_text(el) -> Optional[str]:
    """First non-empty text-bearing attribute as ``attr="value"`` (one is enough)."""
    for attr in _TEXT_ATTRS:
        val = " ".join((el.get(attr) or "").split())
        if val:
            return f'{attr}="{val}"'
    return None


def _descriptor_id(el) -> Optional[str]:
    """First non-empty id attribute as ``attr="value"``."""
    for attr in _ID_ATTRS:
        rid = el.get(attr) or ""
        if rid:
            return f'{attr}="{rid}"'
    return None


def _descriptor_bounds(el) -> Optional[str]:
    """Android ``bounds`` or, failing that, the iOS/web ``x y width height`` attributes."""
    bounds = el.get("bounds")
    if bounds:
        return f'bounds="{bounds}"'
    if el.get("x") is not None and el.get("y") is not None:
        return " ".join(f'{attr}="{el.get(attr)}"' for attr in _RECT_ATTRS if el.get(attr) is not None)
    return None


def _descriptor(el) -> str:
    """One-line human-readable description of a UI node (platform-agnostic)."""
    hint = " ".join((el.get("hint") or "").split())
    parts = [
        _class_name(el),
        _descriptor_text(el),
        _descriptor_id(el),
        _descriptor_bounds(el),
        *(flag for flag in _PS_SHOWN_FLAGS if el.get(flag) == "true"),
        f'hint="{hint}"' if hint else None,
    ]
    return " ".join(p for p in parts if p)


def _walk(el, depth: int, lines: List[str]) -> None:
    # lxml represents comments / processing instructions with a callable .tag
    # (not a str). Skip them — otherwise the attribute checks below raise
    # AttributeError, which would break the documented graceful-degradation.
    if not isinstance(el.tag, str):
        return
    kept = _is_interesting(el)
    if kept:
        lines.append("  " * min(depth, 12) + _descriptor(el))
    next_depth = depth + 1 if kept else depth
    for child in el:
        _walk(child, next_depth, lines)


def strip_page_source(page_source: str, max_chars: int = 12000) -> str:
    """Condense a UI-hierarchy XML dump into a compact, LLM-friendly outline.

    Keeps only signal-bearing nodes — those with visible text, a description, or
    that are interactive — and a minimal attribute set per node. Kept nodes are
    indented to preserve hierarchy. Pure layout wrappers are dropped.

    Works across platforms: Android (Appium UIAutomator2), iOS (XCUITest), and
    web (Selenium/Playwright) page sources all use XML-like hierarchies with
    different attribute names; the helper functions check common attributes from
    each platform.

    Returns ``""`` if empty or unparseable, and truncates to ``max_chars`` to
    bound prompt size.

    .. note::
       For structured element extraction with bounding boxes and XPaths, prefer
       the element-source ``get_interactive_elements()`` API instead. This
       function is a lightweight text-only summary for LLM prompt injection.
    """
    if not page_source:
        return ""
    try:
        from lxml import etree  # type: ignore[import-untyped]
        root = etree.fromstring(page_source.encode("utf-8"))
    except Exception:  # noqa: BLE001 - any malformed source degrades to "no page source"
        return ""

    lines: List[str] = []
    _walk(root, 0, lines)
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars] + "\n… (truncated)"
    return out


def save_page_source(tree, time_stamp, output_dir):
    """Save page source to XML log file."""
    if output_dir is None:
        internal_logger.info(OUTPUT_PATH_NOT_SET_MSG)
        return
    page_source_file_path = os.path.join(output_dir, "page_sources_log.xml")

    # Remove any XML declaration
    cleaned_tree = re.sub(r'<\?xml[^>]+\?>', '', tree, flags=re.IGNORECASE).strip()

    # Wrap in <entry> tag
    entry_block = f'\n  <entry timestamp="{time_stamp}">\n{cleaned_tree}\n  </entry>\n'

    closing = b"</logs>\n"
    if not os.path.exists(page_source_file_path):
        with open(page_source_file_path, 'wb') as f:
            f.write(b"<logs>\n" + entry_block.encode('utf-8') + closing)
        internal_logger.debug(f"Created new page source log file with first entry at: {time_stamp}")
    else:
        # Overwrite only the closing tag, so each save costs the size of its own entry.
        with open(page_source_file_path, 'r+b') as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(size - len(closing), 0))
            if f.read() != closing:
                internal_logger.debug("Invalid log file: missing closing </logs> tag.")
                return
            f.seek(size - len(closing))
            f.write(entry_block.encode('utf-8') + closing)
        internal_logger.debug(f"Page source appended at: {time_stamp}")

    internal_logger.debug(f"Page source saved to: {page_source_file_path}")


def save_page_source_html(html: str, time_stamp, output_dir):
    """Save HTML page source to log file."""
    if output_dir is None:
        internal_logger.info(OUTPUT_PATH_NOT_SET_MSG)
        return
    page_source_file_path = os.path.join(output_dir, "page_sources_log.html")
    # Prepare entry block with timestamp comment
    entry_block = f'\n<!-- timestamp: {time_stamp} -->\n{html}\n'

    if not os.path.exists(page_source_file_path):
        with open(page_source_file_path, 'w', encoding='utf-8') as f:
            f.write(f"<!-- HTML Page Source Logs -->\n{entry_block}")
        internal_logger.debug(f"Created new HTML page source log file at: {time_stamp}")
    else:
        with open(page_source_file_path, 'a', encoding='utf-8') as f:
            f.write(entry_block)
        internal_logger.debug(f"Appended new page source entry at: {time_stamp}")

    internal_logger.debug(f"HTML page source saved to: {page_source_file_path}")

def strip_sensitive_prefix(value: str) -> str:
    register_marked_secret(value)
    return without_prefix(value, SENSITIVE_PREFIX) if isinstance(value, str) else value


def without_prefix(element: str, prefix: str) -> str:
    """``element`` less a leading ``prefix``, matched in any letter case."""
    return element[len(prefix):] if element.lower().startswith(prefix.lower()) else element


def strip_prefix(element: str, prefix: str) -> str | None:
    """``element`` less a leading ``prefix`` matched in any letter case, or ``None`` when it does not start with it."""
    return element[len(prefix):] if element[: len(prefix)].lower() == prefix.lower() else None


def unquote(value: str) -> str | None:
    """The text inside ``"..."``, which asks for an exact match, or ``None`` when ``value`` is not quoted."""
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else None


# "frame=<iframe locator> >> <element locator>" looks inside that iframe only; steps nest.
FRAME_PREFIX = "frame="
FRAME_SEPARATOR = " >> "  # how a built loc spells it; a written one may leave out the spaces


def frame_step(element: str) -> tuple[str, str] | None:
    """``frame=<iframe> >> <rest>`` split into the iframe locator and the rest, or ``None`` for any other value.

    A ``>>`` inside quotes belongs to the iframe locator, such as ``css=iframe[title="Pay >> card"]``; a backslash
    escapes only inside quotes.
    """
    rest = strip_prefix(element, FRAME_PREFIX)
    quote, escaped = None, False
    for i, ch in enumerate(rest or ""):
        if escaped:
            escaped = False
        elif quote:
            escaped = ch == "\\"
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif rest.startswith(">>", i):
            return _frame_and_inner(element, rest[:i].strip(), rest[i + 2:].strip())
    return None


def _frame_and_inner(element: str, frame: str, inner: str) -> tuple[str, str]:
    if not frame or not inner:
        raise OpticsError(Code.E0205, message=f"'{element}' leaves out the iframe or the element; write it as frame=<iframe> >> <element>.")
    # Playwright reads "//" as XPath but not "(//iframe)[1]" or "/html/...".
    return ("xpath=" + frame if frame.startswith(("/", "(")) else frame), inner


def require_driver(driver: Any, source: str) -> Any:
    """``driver``, or E0101 when the element ``source`` was built without one."""
    if driver is None:
        raise OpticsError(Code.E0101, message=f"{source} has no driver; enable the driver it reads in config.yaml.")
    return driver


def strict_element_match(driver: Any) -> bool:
    """Whether the project of ``driver``'s session asks for exact-only matching (Config.strict_element_match)."""
    try:
        return bool(driver.event_sdk.config_handler.config.strict_element_match)
    except AttributeError:
        return False


def strict_xpath_match(driver: Any) -> bool:
    """Whether XPath locators must match as written (Config.strict_xpath_match, or strict_element_match for every locator)."""
    try:
        return strict_element_match(driver) or bool(driver.event_sdk.config_handler.config.strict_xpath_match)
    except AttributeError:
        return False


def save_interactable_elements(elements, output_dir):
    """Save interactable elements to JSON file, with the session's secrets masked as in every other artefact."""
    if output_dir is None:
        internal_logger.info(OUTPUT_PATH_NOT_SET_MSG)
        return
    output_path = os.path.join(output_dir, "interactable_elements.json")

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(mask_secret_values(elements), f, indent=2, ensure_ascii=False)


def parse_json(text: str, name: str, *, code: Code = Code.E0501, show_key: bool = True, **options: Any) -> Any:
    """Parse JSON a test author wrote, refusing a key written twice in one object with ``code``; ``name`` labels the error.

    ``json.loads`` would keep the last value of a repeated key and drop the others unseen. ``show_key`` names the
    repeated key in the error; leave it off for text whose keys may hold expanded values. ``options`` go to it."""
    repeated: list[str] = []

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj and not repeated:
                repeated.append(key)
            obj[key] = value
        return obj
    # Raised once the whole text parses, so text that only starts like JSON still fails as not JSON.
    parsed = json.loads(text, object_pairs_hook=once, **options)
    if repeated:
        key = f"'{repeated[0]}'" if show_key else "a key"
        raise OpticsError(code, message=(
            f"{name}: {key} is written twice in one object; only the last would be read. "
            "Rename one, or merge them into one entry."
        ))
    return parsed


def load_config(default_config: dict) -> dict:
    """Load config from environment variable and override the default config."""
    env_config = os.environ.get("TEST_SESSION_ENV_VARIABLES")
    if not env_config:
        return default_config

    try:
        incoming = parse_json(env_config, "TEST_SESSION_ENV_VARIABLES")
    except json.JSONDecodeError as e:
        # The decoder's msg and position only: CI often puts credentials in this variable.
        raise OpticsError(Code.E0501, message=(
            f"TEST_SESSION_ENV_VARIABLES is not JSON: {e.msg} at line {e.lineno} column {e.colno}. "
            "Set it to a JSON object of config fields, or unset it to run on the generated config."
        )) from None
    except ValueError:
        # Only an integer past Python's digit limit gets here; its text holds no part of the value.
        raise OpticsError(Code.E0501, message=(
            "TEST_SESSION_ENV_VARIABLES holds a number with more digits than Python reads. "
            "Write it as a JSON string, or unset the variable to run on the generated config."
        )) from None
    except RecursionError:
        raise OpticsError(Code.E0501, message=(
            "TEST_SESSION_ENV_VARIABLES nests JSON deeper than Python reads. "
            "Flatten it, or unset the variable to run on the generated config."
        )) from None
    if not isinstance(incoming, dict):
        raise OpticsError(Code.E0501, message=(
            f"TEST_SESSION_ENV_VARIABLES is not a JSON object but a JSON {type(incoming).__name__}. "
            "Set it to a JSON object of config fields, or unset it to run on the generated config."
        ))
    return {**default_config, **incoming}

def parse_special_key(text: str) -> Optional[SpecialKey]:
    """Check if the input text represents a single special key in <key> format."""
    if isinstance(text, str) and "<" in text and ">" in text:
        # Check if the entire text is just a single special key
        text = text.strip()
        if text.startswith("<") and text.endswith(">") and text.count("<") == 1 and text.count(">") == 1:
            key_input = text[1:-1].lower()  # Extract content between < and >
            try:
                return SpecialKey(key_input)
            except ValueError:
                # If the key is not recognized, return None
                return None
    return None


def calculate_aoi_bounds(screenshot_shape, aoi_x, aoi_y, aoi_width, aoi_height):
    """Calculate pixel bounds ``(x1, y1, x2, y2)`` for Area of Interest (AOI) from percentage coordinates.

    ``screenshot_shape`` is ``(height, width, ...)``; ``aoi_x``/``aoi_y`` (top-left corner) and
    ``aoi_width``/``aoi_height`` are percentages in 0-100. Raises ``ValueError`` if AOI
    parameters are invalid or exceed bounds.
    """
    if not all(isinstance(param, (int, float)) for param in [aoi_x, aoi_y, aoi_width, aoi_height]):
        raise ValueError("All AOI parameters must be numeric")

    if not all(0 <= param <= 100 for param in [aoi_x, aoi_y, aoi_width, aoi_height]):
        raise ValueError("All AOI parameters must be between 0 and 100")

    if aoi_x + aoi_width > 100:
        raise ValueError(f"AOI exceeds screen width: {aoi_x}% + {aoi_width}% = {aoi_x + aoi_width}% > 100%")

    if aoi_y + aoi_height > 100:
        raise ValueError(f"AOI exceeds screen height: {aoi_y}% + {aoi_height}% = {aoi_y + aoi_height}% > 100%")

    if aoi_width <= 0 or aoi_height <= 0:
        raise ValueError("AOI width and height must be greater than 0")

    height, width = screenshot_shape[:2]

    x1 = int(width * (aoi_x / 100))
    y1 = int(height * (aoi_y / 100))
    x2 = int(width * ((aoi_x + aoi_width) / 100))
    y2 = int(height * ((aoi_y + aoi_height) / 100))

    # Ensure bounds are within image dimensions
    x1 = max(0, min(x1, width - 1))
    y1 = max(0, min(y1, height - 1))
    x2 = max(x1 + 1, min(x2, width))
    y2 = max(y1 + 1, min(y2, height))

    internal_logger.debug(f"AOI bounds calculated: ({x1}, {y1}, {x2}, {y2}) for {aoi_x}%,{aoi_y}% + {aoi_width}%x{aoi_height}%")
    return x1, y1, x2, y2


def crop_screenshot_to_aoi(screenshot, aoi_x, aoi_y, aoi_width, aoi_height):
    """Crop a NumPy screenshot to the specified Area of Interest (AOI).

    ``aoi_x``/``aoi_y`` (top-left corner) and ``aoi_width``/``aoi_height`` are percentages in 0-100.
    Returns ``(cropped_screenshot, (x1, y1, x2, y2))`` with pixel bounds; raises ``ValueError``
    if the screenshot or AOI parameters are invalid.
    """
    if screenshot is None or not isinstance(screenshot, np.ndarray):
        raise ValueError("Screenshot must be a valid NumPy array")

    if screenshot.size == 0 or len(screenshot.shape) < 2:
        raise ValueError("Screenshot must be a 2D or 3D array with valid dimensions")

    x1, y1, x2, y2 = calculate_aoi_bounds(screenshot.shape, aoi_x, aoi_y, aoi_width, aoi_height)

    cropped = screenshot[y1:y2, x1:x2]

    if cropped.size == 0:
        raise ValueError(f"Cropped AOI is empty - bounds ({x1}, {y1}, {x2}, {y2}) invalid for image shape {screenshot.shape}")

    internal_logger.debug(f"Screenshot cropped from {screenshot.shape} to {cropped.shape} using AOI bounds ({x1}, {y1}, {x2}, {y2})")
    return cropped, (x1, y1, x2, y2)


def adjust_coordinates_for_aoi(coordinates, aoi_bounds):
    """Adjust ``(x, y)`` coordinates found in a cropped AOI back to full screenshot ``(x, y)`` coordinates.

    ``aoi_bounds`` is the ``(x1, y1, x2, y2)`` pixel tuple from ``crop_screenshot_to_aoi``.
    Raises ``ValueError`` if ``coordinates`` or ``aoi_bounds`` are invalid.
    """
    if coordinates is None or not isinstance(coordinates, (tuple, list)) or len(coordinates) != 2:
        raise ValueError("Coordinates must be a tuple or list of (x, y)")

    if aoi_bounds is None or not isinstance(aoi_bounds, (tuple, list)) or len(aoi_bounds) != 4:
        raise ValueError("AOI bounds must be a tuple or list of (x1, y1, x2, y2)")

    x, y = coordinates
    x1, y1, x2, y2 = aoi_bounds

    if not all(isinstance(coord, (int, float)) for coord in [x, y, x1, y1, x2, y2]):
        raise ValueError("All coordinates must be numeric")

    adjusted_x = x + x1
    adjusted_y = y + y1

    internal_logger.debug(f"Coordinates adjusted from AOI ({x}, {y}) to full screenshot ({adjusted_x}, {adjusted_y}) using bounds {aoi_bounds}")
    return adjusted_x, adjusted_y


def annotate_aoi_region(screenshot, aoi_x, aoi_y, aoi_width, aoi_height):
    """Annotate a NumPy screenshot with an AOI region rectangle for visual debugging.

    ``aoi_x``/``aoi_y`` (top-left corner) and ``aoi_width``/``aoi_height`` are percentages in 0-100.
    """
    if screenshot is None or not isinstance(screenshot, np.ndarray):
        return screenshot

    try:
        x1, y1, x2, y2 = calculate_aoi_bounds(screenshot.shape, aoi_x, aoi_y, aoi_width, aoi_height)

        # Create a copy for annotation
        annotated = screenshot.copy()

        # AOI rectangle color and thickness
        aoi_color = (255, 0, 0)  # Blue in BGR
        aoi_thickness = 3

        # Draw AOI rectangle
        cv2.rectangle(annotated, (x1, y1), (x2, y2), color=aoi_color, thickness=aoi_thickness)

        # AOI label properties
        label = f"AOI: {aoi_x}%,{aoi_y}% ({aoi_width}%x{aoi_height}%)"
        font = cv2.FONT_HERSHEY_SIMPLEX
        font_scale = 0.6
        font_thickness = 2

        label_size = cv2.getTextSize(label, font, font_scale, font_thickness)[0]
        label_y_offset = 10
        label_y = y1 - label_y_offset if y1 - label_y_offset > label_size[1] else y1 + label_size[1] + label_y_offset

        cv2.putText(annotated, label, (x1, label_y), font, font_scale, aoi_color, font_thickness)

        internal_logger.debug(f"AOI region annotated on screenshot at bounds ({x1}, {y1}, {x2}, {y2})")
        return annotated

    except ValueError as e:
        internal_logger.debug(f"Failed to annotate AOI region: {e}")
        return screenshot


def _is_list_type(param_type: Any) -> bool:
    """Check if a parameter type annotation indicates a list type (including ``Optional[List[...]]`` and union wrappers)."""
    def _is_list_like(t: Any) -> bool:
        origin = get_origin(t)
        return origin is list or (hasattr(t, '__origin__') and t.__origin__ is list)

    if param_type is None or param_type == inspect.Parameter.empty:
        return False

    # Handle Optional[List[str]] -> Union[List[str], None]
    origin = get_origin(param_type)
    if origin is Union or origin is types.UnionType:
        args = get_args(param_type)
        # Check if any of the union types is a list
        for arg in args:
            if _is_list_like(arg):
                return True

    # Handle List[str] directly
    return _is_list_like(param_type)


def bbox_from_appium_attribute_fallback(element: Any) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """Parse bounding box from Appium element get_attribute results, returning ``((x1, y1), (x2, y2))`` or ``None`` if unavailable.
    Android: get_attribute("bounds") returns "[x1,y1][x2,y2]".
    iOS (XCUITest): get_attribute("rect") returns a dict or JSON string with x, y, width, height.
    """
    get_attr = getattr(element, "get_attribute", None)
    if get_attr is None:
        return None
    # Android: bounds="[x1,y1][x2,y2]"
    try:
        bounds = get_attr("bounds")
        if bounds and isinstance(bounds, str):
            nums = re.findall(r"\d+", bounds)
            if len(nums) == 4:
                x1, y1, x2, y2 = map(int, nums)
                return ((x1, y1), (x2, y2))
    except (TypeError, ValueError, AttributeError):
        pass
    # iOS: rect as dict or JSON string
    try:
        rect = get_attr("rect")
        if rect is None:
            return None
        if isinstance(rect, dict):
            x, y = int(rect.get("x", 0)), int(rect.get("y", 0))
            w, h = int(rect.get("width", 0)), int(rect.get("height", 0))
            return ((x, y), (x + w, y + h))
        if isinstance(rect, str):
            parsed = json.loads(rect)
            if isinstance(parsed, dict):
                x = int(parsed.get("x", 0))
                y = int(parsed.get("y", 0))
                w = int(parsed.get("width", 0))
                h = int(parsed.get("height", 0))
                return ((x, y), (x + w, y + h))
    except (TypeError, ValueError, AttributeError):
        pass
    return None


def bbox_from_webelement_like(obj: Any) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """Return ``((x1, y1), (x2, y2))`` bounding box (or ``None`` if unavailable) for a single WebElement-like object with .rect or .location/.size.

    Works for both Android (UIAutomator2) and iOS (XCUITest); both expose W3C-compatible
    location, size, and rect on the WebElement. ``rect`` comes first because it is one request.
    """
    if obj is None:
        return None
    try:
        rect = getattr(obj, "rect", None)
        if rect is not None and isinstance(rect, dict):
            x1 = int(rect.get("x", 0))
            y1 = int(rect.get("y", 0))
            w = int(rect.get("width", 0))
            h = int(rect.get("height", 0))
            return ((x1, y1), (x1 + w, y1 + h))
    except (TypeError, ValueError, AttributeError):
        pass
    try:
        loc = getattr(obj, "location", None)
        sz = getattr(obj, "size", None)
        if loc is not None and sz is not None:
            x1 = int(loc.get("x", 0))
            y1 = int(loc.get("y", 0))
            x2 = int(x1 + sz.get("width", 0))
            y2 = int(y1 + sz.get("height", 0))
            return ((x1, y1), (x2, y2))
    except (TypeError, ValueError, AttributeError):
        pass
    return None


def _window_size_from_source(element_source: Any) -> Optional[Tuple[int, int]]:
    """Best-effort fetch of the driver's reported window size ``(width, height)`` from an element source.

    The window size defines the coordinate space that element bounding boxes are
    expressed in. On some platforms this differs from the screenshot's resolution
    (see scale_bboxes_for_screenshot), so callers need it to convert between the two.

    Duck-typed and defensive: returns None when the source has no driver, the driver
    does not expose ``get_window_size``, or the call fails, so callers can fall back
    to unscaled annotation rather than raising. The element source exposes its driver
    via ``.driver``, which may itself wrap the underlying WebDriver one level in.
    """
    try:
        driver = getattr(element_source, "driver", None)
        for candidate in (driver, getattr(driver, "driver", None)):
            get_window_size = getattr(candidate, "get_window_size", None)
            if callable(get_window_size):
                size = get_window_size()
                width = int(size["width"])
                height = int(size["height"])
                if width > 0 and height > 0:
                    return width, height
                return None
    except Exception:
        return None
    return None


# Appium reports the window size as integers, so the two axis ratios can differ by
# roughly 1/window_dim purely from that rounding (e.g. a 375x812 window on a 1080x2340
# screenshot: 2.8800 vs 2.8818). Below this relative difference the window is treated as
# filling the screenshot; above it, the mismatch is a real letterbox.
LETTERBOX_RATIO_TOLERANCE = 0.01


def is_appium_source(element_source: Any) -> bool:
    """Whether a source's coordinates are an Appium window's: an Appium source, or a camera source given an Appium driver."""
    source = getattr(element_source, "active_instance", None) or element_source
    driver_type = getattr(source, "REQUIRED_DRIVER_TYPE", None) or getattr(getattr(source, "driver", None), "NAME", None)
    return driver_type == "appium"


def _pixel_scale_for_source(
    element_source: Any,
    screenshot: Optional[np.ndarray],
) -> Optional[Tuple[float, float, float, float]]:
    """Compute the ``(scale_x, scale_y, offset_x, offset_y)`` transform that maps the
    driver's window coordinate space onto the screenshot's pixel space, or ``None`` when
    it should not be applied. ``element_source`` may be an ``InstanceFallback`` wrapper.

    * Gated to **Appium** sources, including a camera source given an Appium driver
      (its deskewed frame stands in for the screenshot). Their page-source/WebElement coordinates and the
      driver's window size share one coordinate system (points on iOS, pixels on
      Android), so ``screenshot / window`` is a meaningful ratio. Web sources
      (Selenium/Playwright) report element coordinates (CSS pixels, scroll-relative)
      and window size in unrelated spaces, so the ratio is not correct there and we
      return ``None`` to leave their coordinates untouched.
    * The window does not always cover the whole screenshot. A legacy iOS app (one
      built without a modern launch storyboard) runs in compatibility mode: iOS gives
      it a smaller window — e.g. 320x568 points on a 390x844-point iPhone — scales it
      uniformly to fit the screen width and centres it, leaving black bars top and
      bottom that the screenshot still includes. Stretching each axis independently
      there spreads the window's 568 points across the full 2532-pixel frame, which
      places boxes above the middle too high and boxes below it too low, with the error
      growing toward both edges. When the two axis ratios disagree by more than
      ``LETTERBOX_RATIO_TOLERANCE`` the smaller (fitting) ratio is used on both axes and
      the leftover is returned as a centring offset. A window that fills the screenshot
      yields equal ratios and zero offsets, i.e. the previous behaviour.
    * Best-effort and non-failing: returns ``None`` when no screenshot is available,
      the window size can't be determined, or its shape can't be read — callers then
      leave coordinates unscaled rather than raising.
    """
    if screenshot is None or not is_appium_source(element_source):
        return None
    source = getattr(element_source, "active_instance", None) or element_source
    window_size = _window_size_from_source(source)
    if window_size is None:
        return None
    window_width, window_height = window_size
    try:
        screenshot_height, screenshot_width = screenshot.shape[:2]
    except (AttributeError, TypeError):
        return None
    if window_width <= 0 or window_height <= 0:
        return None
    scale_x = screenshot_width / window_width
    scale_y = screenshot_height / window_height
    if abs(scale_x - scale_y) <= LETTERBOX_RATIO_TOLERANCE * max(scale_x, scale_y):
        return scale_x, scale_y, 0.0, 0.0
    scale = min(scale_x, scale_y)
    offset_x = (screenshot_width - window_width * scale) / 2
    offset_y = (screenshot_height - window_height * scale) / 2
    return scale, scale, offset_x, offset_y


def _apply_scale_to_bbox(
    bbox: Optional[Tuple[Tuple[int, int], Tuple[int, int]]],
    scale_x: float,
    scale_y: float,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """
    Map a single ``((x1,y1),(x2,y2))`` bbox through ``point * scale + offset`` per axis.

    With a scale of 1.0 and no offset this is a no-op (``int(x * 1.0) == x``). Returns
    the bbox unchanged on any structural failure.
    """
    if bbox is None:
        return bbox
    try:
        (x1, y1), (x2, y2) = bbox
        return (
            (int(x1 * scale_x + offset_x), int(y1 * scale_y + offset_y)),
            (int(x2 * scale_x + offset_x), int(y2 * scale_y + offset_y)),
        )
    except (TypeError, ValueError, AttributeError):
        return bbox


def scale_bboxes_for_screenshot(
    bboxes: List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]],
    element_source: Any,
    screenshot: Optional[np.ndarray],
) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
    """Scale ``((x1, y1), (x2, y2))`` element bounding boxes into the screenshot's pixel
    space before annotation, using the element source's driver window size.

    Bounding boxes obtained from a driver's element handles are expressed in the
    driver's window coordinate space. When that space differs in resolution from
    the captured screenshot, drawing the raw coordinates places the boxes at the
    wrong position and size; scaling each box by (screenshot size / window size)
    maps them correctly. When the two sizes match, the scale is 1.0 and the boxes
    are left unchanged.

    Best-effort and non-failing: scaling is applied only when ``_pixel_scale_for_source``
    yields a ratio (Appium source, determinable window size, screenshot available);
    otherwise the bboxes are returned unchanged so annotation falls back to drawing
    them as-is. The scale is computed once for the whole list. Do not use this for OCR /
    image-detection bboxes — those are already computed in the screenshot's pixel
    space and need no conversion.
    """
    if not bboxes:
        return bboxes
    transform = _pixel_scale_for_source(element_source, screenshot)
    if transform is None:
        return bboxes
    scale_x, scale_y, offset_x, offset_y = transform
    return [_apply_scale_to_bbox(b, scale_x, scale_y, offset_x, offset_y) for b in bboxes]


def scale_interactive_element_bounds(
    elements: List[Any],
    element_source: Any,
    screenshot: Optional[np.ndarray],
) -> None:
    """Scale the ``bounds`` of interactive-element dicts from the driver's window
    coordinate space into the screenshot's pixel space, mutating ``elements`` in place.

    Interactive elements returned by ``get_interactive_elements`` carry ``bounds``
    ({"x1","y1","x2","y2"}) sourced from the page source, expressed in the driver's
    window coordinate space. When that differs in resolution from the captured
    screenshot (e.g. Retina iOS, where the page source reports points and the
    screenshot is in pixels), a client drawing the bounds over the screenshot would
    mis-place them. Rewriting each ``bounds`` in place leaves them already aligned to
    the screenshot's pixels, so API/workspace consumers need no scaling of their own.

    Shares ``_pixel_scale_for_source`` with ``scale_bboxes_for_screenshot`` — the same
    Appium gate and window-size logic — so the two paths can never disagree (``element_source``
    may be an ``InstanceFallback`` wrapper). No-op on
    Android (window == screenshot), on non-Appium sources, or when no screenshot /
    window size is available. (Dicts are mutable, so this mutates in place; the tuple
    variant returns a new list because its bboxes are immutable.)
    """
    if not elements:
        return
    transform = _pixel_scale_for_source(element_source, screenshot)
    if transform is None:
        return
    scale_x, scale_y, offset_x, offset_y = transform
    for el in elements:
        if not isinstance(el, dict):
            continue
        bounds = el.get("bounds")
        if not isinstance(bounds, dict):
            continue
        try:
            el.setdefault("window_bounds", dict(bounds))
            el["bounds"] = {
                "x1": int(bounds["x1"] * scale_x + offset_x),
                "y1": int(bounds["y1"] * scale_y + offset_y),
                "x2": int(bounds["x2"] * scale_x + offset_x),
                "y2": int(bounds["y2"] * scale_y + offset_y),
            }
        except (KeyError, TypeError, ValueError):
            continue


def screenshot_point_to_window(
    element_source: Any,
    screenshot: Optional[np.ndarray],
    point: Tuple[int, int],
) -> Tuple[int, int]:
    """Map an OCR or image match from screenshot pixels to window points; the inverse of ``scale_bboxes_for_screenshot``.

    At a scale of 1 the point is unchanged even when sizes differ: the window leaves out the system bars.
    """
    transform = _pixel_scale_for_source(element_source, screenshot)
    if transform is None:
        return point
    scale_x, scale_y, offset_x, offset_y = transform
    if max(abs(scale_x - 1), abs(scale_y - 1)) <= LETTERBOX_RATIO_TOLERANCE:
        return point
    x, y = point
    return round((x - offset_x) / scale_x), round((y - offset_y) / scale_y)


def bboxes_from_webelements(
    locate_fn: Callable[[str], Any],
    elements: List[str],
) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
    """Return ``((x1, y1), (x2, y2))`` bounding boxes (or ``None`` if unavailable) for each element using located objects' ``rect`` or ``location``/``size``.

    ``locate_fn`` takes an element id and returns a WebElement-like object or ``None``; if it raises,
    that element is treated as ``None`` and processing continues for the rest.
    """
    result: List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]] = []
    for element in elements:
        try:
            obj = locate_fn(element)
        except Exception:
            result.append(None)
            continue
        result.append(bbox_from_webelement_like(obj))
    return result


_STRUCTURED = ("XPath", "CSS")


def split_locators(elements: str) -> list[str]:
    """The locators in a ``|``-separated list; in an XPath or CSS locator a ``|`` inside quotes, brackets or
    parentheses stays in its locator, while plain text and image names end at the next ``|``."""
    parts, start = [], 0
    while True:
        end = _locator_end(elements, start)
        parts.append(elements[start:end])
        if end == len(elements):
            return parts
        start = end + 1


def _locator_end(text: str, start: int) -> int:
    plain = text.find("|", start)
    plain = len(text) if plain < 0 else plain
    end, closed = _structured_end(text, start)
    if determine_element_type(text[start:plain]) in _STRUCTURED:
        return end
    if closed and determine_element_type(text[start:end]) in _STRUCTURED:
        return end
    return plain


def _structured_end(text: str, start: int) -> tuple[int, bool]:
    """Where an XPath or CSS locator at ``start`` ends, and whether its quotes and brackets all closed."""
    escapes = determine_element_type(text[start:]) != "XPath"
    depth, quote, i = 0, "", start
    while i < len(text):
        if escapes and text[i] == "\\":
            i += 2
            continue
        if text[i] == "|" and depth == 0 and not quote:
            return i, True
        depth, quote = _nesting(text[i], depth, quote)
        i += 1
    return len(text), depth == 0 and not quote


def _nesting(char: str, depth: int, quote: str) -> tuple[int, str]:
    """The bracket depth and open quote after ``char``."""
    if quote:
        return depth, "" if char == quote else quote
    if char in "\"'":
        return depth, char
    if char in "[(":
        return depth + 1, quote
    if char in "])":
        return max(depth - 1, 0), quote
    return depth, quote


def env_number(name: str, default: float) -> float:
    """The number the environment variable ``name`` holds, never below 0; ``default`` when it is unset or not a number."""
    try:
        return max(float(os.environ.get(name, "") or default), 0.0)
    except ValueError:
        return default


def promote_appium_options(caps: dict[str, Any]) -> dict[str, Any]:
    """The capabilities as the Appium server reads them: each key in appium:options moves up with the appium: prefix."""
    options = caps.get("appium:options")
    if not isinstance(options, dict):
        return caps
    rest = {k: v for k, v in caps.items() if k != "appium:options"}
    return rest | {k if k.startswith("appium:") else f"appium:{k}": v for k, v in options.items()}


DEFAULT_APPIUM_URL = "http://127.0.0.1:4723"
SESSION_ID_CAPS = ("existingSessionId", "sessionId", "appium:existingSessionId", "appium:sessionId")


def session_to_attach(caps: dict[str, Any]) -> str | None:
    """The session id the capabilities name: the driver attaches to it before it checks for an app."""
    return next((str(caps[k]) for k in SESSION_ID_CAPS if caps.get(k) and isinstance(caps[k], (str, int, float))), None)


def server_address(server_url: str) -> str:
    """The server's address in one form: this machine under one name, the port always given, no credentials."""
    parts = urlsplit(server_url)
    host = parts.hostname or ""
    try:
        address = ipaddress.ip_address(host)
        local = address.is_loopback or address.is_unspecified
    except ValueError:
        local = host == "localhost"
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme, "")
    return urlunsplit(parts._replace(netloc=f"{'localhost' if local else host}:{port}", path=parts.path.rstrip("/")))


def is_password_field(attrs: Any) -> bool:
    """A web input's attributes name a password: its type, or the autocomplete a "show password" toggle keeps."""
    return str(attrs.get("type") or "").lower() == "password" or "password" in str(attrs.get("autocomplete") or "").lower()


def appium_page_source(driver: Any) -> str:
    """The UI tree from the Optics Appium wrapper (a TV's DOM made XML) or from a bare WebDriver."""
    return driver.page_source() if hasattr(driver, "driver") else driver.page_source


def did_you_mean(name: str, names: list[str]) -> str:
    """`` Did you mean '<closest>'?`` for a name not among ``names``, else empty."""
    close = difflib.get_close_matches(name, sorted(names), n=1, cutoff=0.6)
    return f" Did you mean '{close[0]}'?" if close else ""


# Folders that never hold a project's own files: a project's virtualenv carries optics's bundled
# sample suites, which would be run, linted and merged with the project's.
SKIP_SCAN_DIRS = {"__pycache__", "generated", "execution_output", "venv", "env"}


def skip_scan_dir(name: str) -> bool:
    return name in SKIP_SCAN_DIRS or name.startswith(".")


def walk_project(folder_path: str) -> Iterator[tuple[str, list[str], list[str]]]:
    """``os.walk`` over a project, without its hidden folders, caches, virtualenvs or run output,
    in name order: a folder's files by name, then its subfolders by name.

    The order decides which test case runs first and which of two definitions wins, so it
    must not depend on the file system, which lists a folder in its own order.
    """
    for root, dirs, files in os.walk(folder_path):  # NOSONAR serve refuses a remote caller's project_path before any walk
        dirs[:] = sorted(d for d in dirs if not skip_scan_dir(d))
        yield root, dirs, sorted(files)
