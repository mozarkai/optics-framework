"""An attribute that holds what each thread last read, so one thread's read never replaces another's."""
import threading
from typing import Any


class PerThreadRead:
    """Each thread sees only the value it set itself, and ``None`` before it sets one.

    A page source parses each read into ``tree``/``root`` and then searches them. One source serves several
    threads (a keyword, and ``optics serve``'s workspace stream, which reads without ``keyword_lock``), so with
    a plain attribute a read on one thread could replace the tree another thread is still searching.
    """

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = f"_{name}_by_thread"

    def _reads(self, obj: Any) -> threading.local:
        return obj.__dict__.setdefault(self._name, threading.local())

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        if obj is None:
            return self
        return getattr(self._reads(obj), "value", None)

    def __set__(self, obj: Any, value: Any) -> None:
        self._reads(obj).value = value
