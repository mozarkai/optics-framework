from uuid import uuid4
from enum import Enum
from typing import Optional, Dict, List, Callable, Any, Literal
from lxml import etree  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, field_validator, model_validator
from optics_framework.common.logging_config import internal_logger, register_marked_secret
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
    next: Optional['TestCaseNode'] = None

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


class TestSuite(BaseModel):
    test_cases_head: Optional[TestCaseNode] = None

    def add_test_case(self, test_case: TestCaseNode):
        if not self.test_cases_head:
            self.test_cases_head = test_case
        else:
            current = self.test_cases_head
            while current.next:
                current = current.next
            current.next = test_case

    def remove_test_case(self, test_case_name: str):
        current = self.test_cases_head
        previous = None
        while current:
            if current.name == test_case_name:
                if previous:
                    previous.next = current.next
                else:
                    self.test_cases_head = current.next
                return
            previous = current
            current = current.next

    def get_test_case(self, test_case_name: str) -> Optional[TestCaseNode]:
        current = self.test_cases_head
        while current:
            if current.name == test_case_name:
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

    def add_element(self, name: str, value: str):
        """Append a value for an element key.

        Args:
            name: element key/name
            value: locator or representation string (xpath, image path, text, etc.)
        """
        register_marked_secret(value)
        if name not in self.elements:
            self.elements[name] = []
        self.elements[name].append(value)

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


class RequestDefinition(BaseModel):
    method: str
    headers: Dict[str, str] = Field(default_factory=dict)
    body: Optional[Any] = None
    timeout: Optional[int] = None


# A schema error names a place (a JSON path or a $ref) and a reason that quotes a value. Each is as long as the
# text it comes from, the server's response or the project's schema, so each is cut to keep a report readable.
MAX_SCHEMA_PLACE_CHARS = 100
MAX_SCHEMA_REASON_CHARS = 200


def clip_middle(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters at its middle, keeping both ends: the explanation of a failure is at its end."""
    if len(text) <= limit:
        return text
    head = (limit - 1) * 2 // 3
    return text[:head] + "…" + text[len(text) - (limit - 1 - head):]


def json_schema_validator(schema: Dict[str, Any]) -> Any:
    """A validator for ``schema``, of the draft its ``$schema`` names, else of Draft 2020-12.

    Its registry holds only the drafts' own meta-schemas, so a ``$ref`` is never downloaded.
    """
    # Imported here so that only a project with a json_schema pays for loading jsonschema.
    from jsonschema.validators import Draft202012Validator, validator_for
    from referencing import Registry
    return validator_for(schema, default=Draft202012Validator)(schema, registry=Registry())


def _refuse_a_bad_ref(resource: Any, resolver: Any, specification: Any, validator_class: Any, seen: set[int]) -> None:
    """Refuse a ``$ref`` or ``$dynamicRef`` that is not in the schema or is no schema, in ``resource``, below it,
    or in a schema one of them points at. ``seen`` holds the schemas already walked, so a recursive schema ends.
    """
    if not isinstance(resource.contents, dict) or id(resource.contents) in seen:
        return
    seen.add(id(resource.contents))
    for keyword in ("$ref", "$dynamicRef"):
        ref = resource.contents.get(keyword)
        if isinstance(ref, str):
            # A $ref can reach a schema that no keyword holds, such as one under "x-hidden", so it is walked too.
            target = _refuse_a_ref(ref, resolver, validator_class)
            target_specification = specification.detect(target.contents)
            _refuse_a_bad_ref(target_specification.create_resource(target.contents), target.resolver,
                              target_specification, validator_class, seen)
    for subresource in resource.subresources():
        _refuse_a_bad_ref(subresource, resolver.in_subresource(subresource), specification.detect(subresource.contents),
                          validator_class, seen)


def _refuse_a_ref(ref: str, resolver: Any, validator_class: Any) -> Any:
    """What ``ref`` points at; refused when ``resolver`` cannot find it, or when it is not a valid schema."""
    from jsonschema.exceptions import SchemaError
    from jsonschema.validators import validator_for
    from referencing.exceptions import Unresolvable
    shown = clip_middle(ref, MAX_SCHEMA_PLACE_CHARS)
    try:
        resolved = resolver.lookup(ref)
    except Unresolvable:
        raise ValueError(
            f"$ref {shown} is not in the schema. Optics does not download schemas: put the definition under $defs."
        ) from None
    # A pointer can reach any value of the schema, such as the "object" of a "type", and only an object or a
    # boolean is a schema; a target with its own $schema is checked against its own draft.
    target = resolved.contents
    target_class = validator_for(target, default=validator_class) if isinstance(target, dict) else validator_class
    try:
        target_class.check_schema(target)
    except SchemaError as e:
        raise ValueError(
            f"$ref {shown} does not point at a valid schema: {clip_middle(e.message, MAX_SCHEMA_REASON_CHARS)}"
        ) from e
    return resolved


class ExpectedResultDefinition(BaseModel):
    expected_status: Optional[int] = None
    json_schema: Optional[Dict[str, Any]] = None
    jsonpath_assertions: Optional[List[Dict[str, Any]]] = None
    extract: Optional[Dict[str, str]] = None

    @field_validator("json_schema")
    @classmethod
    def _refuse_an_invalid_schema(cls, schema: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if schema is None:
            return None
        from jsonschema.exceptions import SchemaError
        from jsonschema_specifications import REGISTRY
        from referencing.jsonschema import DRAFT202012
        validator = json_schema_validator(schema)
        try:
            validator.check_schema(schema)
        except SchemaError as e:
            where = clip_middle(e.json_path, MAX_SCHEMA_PLACE_CHARS)
            raise ValueError(
                f"not a valid JSON Schema at {where}: {clip_middle(e.message, MAX_SCHEMA_REASON_CHARS)}"
            ) from e
        # A $ref is followed only when the response reaches it, so one under an absent property would never fail.
        specification = DRAFT202012.detect(schema)
        root = specification.create_resource(schema)
        _refuse_a_bad_ref(root, REGISTRY.resolver_with_root(root), specification, type(validator), set())
        return schema


class ApiDefinition(BaseModel):
    name: str
    description: Optional[str] = None
    endpoint: str
    request: RequestDefinition
    expected_result: Optional[ExpectedResultDefinition] = None


class ApiCollection(BaseModel):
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


class ApiData(BaseModel):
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
    type: Literal["tap", "back", "alert", "module", "none"] = "none"
    target: Optional[str] = None
    fallback: Optional[str] = None

    @model_validator(mode="after")
    def _tap_alert_and_module_need_a_target(self) -> "PopupAction":
        if self.type in ("tap", "alert", "module") and not self.target:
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


def invalid_fields(error: ValidationError, data: Any, root: str = "") -> str:
    """Each problem in ``error`` as ``path: reason (got value)``, naming a list item by its ``name`` when it has one."""
    return "; ".join(_invalid_field(problem, data, root) for problem in error.errors())


def _child(node: Any, key: Any) -> Any:
    if isinstance(node, dict):
        return node.get(key)
    if isinstance(node, list) and isinstance(key, int) and key < len(node):
        return node[key]
    return None


def _invalid_field(problem: Any, data: Any, path: str) -> str:
    node = data
    for key in problem["loc"]:
        node = _child(node, key)
        name = node.get("name") if isinstance(key, int) and isinstance(node, dict) else None
        if isinstance(name, str):
            path += f"[{name!r}]"
        elif path:
            path += f".{key}"
        else:
            path = str(key)
    reason = problem["msg"].removeprefix("Value error, ")
    value = problem.get("input")
    shown = problem["type"] != "missing" and isinstance(value, (str, int, float, bool))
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


def require_unique_names(rules: List[PopupRule], source: str) -> None:
    names = [rule.name for rule in rules]
    if len(set(names)) != len(names):
        raise OpticsError(Code.E0501, message=f"{source}: rule names must be unique")


def merge_popup_rules(existing: List[PopupRule], new: List[PopupRule]) -> List[PopupRule]:
    """``existing`` with each rule of ``new`` added, or replacing the one of the same name."""
    replaced = {rule.name: rule for rule in new}
    kept = [replaced.pop(rule.name, rule) for rule in existing]
    return kept + list(replaced.values())
