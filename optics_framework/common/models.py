from uuid import uuid4
from enum import Enum
from collections.abc import Iterator, MutableMapping
from typing import Annotated, Optional, Dict, List, Callable, Any, Literal
from lxml import etree  # type: ignore[import-untyped]
from jsonpath_ng import parse as jsonpath_parse
from jsonpath_ng.exceptions import JSONPathError
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator, model_validator
from optics_framework.common import test_context
from optics_framework.common.logging_config import internal_logger, register_marked_secret, secret_of
from optics_framework.common.error import OpticsError, Code, plain, undefined_element

# State Enum
class State(str, Enum):
    NOT_RUN = "NOT_RUN"
    RUNNING = "RUNNING"
    COMPLETED_PASSED = "COMPLETED_PASSED"
    COMPLETED_FAILED = "COMPLETED_FAILED"
    RETRYING = "RETRYING"
    SKIPPED = "SKIPPED"
    ERROR = "ERROR"


class CaseKind(str, Enum):
    SUITE_SETUP = "suite_setup"
    SETUP = "setup"
    TEST = "test"
    TEARDOWN = "teardown"
    SUITE_TEARDOWN = "suite_teardown"


class DeviceStep(str):
    """A test case step that names the device it runs on."""
    device: str

    def __new__(cls, step: str, device: str) -> "DeviceStep":
        named = super().__new__(cls, step)
        named.device = device
        return named

    def __getnewargs__(self) -> tuple[str, str]:
        return str(self), self.device


# Node Base Class
class Node(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str
    state: State = State.NOT_RUN
    attempt_count: int = 0
    max_attempts: int = 3
    last_failure_reason: Optional[str] = None

# Linked List Nodes
class KeywordNode(Node):
    params: List[str] = Field(default_factory=list)
    method_ref: Optional[Callable] = None
    next: Optional['KeywordNode'] = None

    def model_post_init(self, _context: Any) -> None:
        for param in self.params:
            register_marked_secret(param)


class ModuleNode(Node):
    keywords_head: Optional[KeywordNode] = None
    device: Optional[str] = None
    next: Optional['ModuleNode'] = None

    def add_keyword(self, keyword: 'KeywordNode'):
        if not self.keywords_head:
            self.keywords_head = keyword
        else:
            current = self.keywords_head
            while current.next:
                current = current.next
            current.next = keyword

    def remove_keyword(self, keyword_name: str):
        current = self.keywords_head
        previous = None
        while current:
            if current.name == keyword_name:
                if previous:
                    previous.next = current.next
                else:
                    self.keywords_head = current.next
                return
            previous = current
            current = current.next

    def get_keyword(self, keyword_name: str) -> Optional['KeywordNode']:
        current = self.keywords_head
        while current:
            if current.name == keyword_name:
                return current
            current = current.next
        return None


class TestCaseNode(Node):
    modules_head: Optional[ModuleNode] = None
    kind: CaseKind = CaseKind.TEST
    repeat_index: int | None = None
    logical_case: str | None = None
    next: Optional['TestCaseNode'] = None

    def repeat_attributes(self) -> dict[str, str]:
        if self.repeat_index is None or self.logical_case is None:
            return {}
        return {"repeat_index": str(self.repeat_index), "logical_case": self.logical_case}

    def add_module(self, module: 'ModuleNode'):
        if not self.modules_head:
            self.modules_head = module
        else:
            current = self.modules_head
            while current.next:
                current = current.next
            current.next = module

    def remove_module(self, module_name: str):
        current = self.modules_head
        previous = None
        while current:
            if current.name == module_name:
                if previous:
                    previous.next = current.next
                else:
                    self.modules_head = current.next
                return
            previous = current
            current = current.next

    def get_module(self, module_name: str) -> Optional['ModuleNode']:
        current = self.modules_head
        while current:
            if current.name == module_name:
                return current
            current = current.next
        return None


# Data Models
class ModuleData(BaseModel):
    """Structure for module definitions."""
    modules: Dict[str, List[tuple[str, List[str]]]] = Field(default_factory=dict)

    def add_module_definition(self, name: str, definition: List[tuple[str, List[str]]]):
        self.modules[name] = definition

    def remove_module_definition(self, name: str):
        if name in self.modules:
            del self.modules[name]

    def get_module_definition(self, name: str) -> Optional[List[tuple[str, List[str]]]]:
        return self.modules.get(name)


class DeviceValues(MutableMapping[str, List[str]]):
    """The shared store as one device reads it: its own values first, and no write to a name that a device's values hold."""

    def __init__(self, own: Dict[str, str], held: Dict[str, str], shared: MutableMapping[str, List[str]]) -> None:
        self.own = {name: [value] for name, value in own.items()}
        self.held = held
        self.shared = shared

    def __getitem__(self, name: str) -> List[str]:
        return self.own[name] if name in self.own else self.shared[name]

    def __setitem__(self, name: str, values: List[str]) -> None:
        self._refuse_held(name)
        self.shared[name] = values

    def __delitem__(self, name: str) -> None:
        self._refuse_held(name)
        del self.shared[name]

    def update(self, other=(), /, **named) -> None:
        """Write every name, or none of them when one is a device's value."""
        values = dict(other, **named)
        for name in values:
            self._refuse_held(name)
        self.shared.update(values)

    def __iter__(self) -> Iterator[str]:
        return iter({**self.shared, **self.own})

    def __len__(self) -> int:
        return len(self.shared.keys() | self.own.keys())

    def _refuse_held(self, name: str) -> None:
        if name in self.held:
            raise OpticsError(
                Code.E0403,
                message=f"'{name}' is a value of device {self.held[name]}, so a step cannot store it.")


class ElementData(BaseModel):
    """Structure for elements.

    Elements may hold multiple locator/representation values per key. The
    runner/consumers should try values in order as fallbacks until one
    succeeds.
    """
    elements: Dict[str, List[str]] = Field(default_factory=dict)
    secrets: set[str] = Field(default_factory=set, exclude=True)
    def store(self, name: str, value: str) -> None:
        self.elements[name] = [value]
        written = test_context.step_stores.get()
        if written is not None:
            written.add(name)

    def add_element(self, name: str, value: str):
        """Append a value for an element key.

        Args:
            name: element key/name
            value: locator or representation string (xpath, image path, text, etc.)
        """
        register_marked_secret(value)
        self.elements[name] = [*self.elements.get(name, ()), value]
        written = test_context.step_stores.get()
        if written is not None:
            written.add(name)

    def for_device(self, device: str, values: Dict[str, Dict[str, str]]) -> "ElementData":
        """This store as ``device`` reads it; ``values`` holds the values of each device of the run."""
        held = {name: holder for holder in [*values, device] for name in values[holder]}
        for name, value in values[device].items():
            register_marked_secret(value)
            if (secret := secret_of(name, value)) is not None:
                # Serve, MCP and the SDK build Config from a dict, so no config-file walk registers these.
                self.secrets.add(secret)
        return ElementData.model_construct(elements=DeviceValues(values[device], held, self.elements), secrets=self.secrets)

    def remove_element(self, name: str):
        """Remove all values for a key."""
        if name in self.elements:
            del self.elements[name]

    def get_element(self, name: str) -> Optional[List[str]]:
        """Return the list of values for a key (alias for get_values).

        Note: callers that previously expected a single string should call
        `get_first(name)` to obtain the highest-priority value.
        """
        return self.elements.get(name)

    def get_first(self, name: str) -> Optional[str]:
        """Return the first (highest-priority) value for a key, or None."""
        vals = self.elements.get(name)
        return vals[0] if vals else None

    def resolve_with_fallback(
        self,
        name: str,
        resolver: Callable[[str], Any],
        on_error: Optional[Callable[[Exception, str], None]] = None,
        max_attempts: Optional[int] = None,
    ) -> Any:
        """Try resolving each stored value for `name` using `resolver` until one succeeds.

        Args:
            name: element key
            resolver: function that takes a single value string and returns a result or raises on failure
            on_error: optional callback called as on_error(exception, tried_value) for each failure
            max_attempts: optional cap on attempts (overrides len(values))

        Returns:
            The first successful result returned by resolver.

        Raises:
            OpticsError(Code.X0201) if no values succeed or OpticsError(Code.E0201) if key missing.
        """
        values = self.get_element(name)
        if not values:
            raise undefined_element(name)

        attempts = 0
        cap = max_attempts if (max_attempts is not None) else len(values)
        last_exc: Optional[Exception] = None
        for v in values:
            if attempts >= cap:
                break
            attempts += 1
            try:
                return resolver(v)
            except Exception as e:
                last_exc = e
                if on_error:
                    try:
                        on_error(e, v)
                    except Exception:
                        internal_logger.debug("on_error callback raised an exception", exc_info=True)
                # continue to next value

        # exhausted
        last = f": {plain(last_exc)}" if last_exc is not None else ""
        raise OpticsError(Code.X0201, f"None of the {attempts} values of {name} worked{last}", cause=last_exc)


class _ApiModel(BaseModel):
    # A key the API format does not have is a typo, and ignoring it would drop the check it names.
    model_config = ConfigDict(extra="forbid")


class RequestDefinition(_ApiModel):
    method: str
    headers: Dict[str, str] = Field(default_factory=dict)
    body: Optional[Any] = None
    timeout: Optional[int] = Field(default=None, gt=0)


def _check_jsonpath(expression: str) -> None:
    try:
        jsonpath_parse(expression)
    except JSONPathError:
        # The parser's message quotes the path, and an API file's values stay out of its errors.
        raise ValueError("not a valid JSONPath") from None


def extract_jsonpath(path: str) -> str:
    """The JSONPath an ``extract`` path names: itself when it starts with ``$``, else the bare ``a.b`` form under ``$``."""
    return path if path.lstrip().startswith("$") else f"$.{path}"


def _valid_extract_path(path: str) -> str:
    _check_jsonpath(extract_jsonpath(path))
    return path


class JsonPathAssertion(_ApiModel):
    path: str
    condition: str

    @field_validator("path")
    @classmethod
    def _parses(cls, path: str) -> str:
        _check_jsonpath(path)
        return path

    @field_validator("condition")
    @classmethod
    def _not_blank(cls, condition: str) -> str:
        if not condition.strip():
            raise ValueError("must not be blank")
        return condition


class ExpectedResultDefinition(_ApiModel):
    expected_status: Optional[int] = None
    # Strict, so `"800"` and `true` are refused instead of read as numbers.
    max_ms: Optional[int] = Field(default=None, gt=0, strict=True)
    json_schema: Optional[Dict[str, Any]] = None
    jsonpath_assertions: Optional[List[JsonPathAssertion]] = None
    extract: Optional[Dict[str, Annotated[str, AfterValidator(_valid_extract_path)]]] = None


class ApiDefinition(_ApiModel):
    name: str
    description: Optional[str] = None
    endpoint: str
    request: RequestDefinition
    expected_result: Optional[ExpectedResultDefinition] = None

    @property
    def extract_names(self) -> list[str]:
        """The names a call stores from the response."""
        return list(self.expected_result.extract) if self.expected_result and self.expected_result.extract else []


class ApiCollection(_ApiModel):
    name: str
    base_url: str
    global_headers: Dict[str, str] = Field(default_factory=dict)
    apis: Dict[str, ApiDefinition] = Field(default_factory=dict)

    def add_api(self, api: ApiDefinition):
        self.apis[api.name] = api

    def remove_api(self, api_name: str):
        if api_name in self.apis:
            del self.apis[api_name]

    def get_api(self, api_name: str) -> Optional[ApiDefinition]:
        return self.apis.get(api_name)


class ApiData(_ApiModel):
    global_defaults: Dict[str, Any] = Field(default_factory=dict)
    collections: Dict[str, ApiCollection] = Field(default_factory=dict)

    def add_collection(self, collection: ApiCollection):
        self.collections[collection.name] = collection

    def remove_collection(self, collection_name: str):
        if collection_name in self.collections:
            del self.collections[collection_name]

    def get_collection(self, collection_name: str) -> Optional[ApiCollection]:
        return self.collections.get(collection_name)


class TemplateData(BaseModel):
    """Structure for template image mappings."""
    templates: Dict[str, str] = Field(default_factory=dict)

    def add_template(self, name: str, path: str):
        self.templates[name] = path

    def remove_template(self, name: str):
        if name in self.templates:
            del self.templates[name]

    def get_template_path(self, name: str) -> Optional[str]:
        return self.templates.get(name)


class ErrorDefinitions(BaseModel):
    """Stores user-defined error strings for end-of-run screen detection.

    ``match_string`` is matched against on-screen text as a case-insensitive
    substring (not a regex). See ``error_detection.detect_errors_in_text``.
    """
    errors: Dict[str, Dict[str, str]] = Field(default_factory=dict)

    def add_error(self, code: str, match_string: str, description: str = "", severity: str = ""):
        self.errors[code] = {"match_string": match_string, "description": description, "severity": severity}

    def get_all(self) -> Dict[str, Dict[str, str]]:
        return self.errors


class PopupDetect(BaseModel):
    """What a popup looks like. Every key given must match the screen."""
    text_contains: List[str] = Field(default_factory=list)
    resource_id: Optional[str] = None
    xpath: Optional[str] = None

    @model_validator(mode="after")
    def _needs_a_key(self) -> "PopupDetect":
        self.text_contains = [t.strip() for t in self.text_contains if t.strip()]
        self.resource_id = (self.resource_id or "").strip() or None
        self.xpath = (self.xpath or "").strip() or None
        if not (self.text_contains or self.resource_id or self.xpath):
            raise ValueError("detect needs text_contains, resource_id or xpath")
        if self.xpath:
            try:
                etree.XPath(self.xpath)
            except etree.XPathSyntaxError as e:
                raise ValueError(f"xpath is not valid: {e}") from e
        return self


class PopupAction(BaseModel):
    """What to do about a popup. ``fallback`` is tried when ``target`` is not found; for ``module`` the target is a module name."""
    type: Literal["tap", "back", "alert", "key", "module", "none"] = "none"
    target: Optional[str] = None
    fallback: Optional[str] = None

    @model_validator(mode="after")
    def _tap_alert_and_module_need_a_target(self) -> "PopupAction":
        if self.type in ("tap", "alert", "key", "module") and not self.target:
            raise ValueError(f"action '{self.type}' needs a target")
        return self


class PopupRule(BaseModel):
    """A popup, what to do about it and what happens next; the first rule in the list that matches wins."""
    name: str
    check: Literal["on_failure", "before_every_step"] = "on_failure"
    detect: PopupDetect
    action: PopupAction = Field(default_factory=PopupAction)
    then: Literal["retry_step", "fail_step", "stop_run"] = "retry_step"
    sensitive: bool = False
    max_per_step: int = Field(default=2, ge=1)
    max_per_run: int = Field(default=5, ge=1)

    @model_validator(mode="after")
    def _consistent(self) -> "PopupRule":
        if self.sensitive:
            # A sensitive rule only records evidence and ends the run, whatever else it says.
            self.action, self.then = PopupAction(), "stop_run"
        elif self.then == "retry_step" and self.action.type == "none":
            raise ValueError("retry_step needs an action that dismisses the popup")
        return self


def invalid_fields(error: ValidationError, data: Any, root: str = "", show_values: bool = True) -> str:
    """Each problem in ``error`` as ``path: reason (got value)``, naming a list item by its ``name`` when it has one."""
    return "; ".join(_invalid_field(problem, data, root, show_values) for problem in error.errors())


def _child(node: Any, key: Any) -> Any:
    if isinstance(node, dict):
        return node.get(key)
    if isinstance(node, list) and isinstance(key, int) and key < len(node):
        return node[key]
    return None


def _invalid_field(problem: Any, data: Any, path: str, show_values: bool) -> str:
    node = data
    for key in problem["loc"]:
        node = _child(node, key)
        name = node.get("name") if show_values and isinstance(key, int) and isinstance(node, dict) else None
        if isinstance(name, str):
            path += f"[{name!r}]"
        elif path:
            path += f".{key}"
        else:
            path = str(key)
    reason = problem["msg"].removeprefix("Value error, ")
    if not path:
        return reason
    value = problem.get("input")
    shown = show_values and problem["type"] != "missing" and isinstance(value, (str, int, float, bool))
    return f"{path}: {reason} (got {value!r})" if shown else f"{path}: {reason}"


_RULE_LIST = TypeAdapter(List[PopupRule])


def parse_popup_rules(raw: Any, source: str = "") -> List[PopupRule]:
    """Rules from a list of dicts or ``PopupRule``; a bad list raises E0501 rather than quietly handling no popups."""
    prefix = f"{source}: " if source else ""
    if not isinstance(raw, list):
        raise OpticsError(Code.E0501, message=f"{prefix}popup_rules: expected a list of rules")
    try:
        rules = _RULE_LIST.validate_python(raw)
    except ValidationError as e:
        raise OpticsError(Code.E0501, message=prefix + invalid_fields(e, raw, "popup_rules")) from e
    require_unique_names(rules, source or "popup_rules")
    return rules


_PROJECT_SECTIONS = ("Test Cases", "Modules", "Elements")


def parse_api_data(raw: Any, source: str = "") -> ApiData:
    """API definitions from a mapping with an ``api`` key, or from the api content itself.

    A field the format does not have, or a check that cannot run, raises E0503 naming it, because
    a misspelled ``expected_status`` would otherwise let any response pass.
    """
    prefix = f"{source}: " if source else ""
    # The project loader routes a file by its keys in any case, so a near miss of `api` is named here.
    near_miss = [k for k in raw if str(k).strip().lower() in ("api", "apis") and k != "api"] if isinstance(raw, dict) else []
    if near_miss:
        raise OpticsError(Code.E0503, message=f"{prefix}the top-level key is 'api', not {str(near_miss[0])!r}")
    if isinstance(raw, dict) and "api" in raw:
        # Beside `api`, a file may hold only the sections the readers read, spelled as they read them, so nothing at the top is dropped.
        stray = [k for k in raw if k != "api" and k not in _PROJECT_SECTIONS]
        if stray:
            raise OpticsError(Code.E0503, message=(
                f"{prefix}{str(stray[0])!r} is not a section of the file; API fields go under 'api', "
                "and the only other sections are 'Test Cases', 'Modules' and 'Elements'"))
    content = raw["api"] if isinstance(raw, dict) and "api" in raw else raw
    try:
        return ApiData.model_validate(content)
    except ValidationError as e:
        # An API file holds tokens and passwords, so the error names the field but neither it nor its cause shows the value.
        raise OpticsError(Code.E0503, message=prefix + invalid_fields(e, content, "api", show_values=False)) from None


def require_unique_names(rules: List[PopupRule], source: str) -> None:
    names = [rule.name for rule in rules]
    if len(set(names)) != len(names):
        raise OpticsError(Code.E0501, message=f"{source}: rule names must be unique")


def merge_popup_rules(existing: List[PopupRule], new: List[PopupRule]) -> List[PopupRule]:
    """``existing`` with each rule of ``new`` added, or replacing the one of the same name."""
    replaced = {rule.name: rule for rule in new}
    kept = [replaced.pop(rule.name, rule) for rule in existing]
    return kept + list(replaced.values())
