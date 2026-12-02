import logging
import queue
import time
import re
import atexit
import functools
import itertools
import json
import threading
import urllib.parse
from collections.abc import Callable, Collection
from contextlib import contextmanager
from contextvars import ContextVar
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from rich.console import Console
from rich.logging import RichHandler
from pydantic import BaseModel
from typing import Any, Optional, Tuple
from pathlib import Path

SENSITIVE_PREFIX = "@:"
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
_QUERY_PARAM = re.compile(r"([?&;]([^=&;?\s'\"<>]+)=)([^&\s'\"<>#]+)")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]")


# Fixed-width lookarounds only, so a long name cannot make the match backtrack.
_WORD_BOUNDARY = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")


def is_secret_name(name: str | None) -> bool:
    if not name:
        return False
    # Splits camelCase, acronym runs (APIToken) and letters from digits (password1).
    split = re.sub(_WORD_BOUNDARY, "_", name)
    words = re.split(r"[^a-z0-9]+", split.lower())
    return any(word in SECRET_NAME_WORDS for word in words)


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
    return "****" if is_secret_entry(name, value) else value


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
    _process_order = _ordered_forms({*_config_secrets, *_unscoped_secrets})


# How XML/HTML may write each character that page sources escape; ``&`` and ``<`` are always escaped. Android's
# KXmlSerializer writes a tab, line feed or carriage return in an attribute as a character reference.
_XML_REFS: dict[str, tuple[str, ...]] = {
    '"': ('"', "&quot;", "&#34;"),
    "'": ("'", "&apos;", "&#39;", "&#x27;"),
    ">": (">", "&gt;"),
    "\t": ("\t", "&#9;", "&#x9;"),
    "\n": ("\n", "&#10;", "&#xA;", "&#xa;"),
    "\r": ("\r", "&#13;", "&#xD;", "&#xd;"),
}
_XML_SPECIAL = frozenset("&<" + "".join(_XML_REFS))
_PERCENT_TRIPLET = re.compile(r"%[0-9A-F]{2}")


def _xml_forms(secret: str) -> set[str]:
    if _XML_SPECIAL.isdisjoint(secret):
        return set()
    base = secret.replace("&", "&amp;").replace("<", "&lt;")
    present = [char for char in _XML_REFS if char in base]
    forms = set()
    for choice in itertools.product(*(_XML_REFS[char] for char in present)):
        form = base
        for char, written in zip(present, choice):
            form = form.replace(char, written)
        forms.add(form)
    return forms


def _repr_forms(secret: str) -> set[str]:
    # repr escapes ``'`` only when the whole text also holds ``"``, so a secret inside a larger repr may be
    # written either way; the trailing ``"`` forces the escaped spelling.
    return {repr(secret)[1:-1], repr(secret + '"')[1:-2]}


def _url_forms(secret: str) -> set[str]:
    try:
        encoded = (urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret, safe=""))
    except UnicodeEncodeError:  # a lone surrogate has no UTF-8 bytes, so no URL can carry it
        return set()
    # RFC 3986 treats %2f and %2F alike; only the hex digits are lowered, so literal letters still match exactly.
    return {form for quoted in encoded for form in (quoted, _PERCENT_TRIPLET.sub(lambda m: m[0].lower(), quoted))}


@functools.lru_cache(maxsize=1024)
def _written_forms(secret: str) -> frozenset[str]:
    """``secret`` as page sources, JSON bodies, reprs and URLs write it, so masking catches its escaped copies too.

    A value with ``&``, ``<``, a quote, a backslash, a control character or a space is not written raw in XML,
    HTML, JSON, a repr or a URL: ``R&D-2026`` is ``R&amp;D-2026`` in an Android or browser page source, so a
    plain replace leaves it readable.
    """
    return frozenset({
        secret,
        *_xml_forms(secret),
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        *_repr_forms(secret),
        *_url_forms(secret),
    })


@functools.lru_cache(maxsize=64)
def _merged_forms(session: frozenset[str], process: tuple[str, ...]) -> tuple[str, ...]:
    """The session's and the process's forms, longest first; cached, since both change far less often than logs are written."""
    return tuple(sorted({*_ordered_forms(session), *process}, key=len, reverse=True))


def _ordered_forms(secrets: Collection[str]) -> tuple[str, ...]:
    """Every written form of ``secrets``, longest first, so an escaped form masks whole before its raw prefix."""
    return tuple(sorted({form for secret in secrets for form in _written_forms(secret)}, key=len, reverse=True))


def is_secret_value(text: str) -> bool:
    """Whether ``text`` is marked secret inline (``@:``) or is a value registered as a secret."""
    return text.startswith(SENSITIVE_PREFIX) or text in (_active_secrets.get() or ())


def mask_secrets(text: str, extra: Collection[str] = ()) -> str:
    known = {*(_active_secrets.get() or ()), *filter(None, extra)}
    ordered = _merged_forms(frozenset(known), _process_order) if known else _process_order
    for secret in ordered:
        text = text.replace(secret, "****")
    text = _URL_PASSWORD.sub(r"\1****@", text)
    text = _QUERY_PARAM.sub(_mask_secret_param, text)
    # A marked value logged before its keyword registers it, or in a process that never does.
    return _INLINE_SECRET.sub(f"{SENSITIVE_PREFIX}****", text)


def escape_control(text: str) -> str:
    """``text`` with line breaks and other control characters written as escapes, so it prints as one literal line."""
    return _CONTROL_CHARS.sub(lambda char: char.group().encode("unicode_escape").decode("ascii"), text)


def mask_secret_values(value: Any) -> Any:
    """``value`` with every string in it, including those nested in dicts and lists, passed through ``mask_secrets``."""
    if isinstance(value, str):
        return f"{SENSITIVE_PREFIX}****" if value.startswith(SENSITIVE_PREFIX) else mask_secrets(value)
    if isinstance(value, dict):
        return {key: mask_secret_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_secret_values(item) for item in value]
    return value


def _mask_secret_param(param: re.Match[str]) -> str:
    return f"{param.group(1)}****" if is_secret_name(param.group(2)) else param.group(0)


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
