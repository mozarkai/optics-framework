from __future__ import annotations
from typing import (
    Optional,
    Dict,
    List,
    Any,
    Callable,
    NamedTuple,
    NoReturn,
    TypeVar,
    cast,
    get_type_hints,
    ParamSpec,
)
from functools import wraps
import inspect
import json
import os
from pathlib import Path
import yaml
from optics_framework.common.utils import walk_project
from optics_framework.common.logging_config import holding_logs_for_secret, internal_logger, use_secrets
from optics_framework.common import fallback
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.config_handler import (
    ConfigHandler,
    DependencyConfig,
    config_from,
    is_devices_block,
    load_project_yaml,
    parse_yaml,
    resolve_config_file,
)
from optics_framework.common.idle_devices import IdleDevices
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.session_manager import Session, SessionManager
from optics_framework.api.keywords import Keywords, build_keywords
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
    """Each value of a ``fallback_str`` param, and of each ``${name}`` the device in use holds, is tried in turn."""
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        target = self._target()
        if target is None:
            return func(self, *args, **kwargs)
        use_secrets(target.session.elements.secrets)
        bound = inspect.signature(func).bind(self, *args, **kwargs)
        bound.apply_defaults()
        call_args = {k: v for k, v in bound.arguments.items() if k != "self"}
        fallback_lists = {
            k: _normalize_fallback_values(k, call_args[k])
            for k in _extract_fallback_keys(func)
            if call_args.get(k) is not None
        }
        fallback_lists = {k: utils.with_known_values(target.session.elements, values) for k, values in fallback_lists.items()}
        keys = list(fallback_lists)
        element_pool = fallback_lists.get("element")

        def attempt(combo: tuple[str, ...]) -> Any:
            if element_pool and len(element_pool) > 1:
                fallback.bind_alternatives("element", element_pool)
            return func(self, **{**call_args, **dict(zip(keys, combo))})

        return fallback.run([fallback_lists[k] for k in keys], attempt, func.__name__)

    return wrapper


class _Target(NamedTuple):
    """What a keyword acts on: one device of a devices block, or the one session of a config without one (``device`` None)."""
    device: Optional[str]
    session: Session
    keywords: Keywords
    idle: IdleDevices


class _OnDevice:
    """The keywords of one device of a devices block; the device gets no keep-alive command while one of them runs."""

    def __init__(self, keywords: Any, target: _Target) -> None:
        self._keywords = keywords
        self._target = target

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._keywords, name)
        if not callable(found):
            return found

        @wraps(found)
        def call(*args: Any, **kwargs: Any) -> Any:
            use_secrets(self._target.session.elements.secrets)
            with self._target.idle.busy(self._target.device):
                return found(*args, **kwargs)
        return call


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
        self.session_id = None
        self._targets: Dict[Optional[str], _Target] = {}
        self._device: Optional[str] = None
        if config is not None:
            self.setup(config)

    @property
    def app_management(self) -> Any:
        return self._keyword_object("app_management")

    @property
    def action_keyword(self) -> Any:
        return self._keyword_object("action_keyword")

    @property
    def verifier(self) -> Any:
        return self._keyword_object("verifier")

    @property
    def flow_control(self) -> Any:
        return self._keyword_object("flow_control")

    def _keyword_object(self, kind: str) -> Any:
        target = self._target()
        if target is None:
            return None
        found = getattr(target.keywords, kind)
        return found if found is None or target.device is None else _OnDevice(found, target)

    def _target(self) -> Optional[_Target]:
        """What the next keyword acts on: the device Use Device chose, else the only one; None before setup."""
        if not self._targets or None in self._targets:
            return self._targets.get(None)
        devices = [device for device in self._targets if device is not None]
        if self._device is None and len(devices) > 1:
            raise OpticsError(Code.E0501, message=(
                f"This setup has devices {', '.join(devices)}: act on one with optics.device('{devices[0]}') "
                "or the keyword Use Device."))
        return self._targets[self._device or devices[0]]

    def _known_device(self, identifier: str) -> str:
        if not self._targets:
            raise OpticsError(Code.E0101, message=INVALID_SETUP)
        if identifier not in self._targets:
            devices = [device for device in self._targets if device is not None]
            raise OpticsError(Code.E0501, message=(
                f"This setup has devices {', '.join(devices)}, and no device {identifier}." if devices
                else f"This setup has no devices block, so it has no device {identifier}."))
        return identifier

    def _shared_store(self) -> ElementData:
        """The store every device reads; a write goes through a device, which refuses a name of a device's own values."""
        return next(iter(self._targets.values())).session.elements

    def _sessions(self) -> List[Session]:
        """The session of the setup and the session of each of its devices."""
        session = self.session_manager.sessions[self.session_id]
        return [session, *session.devices.values()]

    def device(self, identifier: str) -> "OpticsDevice":
        """The keywords of one device of the config's devices block: ``optics.device("PH1").press_element("Sign in")``."""
        return OpticsDevice(self, self._known_device(identifier))

    @keyword("Use Device")
    def use_device(self, identifier: str) -> None:
        """The keywords after this one act on ``identifier``, a device of the config's devices block."""
        self._device = self._known_device(identifier)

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
        template_data = TemplateData()

        # Common image extensions
        image_extensions = {".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".tif"}

        for root, _dirs, files in walk_project(project_path):
            for name in files:
                if Path(name).suffix.lower() in image_extensions:
                    template_data.add_template(name, os.path.join(root, name))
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
        devices = list(self.config.devices)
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
                devices=devices,
            )
        except Exception as e:
            internal_logger.error(f"Failed to create session: {e}")
            raise ValueError(f"Failed to create session: {e}") from e

        session = self.session_manager.sessions[self.session_id]
        try:
            if devices:
                session.connect()
            owners = list(session.devices.items()) if devices else [(None, session)]
            self._targets = {
                identifier: _Target(identifier, own, build_keywords(own), session.idle)
                for identifier, own in owners
            }
        except BaseException:
            self.quit()
            raise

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
        # Each device of a devices block has its own sources.
        devices = is_devices_block(config.get("devices"))

        for key in required_keys:
            if key not in config:
                if devices:
                    continue
                raise ValueError(f"Missing required configuration key: {key}")

            if not isinstance(config[key], list):
                raise ValueError(f"Configuration key '{key}' must be a list")

    @keyword("Add Element")
    def add_element(self, name: str, value: Any) -> None:
        """Add a value to an element; every device reads it, unless the element is one of a device's own values."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
        self._shared_store().add_element(name, value)

    @keyword("Store Element")
    def store_element(self, name: str, value: Any) -> Any:
        """Store ``value`` under ``name`` (replacing any previous value), matching a runner step's ``store_as``."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
        if callable(value):
            with holding_logs_for_secret(name):
                value = value()
                utils.store_result(self._shared_store(), name, value)
            return value
        utils.store_result(self._shared_store(), name, value)
        return value

    @keyword("Get Element Value")
    def get_element_value(self, name: str) -> Any:
        """The values of an element, as the device in use reads them."""
        target = self._target()
        if target is None:
            raise ValueError(INVALID_SETUP)
        return target.session.elements.get_element(name)

    @keyword("Add API")
    def add_api(self, api_data: str | dict) -> None:
        """Replace the API definitions of the session, and of each of its devices."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise ValueError(INVALID_SETUP)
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
        apis = ApiData(**api_data_content)
        for session in self._sessions():
            session.apis = apis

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
        """Load user-defined error strings onto the active session and each of its devices.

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
        sessions = self._sessions()
        definitions = sessions[0].error_definitions
        if definitions is None:
            definitions = ErrorDefinitions()
            for session in sessions:
                session.error_definitions = definitions

        if isinstance(source, ErrorDefinitions):
            raw = source.get_all()
        elif isinstance(source, dict):
            raw = source
        else:
            raise TypeError(
                "add_error_definitions: source must be a dict or ErrorDefinitions instance"
            )
        for code, meta in raw.items():
            definitions.add_error(
                code,
                match_string=meta.get("match_string", ""),
                description=meta.get("description", ""),
                severity=meta.get("severity", ""),
            )

    @keyword("Add Popup Rules")
    def add_popup_rules(self, rules: list[dict[str, Any] | PopupRule]) -> None:
        """Add popup rules to the active session and each of its devices; a rule replaces the earlier one of the same name."""
        if not self.session_id or self.session_id not in self.session_manager.sessions:
            raise OpticsError(Code.E0101, message=INVALID_SETUP)
        added = parse_popup_rules(rules, "add_popup_rules")
        for session in self._sessions():
            session.config.popup_rules = merge_popup_rules(session.config.popup_rules, added)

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

        target = self._target()
        if target is None:
            return []
        session = target.session
        error_defs = getattr(session, "error_definitions", None)
        if not error_defs or not error_defs.get_all():
            return []
        try:
            sm = StrategyManager(
                session.optics.get_element_source(),
                session.optics.get_text_detection(),
                session.optics.get_image_detection(),
            )
            with target.idle.busy(target.device):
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

    ### AppManagement Methods ###
    @keyword("Launch App")
    @fallback_params
    def launch_app(
        self,
        app_identifier: Optional[fallback_str] = None,
        app_activity: Optional[fallback_str] = None,
        event_name: Optional[fallback_str] = None,
    ) -> Optional[str]:
        """Launch the application."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        return self.app_management.launch_app(
            app_identifier=cast(Optional[str], app_identifier),
            app_activity=cast(Optional[str], app_activity),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Launch Other App")
    @fallback_params
    def launch_other_app(self, bundleid: fallback_str, event_name: Optional[fallback_str] = None) -> None:
        """Launch another application."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        self.app_management.launch_other_app(app_name=cast(str, bundleid), event_name=cast(Optional[str], event_name))

    @keyword("Start Appium Session")
    @fallback_params
    def start_appium_session(self, event_name: Optional[fallback_str] = None) -> None:
        """Start an Appium session."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        self.app_management.start_appium_session(
            event_name=cast(Optional[str], event_name)
        )

    @keyword("Get Driver Session Id")
    @fallback_params
    def get_driver_session_id(self) -> Optional[str]:
        """Get the current Appium session ID for the active driver."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        return self.app_management.get_driver_session_id()

    @keyword("Close and Terminate App")
    def close_and_terminate_app(self) -> None:
        """Close and terminate an application."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        self.app_management.close_and_terminate_app()

    @keyword("Force Terminate App")
    @fallback_params
    def force_terminate_app(
        self, app_name: fallback_str, event_name: Optional[fallback_str] = None
    ) -> None:
        """
        Forcefully terminate the specified application.

        :param app_name: The name of the application to terminate.
        :param event_name: The event triggering the forced termination, if any.
        """
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        self.app_management.force_terminate_app(
            app_name=cast(str, app_name), event_name=cast(Optional[str], event_name)
        )

    @keyword("Get App Version")
    @fallback_params
    def get_app_version(self, app_package: Optional[fallback_str] = None) -> Optional[str]:
        """Get the application version."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        return self.app_management.get_app_version(app_package=cast(Optional[str], app_package))

    @keyword("Get Window Titles")
    def get_window_titles(self) -> list[str]:
        """Get the titles of the app's windows, or the browser's tabs, the one in use first."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        return self.app_management.get_window_titles()

    @keyword("Get Logs")
    def get_logs(
        self, level: str = "info", since_last_call: bool | str = False, contains: Optional[str] = None, max_lines: str = "100",
    ) -> list[dict[str, str]]:
        """Get the app's or browser's log lines as {timestamp, level, source, message}, oldest first, secrets masked."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        return self.app_management.get_logs(level=level, since_last_call=since_last_call, contains=contains, max_lines=max_lines)

    @keyword("Switch Window")
    @fallback_params
    def switch_window(
        self, title: fallback_str, timeout: fallback_str = "10", event_name: Optional[fallback_str] = None
    ) -> None:
        """Act on another window or tab, waiting up to ``timeout`` seconds for it to open."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        self.app_management.switch_window(
            title=cast(str, title), timeout=cast(str, timeout), event_name=cast(Optional[str], event_name)
        )

    @keyword("Close Window")
    @fallback_params
    def close_window(self, title: Optional[fallback_str] = None, event_name: Optional[fallback_str] = None) -> None:
        """Close a window or tab, or the one in use without ``title``."""
        if not self.app_management:
            raise ValueError(INVALID_SETUP)
        self.app_management.close_window(title=cast(Optional[str], title), event_name=cast(Optional[str], event_name))

    ### ActionKeyword Methods ###
    @keyword("Press Element")
    @fallback_params
    def press_element(
        self,
        element: fallback_str,
        repeat: fallback_str = "1",
        offset_x: fallback_str = "0",
        offset_y: fallback_str = "0",
        index: fallback_str = "0",
        aoi_x: Optional[fallback_str] = "0",
        aoi_y: Optional[fallback_str] = "0",
        aoi_width: Optional[fallback_str] = "100",
        aoi_height: Optional[fallback_str] = "100",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """
        Press an element with specified parameters and optional Area of Interest.
        Supports fallback for any param as a list or single string.
        All parameters: str or List[str].
        """
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)

        def _parse_aoi_value(val: Optional[str], default: str) -> str:
            if val is not None and str(val).strip() not in ('', 'None', 'none'):
                return str(val)
            return default

        aoi_x_str = _parse_aoi_value(aoi_x, "0")
        aoi_y_str = _parse_aoi_value(aoi_y, "0")
        aoi_width_str = _parse_aoi_value(aoi_width, "100")
        aoi_height_str = _parse_aoi_value(aoi_height, "100")

        self.action_keyword.press_element(
            element=element,
            repeat=repeat,
            offset_x=offset_x,
            offset_y=offset_y,
            index=index,
            aoi_x=aoi_x_str,
            aoi_y=aoi_y_str,
            aoi_width=aoi_width_str,
            aoi_height=aoi_height_str,
            event_name=event_name,
        )

    @keyword("Long Press Element")
    @fallback_params
    def long_press_element(
        self,
        element: fallback_str,
        duration: fallback_str = "1",
        index: fallback_str = "0",
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Press an element and hold it for ``duration`` seconds."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.long_press_element(
            element=cast(str, element),
            duration=cast(str, duration),
            index=cast(str, index),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Press By Percentage")
    @fallback_params
    def press_by_percentage(
        self,
        percent_x: fallback_str,
        percent_y: fallback_str,
        repeat: fallback_str = "1",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Press at percentage coordinates."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.press_by_percentage(
            percent_x=cast(str, percent_x),
            percent_y=cast(str, percent_y),
            repeat=cast(str, repeat),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Press By Coordinates")
    @fallback_params
    def press_by_coordinates(
        self,
        coor_x: fallback_str,
        coor_y: fallback_str,
        repeat: fallback_str = "1",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Press at absolute coordinates."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.press_by_coordinates(
            coor_x=cast(str, coor_x),
            coor_y=cast(str, coor_y),
            repeat=cast(str, repeat),
            event_name=cast(Optional[str], event_name),
        )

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
        self.action_keyword.press_element(element, index=index, event_name=event_name)

    @keyword("Detect and Press")
    @fallback_params
    def detect_and_press(
        self,
        element: fallback_str,
        timeout: fallback_str = "10",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Detect and press an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.detect_and_press(
            element=cast(str, element),
            timeout=cast(str, timeout),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Swipe")
    @fallback_params
    def swipe(
        self,
        coor_x: fallback_str,
        coor_y: fallback_str,
        direction: fallback_str = "right",
        swipe_length: fallback_str = "50",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Perform a swipe gesture."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.swipe(
            coor_x=cast(str, coor_x),
            coor_y=cast(str, coor_y),
            direction=cast(str, direction),
            swipe_length=cast(str, swipe_length),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Swipe By Percentage")
    @fallback_params
    def swipe_by_percentage(
        self,
        percent_x: fallback_str,
        percent_y: fallback_str,
        direction: fallback_str = "right",
        swipe_length: fallback_str = "50",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Swipe by percentage."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.swipe_by_percentage(
            percent_x=cast(str, percent_x),
            percent_y=cast(str, percent_y),
            direction=cast(str, direction),
            swipe_length=cast(str, swipe_length),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Pinch Element")
    @fallback_params
    def pinch_element(
        self,
        element: fallback_str,
        distance: fallback_str = "200",
        index: fallback_str = "0",
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Pinch inward with two fingers centered on an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.pinch_element(
            element=cast(str, element),
            distance=cast(str, distance),
            index=cast(str, index),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Zoom Element")
    @fallback_params
    def zoom_element(
        self,
        element: fallback_str,
        distance: fallback_str = "200",
        index: fallback_str = "0",
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Zoom outward with two fingers centered on an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.zoom_element(
            element=cast(str, element),
            distance=cast(str, distance),
            index=cast(str, index),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Pinch By Percentage")
    @fallback_params
    def pinch_by_percentage(
        self,
        percent_x: fallback_str = "50",
        percent_y: fallback_str = "50",
        distance: fallback_str = "200",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Pinch inward at percentage screen coordinates."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.pinch_by_percentage(
            percent_x=cast(str, percent_x),
            percent_y=cast(str, percent_y),
            distance=cast(str, distance),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Zoom By Percentage")
    @fallback_params
    def zoom_by_percentage(
        self,
        percent_x: fallback_str = "50",
        percent_y: fallback_str = "50",
        distance: fallback_str = "200",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Zoom outward at percentage screen coordinates."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.zoom_by_percentage(
            percent_x=cast(str, percent_x),
            percent_y=cast(str, percent_y),
            distance=cast(str, distance),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Swipe Until Element Appears")
    @fallback_params
    def swipe_until_element_appears(
        self,
        element: fallback_str,
        direction: fallback_str = "down",
        timeout: fallback_str = "30",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Swipe until an element appears."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.swipe_until_element_appears(
            element=cast(str, element),
            direction=cast(str, direction),
            timeout=cast(str, timeout),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Swipe From Element")
    @fallback_params
    def swipe_from_element(
        self,
        element: fallback_str,
        direction: fallback_str = "right",
        swipe_length: fallback_str = "50",
        event_name: Optional[fallback_str] = None,
        *,
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        index: fallback_str = "0",
    ) -> None:
        """Swipe starting from an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.swipe_from_element(
            element=cast(str, element),
            direction=cast(str, direction),
            swipe_length=cast(str, swipe_length),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
            index=cast(str, index),
        )

    @keyword("Swipe Seekbar To Right Android")
    @fallback_params
    def swipe_seekbar_to_right_android(self, element: fallback_str, event_name: Optional[fallback_str] = None) -> None:
        """Swipe a seekbar to the right. Deprecated: use Swipe From Element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.swipe_seekbar_to_right_android(
            element=cast(str, element), event_name=cast(Optional[str], event_name)
        )

    @keyword("Scroll")
    @fallback_params
    def scroll(
        self,
        direction: fallback_str = "down",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Perform a scroll gesture."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.scroll(
            direction=cast(str, direction), event_name=cast(Optional[str], event_name)
        )

    @keyword("Scroll Until Element Appears")
    @fallback_params
    def scroll_until_element_appears(
        self,
        element: fallback_str,
        direction: fallback_str = "down",
        timeout: fallback_str = "30",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Scroll until an element appears."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.scroll_until_element_appears(
            element=cast(str, element),
            direction=cast(str, direction),
            timeout=cast(str, timeout),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Scroll From Element")
    @fallback_params
    def scroll_from_element(
        self,
        element: fallback_str,
        direction: fallback_str = "down",
        scroll_length: fallback_str = "100",
        event_name: Optional[fallback_str] = None,
        *,
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        index: fallback_str = "0",
    ) -> None:
        """Scroll starting from an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.scroll_from_element(
            element=cast(str, element),
            direction=cast(str, direction),
            scroll_length=cast(str, scroll_length),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
            index=cast(str, index),
        )

    @keyword("Drag Element")
    @fallback_params
    def drag_element(
        self,
        element: fallback_str,
        target: fallback_str,
        index: fallback_str = "0",
        target_index: fallback_str = "0",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Drag an element and drop it on a target element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.drag_element(
            element=cast(str, element),
            target=cast(str, target),
            index=cast(str, index),
            target_index=cast(str, target_index),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Enter Text")
    @fallback_params
    def enter_text(
        self,
        element: fallback_str,
        text: fallback_str,
        event_name: Optional[fallback_str] = None,
        *,
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        index: fallback_str = "0",
    ) -> None:
        """Enter text into an element. Supports element fallback for any param of the form ${...}."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.enter_text(
            element=cast(str, element),
            text=cast(str, text),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
            index=cast(str, index),
        )

    @keyword("Enter Text Direct")
    @fallback_params
    def enter_text_direct(
        self, text: fallback_str, event_name: Optional[fallback_str] = None
    ) -> None:
        """Enter text using the keyboard."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.enter_text_direct(
            text=cast(str, text), event_name=cast(Optional[str], event_name)
        )

    @keyword("Enter Text Using Keyboard")
    @fallback_params
    def enter_text_using_keyboard(
        self, text_input: fallback_str, event_name: Optional[fallback_str] = None
    ) -> None:
        """Enter text or press a special key."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.enter_text_using_keyboard(
            text_input=cast(str, text_input), event_name=cast(Optional[str], event_name)
        )

    @keyword("Enter Number")
    @fallback_params
    def enter_number(
        self,
        element: fallback_str,
        number: fallback_str,
        event_name: Optional[fallback_str] = None,
        *,
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        index: fallback_str = "0",
    ) -> None:
        """Enter a number into an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.enter_number(
            element=cast(str, element),
            number=cast(str, number),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
            index=cast(str, index),
        )

    @keyword("Press Keycode")
    @fallback_params
    def press_keycode(
        self, keycode: fallback_str, event_name: Optional[fallback_str] = None
    ) -> None:
        """Press a keycode."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.press_keycode(
            keycode=cast(str, keycode), event_name=cast(Optional[str], event_name)
        )

    @keyword("Go Back")
    @fallback_params
    def go_back(self, event_name: Optional[fallback_str] = None) -> None:
        """Go back one screen."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.go_back(event_name=cast(Optional[str], event_name))

    @keyword("Rotate Device")
    def rotate_device(self, orientation: str, event_name: Optional[str] = None) -> None:
        """Turn the screen to portrait or landscape."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.rotate_device(orientation=orientation, event_name=event_name)

    @keyword("Send App To Background")
    def send_app_to_background(self, seconds: str | float = "5", event_name: Optional[str] = None) -> None:
        """Leave the app for some seconds, then bring it back to the front."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.send_app_to_background(seconds=str(seconds), event_name=event_name)

    @keyword("Get Clipboard Text")
    def get_clipboard_text(self) -> str:
        """Read plaintext text from the device clipboard."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        return self.action_keyword.get_clipboard_text()

    @keyword("Set Clipboard Text")
    @fallback_params
    def set_clipboard_text(
        self, text: fallback_str, event_name: Optional[fallback_str] = None
    ) -> None:
        """Put plaintext text on the device clipboard."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.set_clipboard_text(
            text=cast(str, text), event_name=cast(Optional[str], event_name)
        )

    @keyword("Clear Element Text")
    @fallback_params
    def clear_element_text(
        self,
        element: fallback_str,
        event_name: Optional[fallback_str] = None,
        *,
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        index: fallback_str = "0",
    ) -> None:
        """Clear text from an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.clear_element_text(
            element=cast(str, element),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
            index=cast(str, index),
        )

    @keyword("Get Text")
    @fallback_params
    def get_text(
        self,
        element: fallback_str,
        index: fallback_str = "0",
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
    ) -> Optional[str]:
        """Get text from an element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        return self.action_keyword.get_text(
            cast(str, element),
            index=cast(str, index),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
        )

    @keyword("Press Checkbox")
    @fallback_params
    def press_checkbox(
        self,
        element: fallback_str,
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        event_name: Optional[fallback_str] = None,
        index: fallback_str = "0",
    ) -> None:
        """Press a checkbox. Deprecated: use Press Element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.press_checkbox(
            element=cast(str, element),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
            index=cast(str, index),
        )

    @keyword("Press Radio Button")
    @fallback_params
    def press_radio_button(
        self,
        element: fallback_str,
        aoi_x: fallback_str = "0",
        aoi_y: fallback_str = "0",
        aoi_width: fallback_str = "100",
        aoi_height: fallback_str = "100",
        event_name: Optional[fallback_str] = None,
        index: fallback_str = "0",
    ) -> None:
        """Press a radio button. Deprecated: use Press Element."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.press_radio_button(
            element=cast(str, element),
            aoi_x=cast(str, aoi_x),
            aoi_y=cast(str, aoi_y),
            aoi_width=cast(str, aoi_width),
            aoi_height=cast(str, aoi_height),
            event_name=cast(Optional[str], event_name),
            index=cast(str, index),
        )

    @keyword("Select Dropdown Option")
    @fallback_params
    def select_dropdown_option(
        self,
        element: fallback_str,
        option: fallback_str,
        timeout: fallback_str = "30",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Open a dropdown and select one of its options, scrolling to find it if needed."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.select_dropdown_option(
            element=cast(str, element),
            option=cast(str, option),
            timeout=cast(str, timeout),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Sleep")
    @fallback_params
    def sleep(self, duration: fallback_str) -> None:
        """Sleep for a specified duration."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.sleep(cast(str, duration))

    @keyword("Execute Script")
    @fallback_params
    def execute_script(
        self,
        script_or_json: fallback_str,
        event_name: Optional[fallback_str] = None,
    ) -> Any:
        """
        Execute JavaScript/script in the current context.

        :param script_or_json: The JavaScript code/script command, or a JSON string containing
                               {"script": "...", "args": {...}} or {"script": "..."}.
                               Examples:
                               - "mobile:pressKey" (plain script)
                               - '{"script": "mobile:pressKey", "args": {"keycode": 3}}' (JSON with args)
        :param event_name: Optional event name for tracking.
        :return: The result of the script execution.
        """
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        return self.action_keyword.execute_script(
            script_or_json=cast(str, script_or_json),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Execute Main Script")
    def execute_main_script(self, script: str) -> Any:
        """Run JavaScript in the main process of an Electron app; ``electron`` is in scope."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        return self.action_keyword.execute_main_script(script=script)

    @keyword("Upload File")
    @fallback_params
    def upload_file(
        self, element: fallback_str, paths: str, index: fallback_str = "0", event_name: Optional[fallback_str] = None
    ) -> None:
        """Give files, split by ``|``, to a file field or to the file chooser an element opens."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.upload_file(
            element=cast(str, element), paths=paths, index=cast(str, index), event_name=cast(Optional[str], event_name)
        )

    @keyword("Handle Dialogs")
    def handle_dialogs(self, answer: str = "dismiss", text: Optional[str] = None) -> None:
        """Accept or dismiss the dialogs that come next; ``text`` answers a prompt."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        self.action_keyword.handle_dialogs(answer=answer, text=text)

    @keyword("Get Dialog Message")
    def get_dialog_message(self) -> Optional[str]:
        """Get the message of the last dialog that came."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        return self.action_keyword.get_dialog_message()

    @keyword("Wait For Download")
    def wait_for_download(self, file_name: Optional[str] = None, timeout: str = "30") -> str:
        """Wait for a download, save it in the execution output's downloads folder and return its path."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        return self.action_keyword.wait_for_download(file_name=file_name, timeout=timeout)

    @keyword("Wait For Response")
    def wait_for_response(
        self, url: str, method: Optional[str] = None, status: Optional[str] = None,
        path: Optional[str] = None, condition: Optional[str] = None, timeout: str = "30",
    ) -> dict[str, Any]:
        """Wait for the response to a request the page started after the last action, check its body and return it."""
        if not self.action_keyword:
            raise ValueError(INVALID_SETUP)
        return self.action_keyword.wait_for_response(url, method, status, path, condition, timeout)

    ### Verifier Methods ###
    @keyword("Validate Element")
    @fallback_params
    def validate_element(
        self,
        element: fallback_str,
        timeout: fallback_str = "10",
        rule: fallback_str = "all",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Validate an element's presence."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        self.verifier.validate_element(
            element=cast(str, element),
            timeout=cast(str, timeout),
            rule=cast(str, rule),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Assert Presence")
    @fallback_params
    def assert_presence(
        self,
        elements: fallback_str,
        timeout: fallback_str = "60",
        rule: fallback_str = "any",
        event_name: Optional[fallback_str] = None,
        fail: bool | str = True,
    ) -> bool:
        """Assert the presence of elements; with ``fail`` false, return False instead of raising."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.assert_presence(
            elements=cast(str, elements),
            timeout_str=cast(str, timeout),
            rule=cast(str, rule),
            event_name=cast(Optional[str], event_name),
            fail=fail,
        )

    @keyword("Assert Visibility")
    @fallback_params
    def assert_visibility(
        self,
        elements: fallback_str,
        timeout: fallback_str = "60",
        rule: fallback_str = "any",
        event_name: Optional[fallback_str] = None,
        fail: bool | str = True,
    ) -> bool:
        """Assert that elements are rendered on screen now; with ``fail`` false, return False instead of raising."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.assert_visibility(
            elements=cast(str, elements),
            timeout_str=cast(str, timeout),
            rule=cast(str, rule),
            event_name=cast(Optional[str], event_name),
            fail=fail,
        )

    @keyword("Validate Screen")
    @fallback_params
    def validate_screen(
        self,
        elements: fallback_str,
        timeout: fallback_str = "30",
        rule: fallback_str = "any",
        event_name: Optional[fallback_str] = None,
    ) -> bool:
        """Validate a screen by checking element presence."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.validate_screen(
            elements=cast(str, elements),
            timeout=cast(str, timeout),
            rule=cast(str, rule),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Assert Equality")
    @fallback_params
    def assert_equality(
        self,
        output: fallback_str,
        expression: fallback_str,
        event_name: Optional[fallback_str] = None,
    ) -> bool:
        """Compare two values (or ${variable} references) for equality."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.assert_equality(
            output=cast(str, output),
            expression=cast(str, expression),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Is Element")
    @fallback_params
    def is_element(
        self,
        element: fallback_str,
        element_state: fallback_str,
        timeout: fallback_str,
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Check if the specified element is in a given state (visible/invisible/enabled/disabled/checked/unchecked)."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        self.verifier.is_element(
            element=cast(str, element),
            element_state=cast(str, element_state),
            timeout=int(cast(str, timeout)),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Assert Text")
    @fallback_params
    def assert_text(
        self,
        element: fallback_str,
        expected: fallback_str,
        timeout: fallback_str = "10",
        event_name: Optional[fallback_str] = None,
    ) -> None:
        """Fail unless the element's text, or a field's value, equals the expected text within the timeout."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        self.verifier.assert_text(
            element=cast(str, element),
            expected=cast(str, expected),
            timeout=cast(str, timeout),
            event_name=cast(Optional[str], event_name),
        )

    @keyword("Get Interactive Elements")
    def get_interactive_elements(self, filter_config: List[str] | str | None = None, compact: bool = False) -> List:
        """
        Get interactive elements on the screen.

        :param filter_config: Optional list of filter types. Valid values:
            - "all": Show all elements (default when None or empty)
            - "interactive": Only interactive elements
            - "buttons": Only button elements
            - "inputs": Only input/text field elements
            - "images": Only image elements
            - "text": Only text elements
            Can be combined: ["buttons", "inputs"], or as one string: "buttons,inputs"
        :param compact: When True, return only actionable elements (folded labels,
            with an ``act`` list) plus read-only text, as
            ``{i, label, cls, bounds:[x1,y1,x2,y2], act, rid?, rid_attr?, loc?, offscreen?}``.
            Implemented for the Appium, Appium web and Playwright page sources.
        """
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.get_interactive_elements(filter_config, compact=compact)

    @keyword("Capture Screenshot")
    def capture_screenshot(self, event_name: Optional[str] = None):
        """Capture a screenshot of the current screen."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.capture_screenshot(event_name=event_name)

    @keyword("Capture Pagesource")
    def capture_pagesource(self, event_name: Optional[str] = None) -> dict:
        """Capture the page source and timestamp of the current screen."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.capture_pagesource(event_name=event_name)

    @keyword("Get Screen Elements")
    def get_screen_elements(self) -> dict:
        """Capture a screenshot and retrieve interactive elements for API response."""
        if not self.verifier:
            raise ValueError(INVALID_SETUP)
        return self.verifier.get_screen_elements()

    @keyword("Invoke API")
    @fallback_params
    def invoke_api(self, api: fallback_str) -> Any:
        """Invoke a REST API endpoint."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        return self.flow_control.invoke_api(cast(str, api))

    @keyword("Read Data")
    @fallback_params
    def read_data(
        self, element: str, source: fallback_str, query: fallback_str = ""
    ) -> Any:
        """Read data from a specified source; ``element`` names where it is stored, so a held ``${name}`` stays as written."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        return self.flow_control.read_data(element, cast(str, source), cast(str, query))

    @keyword("Run Loop")
    def run_loop(self, target: str, *args: str) -> Any:
        """Run a loop over a target module, by count or with variables."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        return self.flow_control.run_loop(target, *args)

    @keyword("Condition")
    def condition(self, *args: str) -> Any:
        """Evaluate conditions and execute corresponding targets."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        return self.flow_control.condition(*args)

    @keyword("Wait For Devices")
    def wait_for_devices(self, point: str, timeout: str = "60") -> None:
        """Wait until every device of a pool run reaches this point."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        self.flow_control.wait_for_devices(point, timeout)

    @keyword("Check Across Devices")
    def check_across_devices(self, value: str, rule: str, timeout: str = "60") -> str:
        """Check a value from every device of a pool run against one rule."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        return self.flow_control.check_across_devices(value, rule, timeout)

    @keyword("Evaluate")
    def evaluate(self, param1: str, param2: str) -> Any:
        """Evaluate an expression and store the result in session elements."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        return self.flow_control.evaluate(param1, param2)

    @keyword("Date Evaluate")
    def date_evaluate(
        self, param1: str, param2: str, param3: str, param4: str = "%d %B"
    ) -> str:
        """Evaluate a date expression and store the result in session elements."""
        if not self.flow_control:
            raise ValueError(INVALID_SETUP)
        return self.flow_control.date_evaluate(param1, param2, param3, param4)

    @keyword("Quit")
    def quit(self) -> None:
        """Clean up session resources and terminate the session."""
        if self.session_id:
            try:
                self.session_manager.terminate_session(self.session_id)
                self.session_id = None
                self._targets = {}
                self._device = None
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


class OpticsDevice(Optics):
    """One device of an ``Optics`` setup with a devices block, from ``optics.device("PH1")``.

    It holds nothing of its own: it acts on the device of that name in the current setup of its ``Optics``."""

    def __init__(self, owner: Optics, identifier: str) -> None:  # NOSONAR - the state is the owner's, so there is none to set up
        self._owner = owner
        self._identifier = identifier

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_owner"], name)

    def _target(self) -> Optional[_Target]:
        return self._targets[self._known_device(self._identifier)] if self._targets else None

    def device(self, identifier: str) -> "OpticsDevice":
        return self._owner.device(identifier)

    def _whole_setup(self, method: str) -> NoReturn:
        raise OpticsError(Code.E0501, message=(
            f"{method} acts on every device: call it on the Optics object, not on optics.device('{self._identifier}')."))

    def setup(self, *args: Any, **kwargs: Any) -> NoReturn:
        self._whole_setup("setup")

    def setup_from_file(self, *args: Any, **kwargs: Any) -> NoReturn:
        self._whole_setup("setup_from_file")

    def use_device(self, *args: Any, **kwargs: Any) -> NoReturn:
        self._whole_setup("use_device")

    def quit(self) -> NoReturn:
        self._whole_setup("quit")

    def __enter__(self) -> NoReturn:
        self._whole_setup("with")
