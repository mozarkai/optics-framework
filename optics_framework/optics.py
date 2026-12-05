from __future__ import annotations
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import wraps
import inspect
import json
import os
from pathlib import Path
import re
from types import UnionType
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    ParamSpec,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)
import yaml
from optics_framework.common.logging_config import internal_logger
from optics_framework.common import fallback
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.config_handler import (
    ConfigHandler,
    DependencyConfig,
    config_from,
    load_project_yaml,
    parse_yaml,
    resolve_config_file,
)
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.session_manager import SessionManager
from optics_framework.api.keywords import KEYWORD_SOURCES, build_keywords
from optics_framework.common import utils
from optics_framework.common.models import (
    TemplateData,
    TestCaseNode,
    ModuleData,
    ElementData,
    ApiData,
    ErrorDefinitions,
    PopupRule,
    merge_popup_rules,
    parse_popup_rules,
)

T = TypeVar("T", bound=Callable[..., Any])
P = ParamSpec("P")
R = TypeVar("R")
Self = TypeVar("Self")

fallback_str = str | List[str]

try:
    from robot.api.deco import keyword, library  # type: ignore
except ImportError:

    def keyword(name: Optional[str] = None) -> Callable[[T], T]:
        def decorator(func: T) -> T:
            @wraps(func)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                return func(*args, **kwargs)

            return cast(T, wrapper)

        _ = name
        return decorator

    def library(scope: Optional[str] = None) -> Callable[[T], T]:
        def decorator(cls: T) -> T:
            return cls

        _ = scope
        return decorator


INVALID_SETUP = "Setup not complete. Call setup() first."


def _extract_fallback_keys(func: Callable[..., Any]) -> List[str]:
    type_hints = get_type_hints(func)
    return [
        k
        for k, v in type_hints.items()
        if v == fallback_str or v == Optional[fallback_str]
    ]


def _normalize_fallback_values(name: str, val: Any) -> List[str]:
    if val is None:
        return []
    if isinstance(val, list):
        if not val:
            raise ValueError(f"Empty list not allowed for parameter '{name}'")
        if not all(isinstance(x, str) for x in val):
            raise TypeError(f"Parameter '{name}' must be List[str], got mixed types")
        return val
    if isinstance(val, str):
        return [val]
    raise TypeError(f"Parameter '{name}' must be str or List[str], got {type(val)}")


def fallback_params(func: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        sig = inspect.signature(func)
        bound = sig.bind(self, *args, **kwargs)
        bound.apply_defaults()

        fallback_keys = _extract_fallback_keys(func)
        fallback_lists: Dict[str, List[str]] = {
            k: _normalize_fallback_values(k, bound.arguments[k])
            for k in fallback_keys
            if bound.arguments.get(k) is not None
        }
        non_fallback: Dict[str, Any] = {
            k: bound.arguments[k]
            for k in sig.parameters
            if k not in fallback_keys and k != "self"
        }
        keys = list(fallback_lists.keys())
        call_args = {k: v for k, v in bound.arguments.items() if k != "self"}
        element_pool = fallback_lists.get("element")

        def attempt(combo: tuple[str, ...]) -> Any:
            if element_pool and len(element_pool) > 1:
                fallback.bind_alternatives("element", element_pool)
            return func(self, **{**call_args, **dict(zip(keys, combo)), **non_fallback})

        return fallback.run([fallback_lists[k] for k in keys], attempt, func.__name__)

    return wrapper


@library(scope="GLOBAL")
class Optics:
    """
    A lightweight interface to interact with the Optics Framework.
    Provides direct access to app management, action, and verification keywords with a single setup
    method.
    Supports Robot Framework as a library when Robot Framework is installed.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """
        Initialize the Optics instance. Call setup() to configure the driver and sources.
        """
        self.config_handler: Optional[ConfigHandler] = None
        self.session_manager = SessionManager()
        self.config = None
        self.app_management = None
        self.action_keyword = None
        self.verifier = None
        self.session_id = None
        self.flow_control = None
        if config is not None:
            self.setup(config)

    def _parse_config_string(self, config_string: str) -> Dict[str, Any]:
        """
        Parse a JSON or YAML configuration string.
        """
        config_string = config_string.strip()
        try:
            if config_string.startswith(("{", "[")):
                return json.loads(config_string)
            else:
                return parse_yaml(config_string, "the config string")
        except (json.JSONDecodeError, yaml.YAMLError) as e:
            raise OpticsError(
                Code.E0503,
                message=f"Invalid configuration format: {e}",
                details={"exception": str(e)},
            )

    def _create_dependency_config(
        self, config_dict: Dict[str, Any]
    ) -> DependencyConfig:
        """
        Convert a dictionary to a DependencyConfig instance.

        Args:
            config_dict: Dictionary containing configuration (enabled, url, capabilities).

        Returns:
            DependencyConfig: Validated configuration object.
        """
        return DependencyConfig(
            enabled=config_dict.get("enabled", True),
            url=config_dict.get("url"),
            capabilities=config_dict.get("capabilities", {}),
        )

    def _process_config_list(
        self, config_list: List[Dict[str, Any]]
    ) -> List[Dict[str, DependencyConfig]]:
        """
        Convert a list of configuration dictionaries to a list of DependencyConfig dictionaries.

        Args:
            config_list: List of configuration dictionaries.

        Returns:
            List of dictionaries with DependencyConfig values.
        """
        return [
            {key: self._create_dependency_config(value)}
            for item in config_list
            for key, value in item.items()
        ]

    def _resolve_param(self, param: Any) -> Any:
        """
        If param is a string of the form ${...}, resolve it using session elements (with fallback).
        If the resolved value is a list, return the list (for fallback attempts). Otherwise, return as is.
        """
        var_name = utils.whole_var_name(param)
        if var_name is None:
            return [param]  # Always return as list for uniformity
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
        session = self.session_manager.sessions[self.session_id]
        if hasattr(session, "elements") and session.elements:
            values = session.elements.get_element(var_name)
            if values is None:
                raise ValueError(f"Element not found for variable: {param}")
            # If single value, wrap in list for fallback logic
            if isinstance(values, list):
                return values
            return [values]
        raise ValueError("Session does not have an elements store.")

    @keyword("Setup")
    def setup(
        self,
        config: str | Dict[str, Any] | None = None,
        driver_sources: Optional[List[Dict[str, Dict[str, Any]]]] = None,
        elements_sources: Optional[List[Dict[str, Dict[str, Any]]]] = None,
        image_detection: Optional[List[Dict[str, Dict[str, Any]]]] = None,
        text_detection: Optional[List[Dict[str, Dict[str, Any]]]] = None,
        execution_output_path_param: Optional[str] = None,
    ) -> None:
        """
        Configure the Optics Framework with required driver and element source settings.
        """
        config_data = self._extract_config_data(
            config,
            driver_sources,
            elements_sources,
            image_detection,
            text_detection,
            execution_output_path_param,
        )
        config_obj = config_from({k: v for k, v in config_data.items() if v is not None})
        self.config_handler = ConfigHandler(config_obj)
        self.config = config_obj
        self._initialize_session_and_keywords()

    def _extract_config_data(
        self,
        config: str | Dict[str, Any] | None,
        driver_sources: Optional[List[Dict[str, Dict[str, Any]]]],
        elements_sources: Optional[List[Dict[str, Dict[str, Any]]]],
        image_detection: Optional[List[Dict[str, Dict[str, Any]]]],
        text_detection: Optional[List[Dict[str, Dict[str, Any]]]],
        execution_output_path_param: Optional[str],
    ) -> Dict[str, Any]:
        """Every key of ``config`` (a config.yaml as a dict, JSON or YAML), or the deprecated source parameters."""
        if config is not None:
            if isinstance(config, str):
                parsed_config = self._parse_config_string(config)
            elif isinstance(config, dict):
                parsed_config = config
            else:
                raise OpticsError(
                    Code.E0503,
                    message="Config must be a string (JSON/YAML) or dictionary",
                )
            self._validate_required_keys(parsed_config)
            return {"execution_output_path": execution_output_path_param, **parsed_config}
        if driver_sources is not None and elements_sources is not None:
            internal_logger.warning(
                "Using deprecated parameter format. Consider migrating to the new config parameter."
            )
            return {
                "driver_sources": driver_sources,
                "elements_sources": elements_sources,
                "image_detection": image_detection,
                "text_detection": text_detection,
                "execution_output_path": execution_output_path_param,
            }
        raise ValueError(
            "Either 'config' parameter or legacy parameters ('driver_sources' and 'elements_sources') must be provided"
        )

    def discover_templates(self, project_path: str) -> TemplateData:
        """
        Discover all image templates in the project directory.

        :param project_path: The path to the project directory.

        :return: TemplateData containing image name to path mappings.
        :rtype: TemplateData
        """
        project_dir = Path(project_path)
        template_data = TemplateData()

        # Common image extensions
        image_extensions = {".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".tif"}

        # Recursively find all image files
        for image_file in project_dir.rglob("*"):
            if image_file.is_file() and image_file.suffix.lower() in image_extensions:
                template_data.add_template(image_file.name, str(image_file))
        return template_data

    def _initialize_session_and_keywords(self) -> None:
        """
        Initialize session and register keywords.
        """
        if self.config is None:
            raise ValueError(
                "Optics config is not set. Call setup() with a valid config before creating a session."
            )
        self.quit()
        try:
            self.session_id = self.session_manager.create_session(
                self.config,
                test_cases=TestCaseNode(name="default"),
                modules=ModuleData(),
                elements=ElementData(),
                apis=ApiData(),
                templates=self.discover_templates(self.config.project_path)
                if self.config.project_path
                else None,
            )
        except Exception as e:
            internal_logger.error(f"Failed to create session: {e}")
            raise ValueError(f"Failed to create session: {e}") from e

        session = self.session_manager.sessions[self.session_id]
        keywords = build_keywords(session)
        self.action_keyword = keywords.action_keyword
        self.app_management = keywords.app_management
        self.verifier = keywords.verifier
        self.flow_control = keywords.flow_control

    @keyword("Setup From File")
    def setup_from_file(self, config_file_path: str) -> None:
        """
        Configure the Optics Framework from a JSON or YAML configuration file.

        :param config_file_path: Path to the configuration file (JSON or YAML).
        :raises ValueError: If the file cannot be read or parsed.
        :raises FileNotFoundError: If the configuration file doesn't exist.
        """
        try:
            with open(config_file_path, "r", encoding="utf-8") as file:
                config_content = file.read()

            config = self._parse_config_string(config_content)
            self.setup(config=resolve_config_file(config, str(Path(config_file_path).absolute().parent)))

        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Configuration file not found: {config_file_path}"
            ) from exc
        except Exception as e:
            raise ValueError(
                f"Failed to read configuration file {config_file_path}: {e}"
            ) from e

    def _validate_required_keys(self, config: Dict[str, Any]) -> None:
        """
        Validate required configuration keys.

        Args:
            config: Configuration dictionary to validate.

        Raises:
            ValueError: If required keys are missing or invalid.
        """
        required_keys = ["driver_sources", "elements_sources"]

        for key in required_keys:
            if key not in config:
                raise ValueError(f"Missing required configuration key: {key}")

            if not isinstance(config[key], list):
                raise ValueError(f"Configuration key '{key}' must be a list")

    @keyword("Add Element")
    def add_element(self, name: str, value: Any) -> None:
        """Add or update an element in the current session."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
        session = self.session_manager.sessions[self.session_id]
        if hasattr(session, "elements") and session.elements:
            session.elements.add_element(name, value)
        else:
            raise ValueError("Session does not have an elements store.")

    @keyword("Get Element Value")
    def get_element_value(self, name: str) -> Any:
        """Get the value of an element by name from the current session."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
        session = self.session_manager.sessions[self.session_id]
        if hasattr(session, "elements") and session.elements:
            return session.elements.get_element(name)
        else:
            raise ValueError(f"Session does not have an element '{name}' stored.")

    @keyword("Add API")
    def add_api(self, api_data: str | dict) -> None:
        """Add or update an API definition in the current session by fully replacing session.apis."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
        session = self.session_manager.sessions[self.session_id]
        if isinstance(api_data, str):
            if not os.path.isabs(api_data):
                project_path = getattr(self.config, "project_path", None)
                if project_path:
                    api_data = os.path.join(project_path, api_data)
            if not os.path.exists(api_data):
                raise FileNotFoundError(f"API YAML file not found: {api_data}")
            try:
                data = load_project_yaml(api_data)
            except yaml.YAMLError as e:
                raise ValueError(f"Failed to parse API YAML file: {e}") from e
            api_data_content = data.get("api", data)
        elif isinstance(api_data, dict):
            api_data_content = api_data.get("api", api_data)
        else:
            raise ValueError("api_data must be a file path or a dictionary")
        session.apis = ApiData(**api_data_content)

    @keyword("Add Testcase")
    def add_testcase(self, testcase: Any) -> None:
        """Add or update a testcase in the current session."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
        session = self.session_manager.sessions[self.session_id]
        if hasattr(session, "test_cases"):
            session.test_cases = testcase
        else:
            raise ValueError("Session does not have a test_cases store.")

    @keyword("Add Module")
    def add_module(self, module_name: str, module_def: Any) -> None:
        """Add or update a module in the current session."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise OpticsError(Code.E0101, message=INVALID_SETUP)
        session = self.session_manager.sessions[self.session_id]
        if hasattr(session, "modules") and session.modules:
            session.modules.modules[module_name] = module_def
        else:
            raise ValueError("Session does not have a modules store.")

    @keyword("Add Error Definitions")
    def add_error_definitions(
        self,
        source: Dict[str, Dict[str, str]] | ErrorDefinitions,
    ) -> None:
        """Load user-defined error strings onto the active session.

        Accepts a raw dict ``{code: {match_string, description, severity}}`` or
        an :class:`ErrorDefinitions` model.  Repeated calls merge into the
        existing set (later additions overwrite same-code earlier entries).

        ``match_string`` is matched against on-screen text as a case-insensitive
        substring (not a regex).

        CSV loading is the responsibility of the runner/CLI layer; use the
        auto-discovered ``error_definitions.csv`` file in the project folder
        for that path.

        Required before :meth:`capture_and_detect` can return any matches.
        """
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise OpticsError(Code.E0101, message=INVALID_SETUP)
        session = self.session_manager.sessions[self.session_id]
        if session.error_definitions is None:
            session.error_definitions = ErrorDefinitions()

        if isinstance(source, ErrorDefinitions):
            raw = source.get_all()
        elif isinstance(source, dict):
            raw = source
        else:
            raise TypeError(
                "add_error_definitions: source must be a dict or ErrorDefinitions instance"
            )
        for code, meta in raw.items():
            session.error_definitions.add_error(
                code,
                match_string=meta.get("match_string", ""),
                description=meta.get("description", ""),
                severity=meta.get("severity", ""),
            )

    @keyword("Add Popup Rules")
    def add_popup_rules(self, rules: list[dict[str, Any] | PopupRule]) -> None:
        """Add popup rules to the active session; a rule replaces the earlier one of the same name."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise OpticsError(Code.E0101, message=INVALID_SETUP)
        config = self.session_manager.sessions[self.session_id].config
        config.popup_rules = merge_popup_rules(config.popup_rules, parse_popup_rules(rules, "add_popup_rules"))

    @keyword("Get Popup Events")
    def get_popup_events(self) -> List[Dict[str, Any]]:
        """The popups the guard inspected in this session, oldest first: the rule, action, verdict, ``popup_text`` and
        the saved evidence of each. A runner publishes these itself; this is for use without one."""
        return list(self._popup_run().events)

    @keyword("Get Popup Summary")
    def get_popup_summary(self) -> List[str]:
        """One line for each rule's handled, limit and stopped counts, then one for each unknown popup."""
        return self._popup_run().summary_lines()

    def _popup_run(self) -> PopupRun:
        if not self.action_keyword:
            raise OpticsError(Code.E0101, message=INVALID_SETUP)
        return self.action_keyword._popup_run()

    @keyword("Capture And Detect Errors")
    def capture_and_detect(
        self,
        context_label: str = "end_of_run",
        test_case: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Capture page source and run on-screen error detection.

        Returns a list of matched error dicts (may be empty). Each entry carries
        ``error_code``, ``matched_on`` (``"match_string"`` or ``"code"``),
        ``match_string``, ``description``, ``severity``, and
        ``detected_at=context_label``; the optional ``test_case`` argument adds a
        ``test_case`` field on each entry. Matching is case-insensitive substring
        matching (not regex).

        No files are written; the caller decides where the data lands.
        Wraps all driver I/O in try/except so a flaky session returns ``[]``
        instead of raising — this is a diagnostic primitive and must never
        break the surrounding workflow.
        """
        from optics_framework.common.strategies import StrategyManager
        from optics_framework.common.error_detection import (
            extract_visible_text,
            detect_errors_in_text,
        )

        if not self.session_id or self.session_id not in self.session_manager.sessions:
            return []
        session = self.session_manager.sessions[self.session_id]
        error_defs = getattr(session, "error_definitions", None)
        if not error_defs or not error_defs.get_all():
            return []
        try:
            sm = StrategyManager(
                session.optics.get_element_source(),
                session.optics.get_text_detection(),
                session.optics.get_image_detection(),
            )
            page_source, _ts = sm.capture_pagesource()
            searchable = extract_visible_text(page_source)
            return detect_errors_in_text(
                searchable,
                error_defs.get_all(),
                context_label=context_label,
                test_case=test_case,
            )
        except Exception as e:
            internal_logger.warning("capture_and_detect failed: %s", e)
            return []

    @keyword("Press Element With Index")
    @fallback_params
    def press_element_with_index(
        self,
        element: fallback_str,
        index: fallback_str = "0",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Press an element at a specific index."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.press_element(cast(str, element), index=cast(str, index), event_name=cast(Optional[str], event_name))

    @keyword("Quit")
    def quit(self) -> None:
        """Clean up session resources and terminate the session."""
        if self.session_id:
            try:
                self.session_manager.terminate_session(self.session_id)
                self.session_id = None
                self.app_management = None
                self.action_keyword = None
                self.verifier = None
                self.flow_control = None
            except Exception as e:
                internal_logger.error(
                    f"Failed to terminate session {self.session_id}: {e}"
                )

    def __enter__(self) -> "Optics":
        """Support for context manager to ensure cleanup."""
        return self

    def __exit__(
        self,
        exc_type: Optional[type],
        exc_value: Optional[Exception],
        traceback: Optional[object],
    ) -> None:
        """Clean up on context exit."""
        self.quit()


_UNSET = object()
_SDK_INTERNAL_KEYWORDS = frozenset({"execute_module", "initialise_setup"})
_PLAIN_METHODS = frozenset({
    "execute_main_script",
    "go_back",
    "rotate_device",
    "handle_dialogs",
    "get_dialog_message",
    "wait_for_download",
    "wait_for_response",
    "get_app_version",
    "get_logs",
    "capture_screenshot",
    "capture_pagesource",
    "run_loop",
    "condition",
    "evaluate",
    "date_evaluate",
})


@dataclass(frozen=True)
class _WrapperSpec:
    robot_name: Optional[str] = None
    rename: Mapping[str, str] = field(default_factory=dict)
    defaults: Mapping[str, Any] = field(default_factory=dict)
    keyword_only_after: Optional[str] = None
    plain_params: Optional[frozenset[str]] = None
    param_types: Mapping[str, Any] = field(default_factory=dict)
    return_type: Any = _UNSET
    adapt_kwargs: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None


def _normalize_aoi_value(val: Any, default: str) -> str:
    if val is not None and str(val).strip() not in ("", "None", "none"):
        return str(val)
    return default


def _normalize_press_element_aoi(args: Dict[str, Any]) -> Dict[str, Any]:
    return {
        **args,
        "aoi_x": _normalize_aoi_value(args.get("aoi_x"), "0"),
        "aoi_y": _normalize_aoi_value(args.get("aoi_y"), "0"),
        "aoi_width": _normalize_aoi_value(args.get("aoi_width"), "100"),
        "aoi_height": _normalize_aoi_value(args.get("aoi_height"), "100"),
    }


def _coerce_is_element_timeout(args: Dict[str, Any]) -> Dict[str, Any]:
    return {**args, "timeout": int(cast(str, args["timeout"]))}


def _coerce_background_seconds(args: Dict[str, Any]) -> Dict[str, Any]:
    return {**args, "seconds": str(args["seconds"])}


_AOI_OPTIONAL_TYPES: Mapping[str, Any] = {
    "aoi_x": Optional[fallback_str],
    "aoi_y": Optional[fallback_str],
    "aoi_width": Optional[fallback_str],
    "aoi_height": Optional[fallback_str],
}

_SDK_SPECS: Dict[str, _WrapperSpec] = {
    "press_element": _WrapperSpec(
        param_types=_AOI_OPTIONAL_TYPES,
        adapt_kwargs=_normalize_press_element_aoi,
    ),
    "detect_and_press": _WrapperSpec(
        robot_name="Detect and Press",
        defaults={"timeout": "10"},
    ),
    "close_and_terminate_app": _WrapperSpec(robot_name="Close and Terminate App"),
    "invoke_api": _WrapperSpec(
        robot_name="Invoke API",
        rename={"api_identifier": "api"},
    ),
    "launch_other_app": _WrapperSpec(rename={"app_name": "bundleid"}),
    "read_data": _WrapperSpec(
        rename={"input_element": "element", "file_path": "source"},
        param_types={"file_path": fallback_str},
    ),
    "assert_presence": _WrapperSpec(
        rename={"timeout_str": "timeout"},
        defaults={"timeout_str": "60"},
    ),
    "assert_visibility": _WrapperSpec(
        rename={"timeout_str": "timeout"},
        defaults={"timeout_str": "60"},
    ),
    "clear_element_text": _WrapperSpec(keyword_only_after="event_name"),
    "enter_number": _WrapperSpec(keyword_only_after="event_name"),
    "enter_text": _WrapperSpec(keyword_only_after="event_name"),
    "scroll_from_element": _WrapperSpec(
        defaults={"direction": "down", "scroll_length": "100"},
        keyword_only_after="event_name",
    ),
    "swipe_from_element": _WrapperSpec(
        defaults={"direction": "right", "swipe_length": "50"},
        keyword_only_after="event_name",
    ),
    "scroll": _WrapperSpec(defaults={"direction": "down"}),
    "scroll_until_element_appears": _WrapperSpec(
        defaults={"direction": "down", "timeout": "30"},
    ),
    "swipe_until_element_appears": _WrapperSpec(
        defaults={"direction": "down", "timeout": "30"},
    ),
    "upload_file": _WrapperSpec(plain_params=frozenset({"paths"})),
    "is_element": _WrapperSpec(
        param_types={"timeout": fallback_str},
        adapt_kwargs=_coerce_is_element_timeout,
    ),
    "send_app_to_background": _WrapperSpec(
        plain_params=frozenset({"seconds", "event_name"}),
        param_types={"seconds": str | float, "event_name": Optional[str]},
        adapt_kwargs=_coerce_background_seconds,
    ),
    "assert_equality": _WrapperSpec(
        param_types={"output": fallback_str, "expression": fallback_str},
    ),
    "launch_app": _WrapperSpec(return_type=Optional[str]),
    "get_logs": _WrapperSpec(return_type=List[Dict[str, str]]),
    "date_evaluate": _WrapperSpec(param_types={"param4": str}),
}


def _component_name(api_class: type) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", api_class.__name__).lower()


def _is_optional_str(hint: Any) -> bool:
    if get_origin(hint) not in (Union, UnionType):
        return False
    args = set(get_args(hint))
    return args == {str, type(None)}


def _sdk_annotation(hint: Any, plain: bool) -> Any:
    if plain or hint is inspect.Parameter.empty:
        return hint
    if hint is str:
        return fallback_str
    if _is_optional_str(hint):
        return Optional[fallback_str]
    return hint


def _is_fallback_annotation(annotation: Any) -> bool:
    return annotation == fallback_str or annotation == Optional[fallback_str]


def _reorder_keyword_only(
    params: List[inspect.Parameter], after_name: Optional[str]
) -> List[inspect.Parameter]:
    if not after_name or not any(p.name == after_name for p in params):
        return params
    anchor = next(p for p in params if p.name == after_name)
    reordered: List[inspect.Parameter] = []
    kw_only: List[inspect.Parameter] = []
    seen_kw_candidate = False
    for param in params:
        if param.name == after_name:
            continue
        if param.name == "self" or not seen_kw_candidate and param.default is inspect.Parameter.empty:
            reordered.append(param)
            continue
        if param.default is not inspect.Parameter.empty:
            seen_kw_candidate = True
            kw_only.append(param.replace(kind=inspect.Parameter.KEYWORD_ONLY))
        else:
            reordered.append(param)
    reordered.append(anchor)
    reordered.extend(kw_only)
    return reordered


def _build_sdk_signature(
    method: Callable[..., Any],
    hints: Dict[str, Any],
    spec: _WrapperSpec,
    all_plain: bool,
) -> tuple[inspect.Signature, Dict[str, Any], Dict[str, str]]:
    api_sig = inspect.signature(method)
    raw_params = _reorder_keyword_only(list(api_sig.parameters.values()), spec.keyword_only_after)
    sdk_params: List[inspect.Parameter] = []
    annotations: Dict[str, Any] = {}
    reverse_rename: Dict[str, str] = {}

    for param in raw_params:
        if param.name == "self":
            sdk_params.append(param)
            continue
        sdk_name = spec.rename.get(param.name, param.name)
        reverse_rename[sdk_name] = param.name
        plain = (
            all_plain
            or (spec.plain_params is not None and param.name in spec.plain_params)
            or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        )
        raw_hint = spec.param_types.get(param.name, hints.get(param.name, param.annotation))
        annotation = (
            raw_hint
            if param.name in spec.param_types
            else _sdk_annotation(raw_hint, plain)
        )
        default = spec.defaults.get(param.name, param.default)
        sdk_params.append(param.replace(name=sdk_name, default=default, annotation=annotation))
        if annotation is not inspect.Parameter.empty:
            annotations[sdk_name] = annotation

    return_annotation = (
        hints.get("return", api_sig.return_annotation)
        if spec.return_type is _UNSET
        else spec.return_type
    )
    if return_annotation is not inspect.Parameter.empty:
        annotations["return"] = return_annotation
    return inspect.Signature(sdk_params, return_annotation=return_annotation), annotations, reverse_rename


def _map_api_call_args(
    arguments: Mapping[str, Any],
    api_sig: inspect.Signature,
    reverse_rename: Mapping[str, str],
    adapt_kwargs: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]],
) -> tuple[list[Any], Dict[str, Any]]:
    sdk_to_api = {
        reverse_rename.get(key, key): value
        for key, value in arguments.items()
        if key != "self"
    }
    if adapt_kwargs is not None:
        sdk_to_api = adapt_kwargs(sdk_to_api)

    params = [p for p in api_sig.parameters.values() if p.name != "self"]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    if not has_varargs:
        return [], sdk_to_api

    pos_args: list[Any] = []
    kw_args: Dict[str, Any] = {}
    for param in params:
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            pos_args.extend(sdk_to_api[param.name])
        elif param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            pos_args.append(sdk_to_api[param.name])
        else:
            kw_args[param.name] = sdk_to_api[param.name]
    return pos_args, kw_args


def _build_sdk_wrapper(
    name: str,
    api_method: Callable[..., Any],
    component_name: str,
    facade_name: str,
) -> Callable[..., Any]:
    spec = _SDK_SPECS.get(name, _WrapperSpec())
    try:
        hints = get_type_hints(api_method)
    except Exception:
        hints = {}
    api_sig = inspect.signature(api_method)
    sdk_sig, annotations, reverse_rename = _build_sdk_signature(
        api_method, hints, spec, name in _PLAIN_METHODS
    )

    def invoke(self: Optics, *args: Any, **kwargs: Any) -> Any:
        component = getattr(self, component_name, None)
        if component is None:
            raise ValueError(INVALID_SETUP)
        bound = sdk_sig.bind(self, *args, **kwargs)
        bound.apply_defaults()
        pos_args, kw_args = _map_api_call_args(
            bound.arguments, api_sig, reverse_rename, spec.adapt_kwargs
        )
        return getattr(component, name)(*pos_args, **kw_args)

    invoke.__name__ = name
    invoke.__qualname__ = f"{facade_name}.{name}"
    invoke.__doc__ = api_method.__doc__
    invoke.__annotations__ = annotations
    setattr(invoke, "__signature__", sdk_sig)

    wrapped: Callable[..., Any] = invoke
    if any(_is_fallback_annotation(ann) for k, ann in annotations.items() if k != "return"):
        wrapped = fallback_params(wrapped)
    robot_name = spec.robot_name or name.replace("_", " ").title()
    return keyword(robot_name)(wrapped)


def _install_api_keywords(facade: type, sources: tuple[type, ...]) -> None:
    """Expose API keyword methods on the SDK/Robot facade from KEYWORD_SOURCES."""
    for api_class in sources:
        component_name = _component_name(api_class)
        for name, method in inspect.getmembers(api_class, inspect.isfunction):
            if name.startswith(("_", "test")) or name in _SDK_INTERNAL_KEYWORDS:
                continue
            if hasattr(facade, name):
                continue
            setattr(facade, name, _build_sdk_wrapper(name, method, component_name, facade.__name__))


_install_api_keywords(Optics, KEYWORD_SOURCES)
