import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Generic, List, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

T = TypeVar("T")


_LAUNCH_METHODS = ("launch_app", "launch_other_app", "connect", "start_isolated_case")


def _session_survived(instance: object, attr: str, error: OpticsError) -> bool:
    # run_async also reports an operation exceeding its budget as E0102.
    if attr not in _LAUNCH_METHODS and isinstance(error.__cause__, TimeoutError):
        return True
    survived = getattr(type(instance), "_session_survived", None)
    if survived is None:
        return False
    try:
        return survived(instance, error)
    except Exception as predicate_error:
        internal_logger.debug("Could not check driver session: %s", predicate_error)
        return False


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)


def _driver_session_failure(instance: object, error: BaseException) -> bool | None:
    """Classify a failure using only the concrete driver's predicate.

    None means no recognized session error; False means the driver confirmed
    that the recognized error did not end its session.
    """
    recognizes = getattr(type(instance), "is_dead_session_error", None)
    if recognizes is None:
        return None
    recoverable = getattr(type(instance), "_recoverable_session_error", None)
    recovered = False
    for current in _exception_chain(error):
        try:
            matched = recognizes(current)
        except Exception as predicate_error:
            internal_logger.debug("Could not classify driver failure: %s", predicate_error)
            matched = False
        if matched:
            try:
                if recoverable is None or not recoverable(instance, current):
                    return True
                recovered = True
            except Exception as predicate_error:
                internal_logger.debug("Could not check driver session: %s", predicate_error)
                return True
    return False if recovered else None


def _unavailable_code(instance: object, attr: str, error: Exception) -> Code | None:
    if isinstance(error, OpticsError) and error.code == Code.E0102:
        return None if _session_survived(instance, attr, error) else error.code
    failed = _driver_session_failure(instance, error)
    if failed is False:
        return None
    if isinstance(error, OpticsError) and error.code == Code.E0106:
        return error.code
    return Code.E0106 if failed else None


class InstanceFallback(BaseModel, Generic[T]):
    """Manages fallback instances for dynamic method invocation."""
    instances: List[T] = Field(default_factory=list)
    current_instance: Optional[T] = None
    unavailable: dict[int, Code] = Field(default_factory=dict, exclude=True, repr=False)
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
        back to the first available instance, or ``None`` when there are none. Callers
        that need a real attribute off the wrapped source (e.g. ``REQUIRED_DRIVER_TYPE``
        or ``driver``) must go through this -- reading such an attribute off the wrapper
        directly would be intercepted by ``__getattr__`` and returned as a callable.
        """
        if self.current_instance is not None and id(self.current_instance) not in self.unavailable:
            return self.current_instance
        return next((instance for instance in self.instances if id(instance) not in self.unavailable), None)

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
        self.unavailable.clear()
        self.instances = []
        self.current_instance = None
        for ref in self.on_end:
            release = ref()
            if release is not None:
                release()
        self.on_end = []

    def _can_dispatch(self, instance: T, attr: str) -> bool:
        # A lost session may still own resources or be reopened by an explicit launch.
        return id(instance) not in self.unavailable or attr in _LAUNCH_METHODS or attr in ("terminate", "force_terminate_app")

    def _record_failure(self, instance: T, attr: str, error: Exception) -> None:
        code = _unavailable_code(instance, attr, error)
        if code is not None:
            self.unavailable[id(instance)] = code
            internal_logger.warning(
                f"Skipping {type(instance).__name__} for subsequent operations: {error}")
            return
        if attr in _LAUNCH_METHODS and isinstance(error, OpticsError) and error.code == Code.E0102:
            # The backend confirmed recovery even though navigation failed.
            self.unavailable.pop(id(instance), None)
        internal_logger.error(f"Error calling '{attr}' on {instance}: {error}")

    def __getattr__(self, attr):
        def fallback_method(*args, **kwargs):
            if self.session_ended:
                raise OpticsError(Code.E0106, message=f"'{attr}' was called after its session ended.")
            if not self.instances:
                internal_logger.warning(
                    f"Attempted to call '{attr}' but no valid instances exist.")
                return None
            last_exception = None
            for instance in self.instances:
                if not self._can_dispatch(instance, attr):
                    continue
                self.current_instance = instance
                try:
                    method = getattr(instance, attr)
                    result = method(*args, **kwargs)
                    if attr in _LAUNCH_METHODS:
                        self.unavailable.pop(id(instance), None)
                    return result
                except Exception as e:
                    last_exception = e
                    self._record_failure(instance, attr, e)
            self.current_instance = None
            if last_exception:
                raise last_exception
            raise OpticsError(self.unavailable[id(self.instances[-1])],
                              message=f"No instance can serve '{attr}' in this session.")
        return fallback_method
