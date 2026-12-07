import functools
import json
import logging
import queue
import time
import re
import atexit
import threading
from collections.abc import Callable, Collection
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from rich.console import Console
from rich.logging import RichHandler
from pydantic import BaseModel
from requests.utils import requote_uri
from typing import Any, Optional, Tuple
from urllib.parse import quote, quote_plus, unquote
from pathlib import Path

SENSITIVE_PREFIX = "@:"
MASK = "****"
# Stops at quotes and tags so masked page source stays well-formed; a registered value is replaced whole first.
_INLINE_SECRET = re.compile(re.escape(SENSITIVE_PREFIX) + r"[^\s'\"<>]+")


class LoggingConfig(BaseModel):
    log_level: str = "INFO"
    log_path: Optional[str] = None
    file_log: bool = False
    execution_output_path: Optional[str] = None


class LoggingManager:
    def initialize_handlers(self, config):
        """
        Dynamically reconfigure logging handlers based on config.
        """
        log_level = getattr(logging, getattr(config, "log_level", "INFO").upper(), logging.INFO)
        self.internal_logger.setLevel(log_level)
        self.execution_logger.setLevel(log_level)
        self.internal_console_handler.setLevel(log_level)
        # Optionally, add file handlers if config.file_log is True
        if getattr(config, "file_log", False):
            log_path = getattr(config, "log_path", None)
            execution_output_path = getattr(config, "execution_output_path", None)
            log_dir = Path(execution_output_path or (Path.cwd() / "logs")).expanduser()
            log_dir.mkdir(parents=True, exist_ok=True)
            internal_log_path = Path(log_path or log_dir / "internal_logs.log").expanduser()
            execution_log_path = Path(log_path or log_dir / "execution_logs.log").expanduser()
            existing_internal = {getattr(h, "baseFilename", None) for h in self.internal_logger.handlers}
            existing_execution = {getattr(h, "baseFilename", None) for h in self.execution_logger.handlers}
            if str(internal_log_path) not in existing_internal:
                self.internal_logger.addHandler(
                    create_file_handler(internal_log_path, log_level, LOG_FORMATTER, use_sensitive=True)
                )
            if str(execution_log_path) not in existing_execution:
                self.execution_logger.addHandler(
                    create_file_handler(execution_log_path, log_level, LOG_FORMATTER, use_sensitive=True)
                )

    def stop_listeners(self):
        def safe_stop(listener, name):
            if not listener:
                return
            try:
                thread = getattr(listener, '_thread', None)
                if thread and thread.is_alive():
                    try:
                        listener.enqueue_sentinel()
                    except Exception as e:
                        self.internal_logger.exception(
                            f"Failed to enqueue sentinel for listener: {e}"
                        )
                    thread.join(timeout=2.0)
                    if thread.is_alive():
                        self.internal_logger.warning(f"{name} thread did not terminate after timeout.")
                listener._thread = None
            except Exception as e:
                self.internal_logger.warning(f"Error stopping {name}: {e}")
        safe_stop(self.internal_listener, "internal_listener")
        self.internal_listener = None

    def shutdown_logging(self):
        try:
            self.disable_logger()
            self.stop_listeners()
            self.internal_logger.debug("Logging shutdown completed")
        except Exception as e:
            self.internal_logger.exception(f"Shutdown error: {e}")

    def disable_logger(self):
        logging.getLogger().disabled = True

    def get_internal_logger(self):
        return self.internal_logger

    def get_execution_logger(self):
        return self.execution_logger

    def __init__(self):
        self.internal_log_queue = queue.Queue(-1)
        self.internal_logger = logging.getLogger("optics.internal")
        self.internal_logger.propagate = False
        self.execution_logger = logging.getLogger("optics.execution")
        self.execution_logger.propagate = True
        self.internal_logger.addFilter(SecretMaskingFilter())
        self.execution_logger.addFilter(SecretMaskingFilter())
        self.internal_console_handler = RichHandler(show_time=True, show_level=True)
        self.internal_console_handler.setFormatter(SensitiveDataFormatter(
            "%(message)s", datefmt="%H:%M:%S"))
        self.internal_logger.addHandler(self.internal_console_handler)
        self.internal_listener = None
        self.junit_handler = None

SECRET_NAME_WORDS = frozenset({"pass", "password", "passwd", "passcode", "pwd", "pin", "otp", "secret", "token", "key", "apikey", "auth", "authorization", "bearer", "credential"})
# These plurals also count or list ordinary things (max_tokens, the keys of a map, pins on a map), so they name secrets
# only right after a word that names a credential (api_keys, refreshTokens).
_QUALIFIED_PLURALS = frozenset({"tokens", "keys", "pins", "auths", "bearers"})
_CREDENTIAL_QUALIFIERS = frozenset({"api", "access", "refresh", "id", "oauth", "session", "private", "signing", "ssh", "client"})
# Not "passes", which counts test results.
_SECRET_PLURALS = frozenset(f"{word}s" for word in SECRET_NAME_WORDS - {"pass"}) - _QUALIFIED_PLURALS
# Shorter values, like otp_length=6, would mask digits all over the log.
MIN_SECRET_LENGTH = 4
_active_secrets: ContextVar[set[str] | None] = ContextVar("_active_secrets", default=None)
# Replaced, never mutated, so a reader on another thread always sees a whole collection.
_config_secrets: frozenset[str] = frozenset()
_unscoped_secrets: tuple[str, ...] = ()
_MAX_UNSCOPED_SECRETS = 256
# Both kinds, longest first, so overlapping secrets mask whole without a sort per record.
_process_order: tuple[str, ...] = ()
_secrets_lock = threading.Lock()
_URL_PASSWORD = re.compile(r"(://[^/\s:@'\"]+:)[^/\s@'\"]+@")
# The name excludes every delimiter a match can start at, so a failed match never rescans.
_PARAM_KEY = re.compile(r"[?&;#]([^=&;?#\s'\"<>]+)=")
_PARAM_VALUE = re.compile(r"[^&\s'\"<>#]+")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]")


# Fixed-width lookarounds only, so a long name cannot make the match backtrack.
_WORD_BOUNDARY = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")


# Words after a name's last secret word that say its value describes the secret rather than holds it: otp_length,
# token_expires_in, key_count, auth_time, token_type.
_DESCRIBING_WORDS = frozenset({
    "length", "len", "count", "size", "type", "expires", "expiry", "expiration", "ttl", "time", "at", "age",
})


@functools.lru_cache(maxsize=4096)
def _name_words(name: str) -> tuple[str, ...]:
    # Splits camelCase, acronym runs (APIToken) and letters from digits (password1).
    return tuple(filter(None, re.split(r"[^a-z0-9]+", re.sub(_WORD_BOUNDARY, "_", name).lower())))


@functools.lru_cache(maxsize=4096)
def _secret_words(name: str) -> tuple[tuple[int, str], ...]:
    """Each word of ``name`` that reads as a secret, with its place, and a plural as its singular."""
    words = _name_words(name)
    found = [(at, word) for at, word in enumerate(words) if word in SECRET_NAME_WORDS]
    # A plural names a secret only as the last word: before another word it describes that word (credentials_path).
    *_, before, last = ["", "", *words]
    if last in _SECRET_PLURALS or (last in _QUALIFIED_PLURALS and before in _CREDENTIAL_QUALIFIERS):
        found.append((len(words) - 1, last.removesuffix("s")))
    return tuple(found)


def secret_name_words(name: str | None) -> frozenset[str]:
    """The words of ``name`` that read as a secret, a plural as its singular; none for a name that names no secret."""
    return frozenset(word for _, word in _secret_words(name)) if name else frozenset()


def is_secret_name(name: str | None) -> bool:
    return bool(name) and bool(_secret_words(name))


@functools.lru_cache(maxsize=4096)
def names_a_secret(name: str | None) -> bool:
    """Whether a value is a secret by its name alone: ``name`` holds a secret word, and no word after the last one says
    the value describes the secret (its length, count, type, expiry or time), as in ``otp_length``."""
    if not name:
        return False
    last = max((at for at, _ in _secret_words(name)), default=None)
    return last is not None and _DESCRIBING_WORDS.isdisjoint(_name_words(name)[last + 1:])


def mask_named(name: str | None, value: str) -> str:
    """``value`` as a query parameter, a form field or a header named ``name`` is written: masked whole when the name
    makes it a secret (``names_a_secret``)."""
    return MASK if names_a_secret(name) else value


def use_secrets(secrets: set[str]) -> None:
    """Mask this session's secrets in logs written from the current context."""
    _active_secrets.set(secrets)


def _is_secret(name: str | None, text: str) -> bool:
    return is_secret_name(name) and len(text) >= MIN_SECRET_LENGTH


def is_secret_entry(name: str, value: Any) -> bool:
    """Whether a config key holds a secret: a secret name and a text value, but not an ``*_env`` variable name."""
    return isinstance(value, str) and not name.endswith("_env") and is_secret_name(name)


def redact_secret_values(value: Any, name: str = "") -> Any:
    """``value`` with each secret-named text value in it, at any depth, replaced by ``****``."""
    if isinstance(value, dict):
        return {key: redact_secret_values(item, str(key)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_secret_values(item, name) for item in value]
    return MASK if is_secret_entry(name, value) else value


def register_secret(secrets: set[str], name: str, value) -> None:
    text = str(value)
    if _is_secret(name, text):
        secrets.add(text)
    use_secrets(secrets)


def register_config_secret(name: str, value: str) -> None:
    """Mask ``value`` in every log and report of this process when ``name`` reads as a secret."""
    global _config_secrets
    if _is_secret(name, value):
        with _secrets_lock:
            _config_secrets = _config_secrets | {value}
            _reorder()


def secret_of(name: str, value: str) -> str | None:
    """The text to mask for a named value: a ``@:``-marked value without its mark, or the value of a secret name."""
    bare = value.removeprefix(SENSITIVE_PREFIX)
    return bare if (bare != value or is_secret_name(name)) and len(bare) >= MIN_SECRET_LENGTH else None


def register_marked_secret(value: Any) -> None:
    """Mask a ``@:``-marked value whole in later logs: the session's, else the most recent few of this process."""
    if not (isinstance(value, str) and value.startswith(SENSITIVE_PREFIX)):
        return
    bare = value[len(SENSITIVE_PREFIX):]
    if len(bare) < MIN_SECRET_LENGTH:
        return
    session = _active_secrets.get()
    if session is not None:
        session.add(bare)
    else:
        _add_unscoped_secret(bare)


def _add_unscoped_secret(value: str) -> None:
    global _unscoped_secrets
    with _secrets_lock:
        kept = tuple(secret for secret in _unscoped_secrets if secret != value)
        _unscoped_secrets = (*kept, value)[-_MAX_UNSCOPED_SECRETS:]
        _reorder()


def _reorder() -> None:
    global _process_order
    _process_order = tuple(sorted({*_config_secrets, *_unscoped_secrets}, key=len, reverse=True))


def is_secret_value(text: str) -> bool:
    """Whether ``text`` is marked secret inline (``@:``) or is a value registered as a secret: the session's, or one
    this process masks everywhere, such as a value typed into a password field."""
    return (
        text.startswith(SENSITIVE_PREFIX)
        or text in (_active_secrets.get() or ())
        or text in _config_secrets
        or text in _unscoped_secrets
    )


def _known_secrets() -> set[str]:
    return {*(_active_secrets.get() or ()), *_process_order}


def secrets_in(text: str) -> frozenset[str]:
    """The known secrets ``text`` holds in a form ``mask_secrets`` masks, or as a JSON string writes such a form: when
    ``text`` is a JSON text, the secrets its keys and strings hold, so a caller that masks them one by one looks for
    those alone in each."""
    return frozenset(secret for secret in _known_secrets() if secret and any(form in text for form in _found_forms(secret)))


def mask_secrets(text: str, extra: Collection[str] = (), among: Collection[str] | None = None) -> str:
    """``text`` with every known secret masked, and ``extra``; with ``among``, only those secrets are looked for."""
    if among is not None:
        ordered = tuple(sorted({*among, *filter(None, extra)}, key=len, reverse=True))
    elif known := {*(_active_secrets.get() or ()), *filter(None, extra)}:
        ordered = tuple(sorted({*known, *_process_order}, key=len, reverse=True))
    else:
        ordered = _process_order
    # A line with no escape mark can hold only the forms without one: a form body's ``+`` for a space, and a URL's form
    # of a secret that percent-encodes an unreserved character, which requests decodes.
    plain, forms = _escaped_order(ordered)
    ordered = forms if _has_escape_mark(text) else plain
    for secret in ordered:
        text = text.replace(secret, MASK)
    text = _URL_PASSWORD.sub(rf"\1{MASK}@", text)
    text = mask_secret_url_params(text, _PARAM_VALUE, lambda _value: MASK)
    # A marked value logged before its keyword registers it, or in a process that never does.
    return _INLINE_SECRET.sub(f"{SENSITIVE_PREFIX}{MASK}", text)


def mask_log_secrets(text: str, cut: bool = False) -> str:
    """``text``, a log line, with every known secret masked in each form ``_written_forms`` gives, such as JSON's
    (``pa\\"ss`` for ``pa"ss``), since a browser console log sends its arguments as JSON.

    The spans are found in ``text`` as it is and merged before any is replaced, so a secret that overlaps another is
    masked whole. With ``cut``, ``text`` was cut from a longer line, and an end that is how a known secret starts is
    masked too: the cut may have run through that secret, which leaves a prefix no exact match finds. Even a short
    such end is masked, since one character of a password is still one.
    """
    forms = {form for secret in _known_secrets() if secret for form in _written_forms(secret)}
    spans = [(start, start + len(form)) for form in forms for start in _occurrences(text, form)]
    end = max((_cut_prefix(text, form) for form in forms), default=0) if cut else 0
    if end:
        spans.append((len(text) - end, len(text)))
    masked, at = [], 0
    for start, stop in sorted(spans):
        if start > at or not masked:
            masked += [text[at:start], MASK]
        at = max(at, stop)
    return mask_secrets("".join([*masked, text[at:]]))


@functools.lru_cache(maxsize=64)
def _escaped_order(secrets: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The written forms of ``secrets`` without an escape mark, and all of them, each longest first; once per set of
    secrets rather than per line."""
    forms = sorted({form for secret in secrets for form in _written_forms(secret)}, key=len, reverse=True)
    return tuple(form for form in forms if not _has_escape_mark(form)), tuple(forms)


# Most escaped forms hold one: a report field can already be a JSON string, a logged event prints a value as Python
# does, a URL percent-encodes it and a page source writes an entity.
_ESCAPE_MARKS = "\\%&"


def _has_escape_mark(text: str) -> bool:
    return any(mark in text for mark in _ESCAPE_MARKS)


def _json_escaped(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)[1:-1]


_ESCAPES: tuple[Callable[[str], str], ...] = (
    _json_escaped,
    lambda text: json.dumps(text)[1:-1],
    lambda text: _json_escaped(text).replace("<", "\\u003C"),
    lambda text: repr(text)[1:-1],
    # Python escapes an apostrophe only when the text around it also holds a double quote, as a logged error does.
    lambda text: repr(text + '"')[1:-2],
)


# As requests writes a URL, as a form body or a query string encodes a value (a space as ``+``), and as one part of a URL.
_URL_ESCAPES: tuple[Callable[[str], str], ...] = (requote_uri, quote_plus, functools.partial(quote, safe=""))
_PERCENT_TRIPLET = re.compile(r"%[0-9A-F]{2}")
# As XML and HTML write text and an attribute, one table per writer; an attribute holds a tab, line feed or carriage
# return only as a reference.
_TEXT_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
_ATTRIBUTE_ENTITIES = _TEXT_ENTITIES | {'"': "&quot;"}
_DECIMAL_CONTROL_REFS = {"\t": "&#9;", "\n": "&#10;", "\r": "&#13;"}
_HEX_CONTROL_REFS = {"\t": "&#x9;", "\n": "&#xA;", "\r": "&#xD;"}
_ENTITIES: tuple[dict[int, str], ...] = tuple(str.maketrans(table) for table in (
    _TEXT_ENTITIES,  # XML and HTML text
    {"&": "&amp;", "<": "&lt;"},  # text from a writer that escapes only what XML requires
    _TEXT_ENTITIES | {"\r": "&#13;"},  # lxml text
    _TEXT_ENTITIES | {"\r": "&#xD;"},  # canonical XML text
    _ATTRIBUTE_ENTITIES,  # an attribute: ElementTree, lxml, UiAutomator
    _ATTRIBUTE_ENTITIES | _DECIMAL_CONTROL_REFS,  # libxml2, lxml, UiAutomator's KXmlSerializer, minidom
    _ATTRIBUTE_ENTITIES | {"\t": "&#09;", "\n": "&#10;", "\r": "&#13;"},  # ElementTree
    _ATTRIBUTE_ENTITIES | _HEX_CONTROL_REFS,  # .NET
    {"&": "&amp;", "<": "&lt;", '"': "&quot;"} | _HEX_CONTROL_REFS,  # canonical XML attribute
    {"&": "&amp;", '"': "&quot;"},  # a browser's outerHTML
    _TEXT_ENTITIES | {'"': "&quot;", "'": "&#x27;"},  # Python's html.escape
    _TEXT_ENTITIES | {'"': "&#34;", "'": "&#39;"},  # Go's html.EscapeString
    _TEXT_ENTITIES | {'"': "&#34;", "'": "&#39;"} | _HEX_CONTROL_REFS,  # Go's xml.EscapeText
    _TEXT_ENTITIES | {'"': "&quot;", "'": "&apos;"},  # XML that escapes every quote
))


@functools.lru_cache(maxsize=4096)
def _written_forms(secret: str) -> frozenset[str]:
    """``secret`` as typed, and every way a log line can print it escaped: as a JSON string holds it, with and without
    its non-ASCII and ``<`` escaped, as a Python string does, each of those escaped once more (a stored JSON response a
    request log prints as Python), as a URL and a form body encode it, with upper- or lowercase hex digits, and as a page
    source's XML or HTML writes it."""
    once = {escape(secret) for escape in _ESCAPES}
    forms = {secret, *once, *(escape(form) for form in once for escape in _ESCAPES)}
    forms.update(secret.translate(table) for table in _ENTITIES)
    for escape in _URL_ESCAPES:
        # A lone surrogate cannot be written as UTF-8, so no URL holds it; every other form still masks it.
        with suppress(UnicodeEncodeError):
            url = escape(secret)
            forms.update((url, _PERCENT_TRIPLET.sub(lambda triplet: triplet.group().lower(), url)))
    return frozenset(forms)


@functools.lru_cache(maxsize=4096)
def _found_forms(secret: str) -> frozenset[str]:
    forms = _written_forms(secret)
    return forms | {_json_escaped(form) for form in forms}


def _occurrences(text: str, form: str):
    start = text.find(form)
    while start != -1:
        yield start
        start = text.find(form, start + 1)


def _cut_prefix(text: str, secret: str) -> int:
    """The length of the longest start of ``secret``, shorter than all of it, that ``text`` ends with."""
    return next((n for n in range(min(len(secret) - 1, len(text)), 0, -1) if text.endswith(secret[:n])), 0)


def escape_control(text: str) -> str:
    """``text`` with line breaks and other control characters written as escapes, so it prints as one literal line."""
    return _CONTROL_CHARS.sub(lambda char: char.group().encode("unicode_escape").decode("ascii"), text)


def mask_secret_values(value: Any) -> Any:
    """``value`` with every string in it, including those nested in dicts and lists, passed through ``mask_secrets``."""
    if isinstance(value, str):
        return f"{SENSITIVE_PREFIX}{MASK}" if value.startswith(SENSITIVE_PREFIX) else mask_secrets(value)
    if isinstance(value, dict):
        return {key: mask_secret_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_secret_values(item) for item in value]
    return value


def mask_secret_url_params(text: str, value_pattern: re.Pattern[str], mask: Callable[[re.Match[str]], str]) -> str:
    """``text`` with the value of each secret-named ``name=value`` parameter after ``?``, ``&``, ``;`` or ``#`` (a
    fragment, where an OAuth implicit flow returns its token) replaced by ``mask(value)``, ``value`` being where
    ``value_pattern`` matches at the value's start. The search goes on inside the value of a parameter that names no
    secret, so ``#tab=1?token=x`` and ``?next=${A:-?token=x}`` still find ``token``."""
    parts: list[str] = []
    done = pos = 0
    while key := _PARAM_KEY.search(text, pos):
        pos = key.end()
        if is_secret_name(unquote(key.group(1))) and (value := value_pattern.match(text, pos)):
            parts += (text[done:pos], mask(value))
            done = pos = value.end()
    return "".join(parts) + text[done:]


_held_records: ContextVar[list | None] = ContextVar("_held_records", default=None)


@contextmanager
def holding_logs_for_secret(name: str | None):
    """Get Text logs what it read before store_as registers it; hold those lines until then."""
    held: list[logging.LogRecord] = []
    token = _held_records.set(held) if is_secret_name(name) else None
    try:
        yield
    finally:
        if token is not None:
            _held_records.reset(token)
        for record in held:
            logging.getLogger(record.name).handle(record)


_TRACEBACK_FORMATTER = logging.Formatter()


class SecretMaskingFilter(logging.Filter):
    """On the logger, so every handler gets masked lines; it renders the traceback itself so no handler sees raw exc_info."""

    def filter(self, record):
        held = _held_records.get()
        if held is not None:
            held.append(record)
            return False
        record.msg = mask_secrets(record.getMessage())
        record.args = None
        if record.exc_info:
            record.exc_text = _TRACEBACK_FORMATTER.formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = mask_secrets(record.exc_text)
        if record.stack_info:
            record.stack_info = mask_secrets(record.stack_info)
        return True


class SensitiveDataFormatter(logging.Formatter):
    def format(self, record):
        return mask_secrets(super().format(record))


class TextLogFormatter(SensitiveDataFormatter):
    """For line-oriented log files: a message cannot break its line and fake another record."""

    def formatMessage(self, record):
        record.message = escape_control(record.message)
        return super().formatMessage(record)


logging_manager = LoggingManager()
internal_logger = logging_manager.get_internal_logger()
execution_logger = logging_manager.get_execution_logger()


# SessionLoggerAdapter
class SessionLoggerAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        extra = self.extra if isinstance(self.extra, dict) else {}
        session_id = extra.get("session_id", "unknown")
        kwargs.setdefault("extra", {})
        kwargs["extra"]["session_id"] = session_id
        return msg, kwargs

class LogCaptureBuffer(logging.Handler):
    """
    Custom log handler to capture logs emitted during keyword execution.
    """
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def clear(self):
        self.records.clear()

    def get_records(self):
        return self.records


# LoggerContext
class LoggerContext:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.original_execution_logger = execution_logger
        self.original_internal_logger = internal_logger

    def __enter__(self) -> Tuple[logging.LoggerAdapter, logging.LoggerAdapter]:
        session_execution_logger = SessionLoggerAdapter(
            self.original_execution_logger, {"session_id": self.session_id})
        session_internal_logger = SessionLoggerAdapter(
            self.original_internal_logger, {"session_id": self.session_id})
        return session_execution_logger, session_internal_logger

    def __exit__(self, exc_type, exc_value, traceback):
        """
        No-op implementation of the __exit__ method.
        This method is required to complete the context management protocol,
        but no cleanup actions are needed for this context manager.
        """
        pass

def create_file_handler(path, log_level, formatter=None, use_sensitive=False):
    handler = RotatingFileHandler(
        path, maxBytes=10 * 1024 * 1024, backupCount=10)
    if use_sensitive:
        handler.setFormatter(TextLogFormatter('%(asctime)s - %(levelname)s - %(message)s'))
    else:
        handler.setFormatter(formatter or LOG_FORMATTER)
    handler.setLevel(log_level)
    return handler

LOG_FORMATTER = TextLogFormatter(
    "%(levelname)s | %(asctime)s | %(name)s:%(funcName)s:%(lineno)d | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)


def initialize_handlers(config):
    """
    Initialize logging handlers. Accepts either a full Config or a LoggingConfig.
    """
    logging_manager.initialize_handlers(config)

def shutdown_logging():
    try:
        disable_logger()
        stop_listeners()
        wait_for_threads()
        run_shutdown_hooks()
        clear_queues()
        internal_logger.debug("Logging shutdown completed")
    except Exception as e:
        internal_logger.exception(f"Shutdown error: {e}")


def disable_logger():
    """Disables the root logger."""
    logging.getLogger().disabled = True


def stop_listeners():
    """Stops user and internal listeners."""
    logging_manager.stop_listeners()


def wait_for_threads():
    """Waits for listener threads to terminate with a timeout."""
    timeout = 2.0
    start_time = time.time()
    while time.time() - start_time < timeout:
        if not is_thread_alive(logging_manager.internal_listener):
            return
        time.sleep(0.1)
    check_thread_status()


def is_thread_alive(listener):
    """Checks if a listener's thread is alive."""
    return listener is not None and listener._thread and listener._thread.is_alive()


def check_thread_status():
    if is_thread_alive(logging_manager.internal_listener):
        internal_logger.warning("internal_listener thread did not terminate")


_shutdown_hooks: list[Callable[[], None]] = []


def on_shutdown(hook: Callable[[], None]) -> None:
    """Run ``hook`` when logging shuts down, after the listeners stop: a report writer flushes its files there."""
    _shutdown_hooks.append(hook)


def run_shutdown_hooks():
    for hook in _shutdown_hooks:
        try:
            hook()
        except Exception as e:
            internal_logger.exception(f"Error in a logging shutdown hook: {e}")


def clear_queues():
    log_queue = logging_manager.internal_log_queue
    while not log_queue.empty():
        try:
            log_queue.get_nowait()
        except queue.Empty:
            break


atexit.register(shutdown_logging)

# Dynamic Reconfiguration


def reconfigure_logging(config):
    internal_logger.debug("Reconfiguring logging due to config change")
    initialize_handlers(config)


def quiet_console_logs():
    """
    Raise the console handlers to WARNING so teardown records can no longer
    reach the terminal once the result printer has rendered its final summary.
    File handlers keep their configured levels and still record everything.
    """
    logging_manager.internal_console_handler.setLevel(logging.WARNING)


def silence_console_logs():
    """Write no log record to the terminal; file handlers still get every record.

    A device of a pool run uses this: several processes share one terminal, and the pool's own view shows their runs."""
    logging_manager.internal_logger.removeHandler(logging_manager.internal_console_handler)
    logging_manager.execution_logger.addHandler(logging.NullHandler())


def decouple_console_logs():
    """Write console records from a background thread, so an unread stderr cannot block the logger."""
    manager = logging_manager
    if manager.internal_listener is not None:
        return
    # shortcut: the queue is unbounded, so records pile up in memory while stderr
    # goes unread; bound it if a long-lived server ever logs enough to matter.
    manager.internal_logger.removeHandler(manager.internal_console_handler)
    manager.internal_logger.addHandler(QueueHandler(manager.internal_log_queue))
    manager.internal_listener = QueueListener(
        manager.internal_log_queue,
        manager.internal_console_handler,
        respect_handler_level=True,
    )
    manager.internal_listener.start()


def drain_console_logs() -> bool:
    """Stop the decoupled listener; False when it is still blocked on a full stderr."""
    listener = logging_manager.internal_listener
    thread = getattr(listener, "_thread", None)
    logging_manager.stop_listeners()
    return thread is None or not thread.is_alive()


def console_logs_to_stderr():
    """Write console log records to stderr, so stdout carries only run progress lines."""
    logging_manager.internal_console_handler.console = Console(stderr=True)


def restore_console_logs():
    """
    Restore console handler levels (used when a new live render starts so
    mid-run records are visible on the console again).
    """
    logging_manager.internal_console_handler.setLevel(internal_logger.level)


__all__ = ["internal_logger","execution_logger",
           "reconfigure_logging", "quiet_console_logs", "restore_console_logs", "console_logs_to_stderr",
           "decouple_console_logs", "drain_console_logs",
           "LoggerContext", "SessionLoggerAdapter"]
