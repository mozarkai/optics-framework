"""The one place a session's keywords are built, so every entry point gets the same keywords wired the same way."""
import functools
import inspect
from dataclasses import dataclass
from types import MethodType
from typing import Any, Callable, Dict, Optional

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.app_management import AppManagement
from optics_framework.api.flow_control import FlowControl
from optics_framework.api.verifier import Verifier
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.runner.keyword_register import KeywordRegistry
from optics_framework.common.session_manager import Session

KEYWORD_SOURCES = (ActionKeyword, AppManagement, Verifier, FlowControl)
DEVICE_KEYWORD_SOURCES = tuple(
    cls for cls in KEYWORD_SOURCES if "driver" in getattr(cls, "REQUIRES", ())
)


def keyword_shapes() -> Dict[str, Callable[..., Any]]:
    """Every keyword with the signature a session gives it and no session behind it, for a dry run, which calls none."""
    return {
        name: MethodType(function, source)
        for source in KEYWORD_SOURCES
        for name, function in inspect.getmembers(source, inspect.isfunction)
        if not name.startswith("_")
    }


@dataclass
class Keywords:
    keyword_map: Dict[str, Callable[..., Any]]
    flow_control: FlowControl
    action_keyword: Optional[ActionKeyword] = None
    app_management: Optional[AppManagement] = None
    verifier: Optional[Verifier] = None


def session_capabilities(session: Optional[Session]) -> frozenset[str]:
    """Capabilities currently active on ``session``."""
    caps: set[str] = set()
    if session is not None and getattr(session, "driver", True) is not None:
        caps.add("driver")
    return frozenset(caps)


@functools.lru_cache(maxsize=4)
def _keyword_requirements_for(sources: tuple[type, ...]) -> dict[str, tuple[str, ...]]:
    """Compute slug -> required capability tuple for a fixed tuple of keyword source classes."""
    reqs: dict[str, tuple[str, ...]] = {}
    for cls in sources:
        requires = tuple(getattr(cls, "REQUIRES", ()))
        for name, _ in inspect.getmembers(cls, predicate=inspect.isfunction):
            if not name.startswith("_"):
                reqs[name] = requires
    return reqs


def keyword_requirements() -> dict[str, tuple[str, ...]]:
    """Map each public keyword method slug to its required session capabilities."""
    return _keyword_requirements_for(KEYWORD_SOURCES)


def device_keyword_names() -> frozenset[str]:
    """Public method names on keyword classes that require a device driver."""
    return frozenset(
        name for name, reqs in keyword_requirements().items() if "driver" in reqs
    )


def missing_capability(
    keyword: str,
    session: Optional[Session],
    *,
    capabilities: Optional[frozenset[str]] = None,
) -> Optional[str]:
    """Return the first required capability absent from ``session`` for ``keyword``, else None."""
    slug = "_".join(keyword.split()).lower()
    reqs = keyword_requirements().get(slug, ())
    if not reqs:
        return None
    active = session_capabilities(session) if capabilities is None else capabilities
    return next((cap for cap in reqs if cap not in active), None)


def missing_capability_error(keyword: str, capability: str) -> OpticsError:
    """Build an E0104 OpticsError for a keyword whose required capability is absent."""
    if capability == "driver":
        return OpticsError(
            Code.E0104,
            message=f"'{keyword}' needs an enabled driver in config.yaml's driver_sources.",
        )
    return OpticsError(
        Code.E0104,
        message=f"'{keyword}' needs '{capability}' enabled in config.yaml.",
    )


def _check_missing_capability(
    keyword: str,
    session: Optional[Session],
    *,
    capabilities: Optional[frozenset[str]] = None,
) -> Optional[OpticsError]:
    cap = missing_capability(keyword, session, capabilities=capabilities)
    return missing_capability_error(keyword, cap) if cap is not None else None


def build_keywords(session: Session, device: Optional[bool] = None) -> Keywords:
    """Register keyword classes whose ``REQUIRES`` capabilities are active on ``session``."""
    active = set(session_capabilities(session))
    if device is True:
        active.add("driver")
    elif device is False:
        active.discard("driver")
    active_frozen = frozenset(active)

    registry = KeywordRegistry()
    built: dict[type, Any] = {}
    for cls in (ActionKeyword, AppManagement, Verifier):
        if set(getattr(cls, "REQUIRES", ())).issubset(active_frozen):
            instance = session.optics.build(cls)
            built[cls] = instance
            registry.register(instance)

    action_keyword = built.get(ActionKeyword)
    app_management = built.get(AppManagement)
    verifier = built.get(Verifier)
    if action_keyword is not None and verifier is not None:
        verifier._popup_step = action_keyword._assert_step

    def _checker(kw: str) -> Optional[OpticsError]:
        return _check_missing_capability(kw, session, capabilities=active_frozen)

    flow_control = FlowControl(
        session=session,
        keyword_map=registry.keyword_map,
        missing_capability=_checker,
    )
    registry.register(flow_control)
    if action_keyword is not None:
        action_keyword._module_runner = flow_control.execute_module
    return Keywords(registry.keyword_map, flow_control, action_keyword, app_management, verifier)
