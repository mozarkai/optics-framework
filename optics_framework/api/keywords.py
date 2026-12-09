"""The one place a session's keywords are built, so every entry point gets the same keywords wired the same way."""
import inspect
from dataclasses import dataclass
from types import MethodType
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.app_management import AppManagement
from optics_framework.api.flow_control import FlowControl
from optics_framework.api.verifier import Verifier
from optics_framework.common.runner.keyword_register import KeywordRegistry
from optics_framework.common.session_manager import Session

DEVICE_KEYWORD_SOURCES = (ActionKeyword, AppManagement, Verifier)
KEYWORD_SOURCES = (*DEVICE_KEYWORD_SOURCES, FlowControl)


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


def build_keywords(session: Session, device: bool = True) -> Keywords:
    """Register the API classes; without ``device`` only FlowControl. A popup rule's module runs through this FlowControl."""
    registry = KeywordRegistry()
    action_keyword = app_management = verifier = None
    if device:
        action_keyword = session.optics.build(ActionKeyword)
        app_management = session.optics.build(AppManagement)
        verifier = session.optics.build(Verifier)
        verifier._popup_step = action_keyword._assert_step
        for instance in (action_keyword, app_management, verifier):
            registry.register(instance)
    flow_control = FlowControl(
        session=session,
        keyword_map=registry.keyword_map,
        device_keywords=frozenset() if device else device_keyword_names(),
    )
    registry.register(flow_control)
    if action_keyword is not None:
        action_keyword._module_runner = flow_control.execute_module
    return Keywords(registry.keyword_map, flow_control, action_keyword, app_management, verifier)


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


def _get_keyword_parameters(sig: inspect.Signature) -> List[KeywordParameter]:
    """Extract parameter info from a method signature."""
    params = []
    for pname, param in sig.parameters.items():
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
        params = _get_keyword_parameters(sig)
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
