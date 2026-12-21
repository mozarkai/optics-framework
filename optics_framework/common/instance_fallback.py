import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Generic, List, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

T = TypeVar("T")


class InstanceFallback(BaseModel, Generic[T]):
    """Manages fallback instances for dynamic method invocation."""
    instances: List[T] = Field(default_factory=list)
    current_instance: Optional[T] = None
    session_ended: bool = False
    on_end: List[weakref.WeakMethod] = Field(default_factory=list, repr=False)

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def __init__(self, instances: List[T], **data):
        super().__init__(instances=instances, **data)
        self.current_instance = instances[0] if instances else None

    @property
    def active_instance(self) -> Optional[T]:
        """The concrete instance currently in play.

        Prefers ``current_instance`` (the one the last fallback call selected), falling
        back to the first configured instance, or ``None`` when there are none. Callers
        that need a real attribute off the wrapped source (e.g. ``REQUIRED_DRIVER_TYPE``
        or ``driver``) must go through this -- reading such an attribute off the wrapper
        directly would be intercepted by ``__getattr__`` and returned as a callable.
        """
        return self.current_instance or (self.instances[0] if self.instances else None)

    @contextmanager
    def routed_to(self, instance: T | None) -> Iterator[None]:
        """Send the calls made inside the block to ``instance`` alone, when it is one of these."""
        configured = self.instances
        if any(candidate is instance for candidate in configured):
            self.instances = [instance]
        try:
            yield
        finally:
            if not self.session_ended:
                self.instances = configured

    def when_ended(self, release: Callable[[], None]) -> None:
        """Call the bound method ``release`` when the session ends while its object lives, so what that object built from these instances goes too."""
        self.on_end = [ref for ref in self.on_end if ref() is not None]
        self.on_end.append(weakref.WeakMethod(release))

    def end_session(self) -> None:
        """Let go of every instance when what they serve has ended; a call after this raises E0106 instead of passing as a no-op."""
        self.session_ended = True
        self.instances = []
        self.current_instance = None
        for ref in self.on_end:
            release = ref()
            if release is not None:
                release()
        self.on_end = []

    def call_with_instance(self, attr: str, *args: Any, **kwargs: Any) -> tuple[Optional[T], Any]:
        """Call ``attr`` on the first instance that answers, returning ``(instance, result)``."""
        if self.session_ended:
            raise OpticsError(Code.E0106, message=f"'{attr}' was called after its session ended.")
        instances = list(self.instances)
        if not instances:
            internal_logger.warning(
                f"Attempted to call '{attr}' but no valid instances exist.")
            return None, None
        last_exception: Optional[Exception] = None
        last_index = len(instances) - 1
        for index, instance in enumerate(instances):
            if self.session_ended:
                raise OpticsError(Code.E0106, message=f"'{attr}' was called after its session ended.")
            self.current_instance = instance
            try:
                method = getattr(instance, attr)
                return instance, method(*args, **kwargs)
            except Exception as e:
                last_exception = e
                name = type(instance).__name__
                if index < last_index:
                    internal_logger.warning(
                        f"'{attr}' failed on {name}; trying next instance: {e}")
                else:
                    internal_logger.error(
                        f"Error calling '{attr}' on {name}: {e}")
        self.current_instance = None
        if last_exception:
            raise last_exception
        raise AttributeError(
            f"Attribute '{attr}' not found in fallback instances.")

    def __getattr__(self, attr):
        def fallback_method(*args, **kwargs):
            _, result = self.call_with_instance(attr, *args, **kwargs)
            return result
        return fallback_method
