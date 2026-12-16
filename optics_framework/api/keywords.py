"""The one place a session's keywords are built, so every entry point gets the same keywords wired the same way."""
import functools
import inspect
from contextvars import ContextVar
from dataclasses import dataclass
from types import MethodType
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.app_management import AppManagement
from optics_framework.api.audio_keyword import AudioKeyword
from optics_framework.api.flow_control import FlowControl
from optics_framework.api.verifier import Verifier
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common import fallback, test_context
from optics_framework.common.agent_core import is_read_only
from optics_framework.common.runner.keyword_register import KeywordRegistry
from optics_framework.common.runner.step_params import public_params
from optics_framework.common.session_manager import Session

DEVICE_KEYWORD_SOURCES = (ActionKeyword, AppManagement, Verifier, AudioKeyword)
KEYWORD_SOURCES = (*DEVICE_KEYWORD_SOURCES, FlowControl)
# A keyword of these classes acts on the device unless its name says that it reads. The two tables hold the keywords that do not fit their class.
ACTING_SOURCES = (ActionKeyword, AppManagement)
ACTS_ALSO = frozenset({"invoke_api", "speak", "start_assistant", "dial", "answer_call", "end_call", "send_tones"})
ACTS_NOT = frozenset({"sleep", "initialise_setup", "wait_for_download", "wait_for_response"})


def acts(name: str, source: type) -> bool:
    """True for a keyword that changes what the device does, so the sound after it is the sound to judge."""
    if name in ACTS_ALSO:
        return True
    return issubclass(source, ACTING_SOURCES) and not is_read_only(name) and name not in ACTS_NOT


# A keyword that calls another keyword, such as a dropdown that presses, is one step with one start.
_in_step: ContextVar[bool] = ContextVar("in_step", default=False)


class _Acting:
    """An acting keyword that tells the run's timeline when it starts; a retry and a popup rule's module do not."""

    def __init__(self, method: Callable[..., Any], session: Session) -> None:
        functools.update_wrapper(self, method)
        self._method, self._session = method, session

    @property
    def __self__(self) -> Any:
        return self._method.__self__

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if _in_step.get():
            return self._method(*args, **kwargs)
        if not fallback.retrying() and not test_context.popup_working.get():
            self._session.group.timeline.acted()
        token = _in_step.set(True)
        try:
            return self._method(*args, **kwargs)
        finally:
            _in_step.reset(token)


def _listens(session: Session) -> bool:
    """True when a device of the session's run records sound, so its acting steps must be on the timeline."""
    group = getattr(session, "group", session)
    parts = (session, group, *getattr(group, "devices", {}).values())
    return any(getattr(part, "audio", None) is not None for part in parts)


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
    audio_keyword: Optional[AudioKeyword] = None


# One built keyword set per session: optics serve and MCP call execute_keyword per request, and
# rebuilding every keyword object (constructors, strategy managers, registry) dominated fast
# keywords. The set is stored on the session itself, so it dies with the session; an external
# weak-key map would never release it, because the set (FlowControl, _Acting) points back here.
_CACHE_ATTR = "_built_keywords"


def _cached_keywords(session: Session, device: bool) -> Optional[Keywords]:
    by_device = getattr(session, _CACHE_ATTR, None)
    return by_device.get(device) if isinstance(by_device, dict) else None


def _remember_keywords(session: Session, device: bool, keywords: Keywords) -> None:
    try:
        by_device = getattr(session, _CACHE_ATTR, None)
        if not isinstance(by_device, dict):
            by_device = {}
            setattr(session, _CACHE_ATTR, by_device)
        by_device[device] = keywords
    except (AttributeError, TypeError):  # a session stand-in that cannot hold it builds fresh, as before
        pass


def build_keywords(
    session: Session, device: bool = True, popups: Optional[PopupRun] = None, heals: Optional[HealRecord] = None,
) -> Keywords:
    """Register the API classes; without ``device`` only FlowControl. A popup rule's module runs through this FlowControl.

    A runner passes its run's ``popups`` and ``heals`` records; without them the keywords keep their own.
    A session built before reuses its keyword objects; only the records are refreshed, and the
    heal history starts empty again, as a fresh build would leave it. That refresh assumes the
    caller serializes execution on the session (execute_keyword builds inside request_lock);
    the runner and live build once, before anything runs.
    """
    cached = _cached_keywords(session, device)
    if cached is not None:
        _refresh_records(cached, popups, heals)
        return cached
    keywords = _build_keywords(session, device, popups, heals)
    _remember_keywords(session, device, keywords)
    return keywords


def _refresh_records(keywords: Keywords, popups: Optional[PopupRun], heals: Optional[HealRecord]) -> None:
    """Point a reused set at this call's popup/heal records, with an empty heal history."""
    action = keywords.action_keyword
    if action is None:
        return
    if popups is not None:
        action._popups = popups
    if heals is not None:
        action._heals = heals
    action._recent_steps.clear()


def _build_keywords(
    session: Session, device: bool, popups: Optional[PopupRun], heals: Optional[HealRecord],
) -> Keywords:
    registry = KeywordRegistry()
    action_keyword = app_management = verifier = audio_keyword = None
    if device:
        action_keyword = session.optics.build(ActionKeyword)
        app_management = session.optics.build(AppManagement)
        verifier = session.optics.build(Verifier)
        verifier._popup_step = action_keyword._assert_step
        if popups is not None:
            action_keyword._popups = popups
        if heals is not None:
            action_keyword._heals = heals
        audio_keyword = session.optics.build(AudioKeyword)
        for instance in (action_keyword, app_management, verifier, audio_keyword):
            registry.register(instance)
    flow_control = FlowControl(
        session=session,
        keyword_map=registry.keyword_map,
        device_keywords=frozenset() if device else device_keyword_names(),
    )
    registry.register(flow_control)
    if action_keyword is not None:
        action_keyword._module_runner = flow_control.execute_module
    if _listens(session):
        for name, method in registry.keyword_map.items():
            if acts(name, type(method.__self__)):
                registry.keyword_map[name] = _Acting(method, session)
                # On the object too, so a call from Python (the Optics class) marks the timeline as a step of a suite does.
                setattr(method.__self__, name, registry.keyword_map[name])
    return Keywords(registry.keyword_map, flow_control, action_keyword, app_management, verifier, audio_keyword)


def device_keyword_names() -> frozenset[str]:
    """Public method names on device-requiring keyword classes."""
    return frozenset(
        name
        for cls in DEVICE_KEYWORD_SOURCES
        for name, _ in inspect.getmembers(cls, predicate=inspect.isfunction)
        if not name.startswith("_")
    )


class KeywordParameter(BaseModel):
    name: str
    type: str
    default: Any = None
    required: bool = False
    variadic: bool = False


class KeywordInfo(BaseModel):
    keyword: str
    keyword_slug: str
    description: str
    parameters: List[KeywordParameter]
    # Lets a client offer store_as only where there is a value to keep.
    returns: bool = True
    deprecated: bool = False


def _humanize_keyword(name: str) -> str:
    """Convert a snake_case method name into a human-friendly title.

    Examples:
      press_element -> Press Element
      get_driver_session_id -> Get Driver Session Id
    """
    # Replace underscores with spaces, split on spaces and capitalize each word
    parts = [p for p in name.replace("_", " ").split(" ") if p]
    return " ".join(p.capitalize() for p in parts)


def _get_keyword_parameters(meth: Callable[..., Any]) -> List[KeywordParameter]:
    """Extract parameter info from a method signature."""
    params = []
    for param in public_params(meth):
        pname = param.name
        if pname == "self":
            continue
        param_type = (
            str(param.annotation)
            if param.annotation != inspect.Parameter.empty
            else "Any"
        )
        default = (
            param.default
            if param.default != inspect.Parameter.empty
            else None
        )
        params.append(
            KeywordParameter(
                name=pname, type=param_type, default=default,
                required=param.default is inspect.Parameter.empty and param.kind is not param.VAR_POSITIONAL,
                variadic=param.kind is param.VAR_POSITIONAL,
            )
        )
    return params

def _extract_keywords_from_class(cls) -> List[KeywordInfo]:
    """Extract keyword info from a class."""
    keywords = []
    for meth_name, meth in inspect.getmembers(cls, predicate=inspect.isfunction):
        if meth_name.startswith(("_", "test")):
            continue
        sig = inspect.signature(meth)
        params = _get_keyword_parameters(meth)
        doc = inspect.getdoc(meth) or ""
        keywords.append(
            KeywordInfo(
                keyword=_humanize_keyword(meth_name),
                keyword_slug=meth_name,
                description=doc,
                parameters=params,
                returns=sig.return_annotation not in (None, type(None), "None"),
                deprecated=".. deprecated::" in doc,
            )
        )
    return keywords

def discover_keywords() -> List[KeywordInfo]:
    """Every keyword a session runs, read from the classes ``build_keywords`` registers."""
    return [info for cls in KEYWORD_SOURCES for info in _extract_keywords_from_class(cls)]
