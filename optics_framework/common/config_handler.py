import json
import os
import re
from collections.abc import Mapping
from typing import Annotated, Any, Dict, List, Literal, Optional
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AliasChoices, BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator, model_validator,
)

from optics_framework.common.error import OpticsError, Code
from optics_framework.common.json_text import JsonNumber
from optics_framework.common.logging_config import initialize_handlers, is_secret_entry, register_config_secret
from optics_framework.common.models import PopupRule, invalid_fields, require_unique_names
from optics_framework.common.permissions import Permissions
from optics_framework.common.utils import DEFAULT_APPIUM_URL, promote_appium_options, server_address

_ENV_REFERENCE = re.compile(r"\$(?:\$|\{([A-Za-z_]\w*)(?::-([^}]*))?\}|([A-Za-z_]\w*))")
_RELATIVE_PREFIXES = ("./", "../")
_OUTPUT_PATH_FIELDS = frozenset({"project_path", "execution_output_path", "log_path", "json_path"})
_VERBATIM_FIELDS = frozenset({"popup_rules"})
# Expanded by the driver at connect time, which also masks the referenced values out of its errors.
_DRIVER_EXPANDED = {
    "playwright": frozenset({"url", "headers"}),
    "tn3270": frozenset({"url", "client_key_password"}),
}
# The capabilities that name the one physical thing a source drives or reads; two devices cannot share it.
_PHYSICAL_THING = {
    "appium": ("udid", "appium:udid"),
    "ble": ("serial", "port"),
    "usb_screenshot": ("serial",),
    "camera_screenshot": ("camera_index", "url"),
    "chrome": ("profile",),
}
# Only a phone has a udid: an Appium desktop or TV is the machine at the server's url.
_PHONE_PLATFORMS = frozenset({"android", "ios"})
BASE_KEY = "$from"
DEVICE_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
MAX_YAML_NODES = 1_000_000


def expand_env(value: str) -> str:
    """Replace ``$NAME``, ``${NAME}`` and ``${NAME:-default}`` with the environment; ``$$`` is a literal ``$``."""
    return _ENV_REFERENCE.sub(_env_value, value)


def env_names(value: str) -> list[str]:
    """The NAMEs of the environment references in ``value``."""
    return [braced or bare for braced, _default, bare in _ENV_REFERENCE.findall(value) if braced or bare]


class ProjectYamlError(OpticsError, yaml.YAMLError):
    """A project YAML file the loader refuses; also a YAMLError, so every reader reports it as a bad file."""


def load_project_yaml(path: str, scalars: "ScalarRules | None" = None) -> Any:
    """Parse a project YAML file as ``parse_yaml`` does, refusing alias graphs that expand past ``MAX_YAML_NODES`` nodes."""
    with open(path, encoding="utf-8") as stream:
        return parse_yaml(stream, path, scalars)


def parse_yaml(source: Any, name: str, scalars: "ScalarRules | None" = None) -> Any:
    """Parse YAML text or a stream with the alias limit of ``load_project_yaml``; ``name`` labels errors, and the scalars at a key path of ``scalars`` are typed by its rule (``_ProjectLoader.retyped``)."""
    loader = _ProjectLoader(source)
    try:
        node = _checked_node(loader, name)
        return None if node is None else loader.construct_document(loader.retyped(node, scalars or {}))
    finally:
        loader.dispose()


def compose_yaml(source: Any, name: str) -> yaml.Node | None:
    """The node tree of YAML text, each node marked with where it starts and ends, under the alias limit of ``parse_yaml``."""
    loader = yaml.SafeLoader(source)
    try:
        return _checked_node(loader, name)
    finally:
        loader.dispose()


def _checked_node(loader: yaml.SafeLoader, name: str) -> yaml.Node | None:
    node = loader.get_single_node()
    if node is not None:
        _ExpandedSize(name).count(node)
    return node


class _ExpandedSize:
    """Nodes a YAML graph has once every alias is expanded, counted once per unique node."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.sizes: dict[int, int] = {}
        self.open: set[int] = set()

    def count(self, node: yaml.Node) -> int:
        known = self.sizes.get(id(node))
        if known is not None:
            return known
        if id(node) in self.open:
            raise ProjectYamlError(Code.E0501, message=f"{self.path} has a YAML alias that refers to itself. Write the value out instead.")
        self.open.add(id(node))
        size = 1 + sum(self.count(child) for child in _children(node))
        self.open.discard(id(node))
        if size > MAX_YAML_NODES:
            raise ProjectYamlError(
                Code.E0501,
                message=f"{self.path} expands to more than {MAX_YAML_NODES} values through YAML aliases. Use fewer aliases or split the file.",
            )
        self.sizes[id(node)] = size
        return size


def _children(node: yaml.Node) -> list[yaml.Node]:
    if isinstance(node, yaml.MappingNode):
        return [item for pair in node.value for item in pair]
    return node.value if isinstance(node, yaml.SequenceNode) else []


def resolve_config_file(data: dict, base_dir: Optional[str] = None) -> dict:
    """Expand environment references and, when ``base_dir`` is set, resolve ``./`` paths against it.

    With no ``base_dir``, as in generated code that holds a copy of the file, a path stays as written.
    ``element_sources`` is read as ``elements_sources``; when both are set, ``elements_sources`` wins."""
    resolved = _resolve_fields(_Resolver(base_dir), data)
    _register_secret_values(resolved)
    return resolved


def is_devices_block(value: Any) -> bool:
    """True for the shape of a ``devices`` block: a map that takes entries from ``$from``, or of which one entry at least holds ``driver_sources``."""
    return isinstance(value, dict) and (BASE_KEY in value or any(
        isinstance(entry, DeviceEntry) or isinstance(entry, dict) and "driver_sources" in entry
        for entry in value.values()
    ))


def _resolve_fields(resolver: "_Resolver", data: dict) -> dict:
    if "element_sources" in data:
        data = dict(data)
        data.setdefault("elements_sources", data.pop("element_sources"))
    return {key: _resolve_field(resolver, key, value) for key, value in data.items()}


def _resolve_field(resolver: "_Resolver", key: str, value: Any) -> Any:
    if key in _VERBATIM_FIELDS:
        return value
    if key == "devices" and is_devices_block(value):
        return _resolve_devices(resolver, value)
    if key == "driver_sources" and isinstance(value, list):
        return [resolver.driver(entry) for entry in value]
    return resolver.value(value, key not in _OUTPUT_PATH_FIELDS)


def _resolve_devices(resolver: "_Resolver", block: dict) -> dict:
    """Each device of the block resolved. A ``$from`` value gives devices as they are, and an entry of the file replaces one of its identifier."""
    written = {identifier: _resolve_device(resolver, entry) for identifier, entry in block.items() if identifier != BASE_KEY}
    if BASE_KEY not in block:
        return written
    overridden = {_comparable(identifier) for identifier in written}
    base = {key: value for key, value in _base_map(block[BASE_KEY]).items() if _comparable(str(key)) not in overridden}
    devices = {**base, **written}
    if not is_devices_block(devices):
        raise OpticsError(
            Code.E0501,
            message=f"The config takes its devices from {_named(block[BASE_KEY])}, but no device of that value holds driver_sources.",
        )
    return devices


def _resolve_device(resolver: "_Resolver", entry: Any) -> Any:
    """A device entry resolves as the top level does; its values take environment references and are never paths."""
    if not isinstance(entry, dict):
        return entry
    resolved = _resolve_fields(resolver, {key: value for key, value in entry.items() if key != "values"})
    values = entry.get("values")
    if isinstance(values, dict):
        values = {name: expand_env(value) if isinstance(value, str) else value for name, value in values.items()}
    return {**resolved, "values": values} if "values" in entry else resolved


class _Resolver:
    """Resolves one config file; a container that YAML aliases share is resolved once and stays shared."""

    def __init__(self, base_dir: Optional[str]) -> None:
        self.base_dir = base_dir
        self.done: dict[tuple[int, bool, frozenset[str]], Any] = {}

    def driver(self, entry: Any) -> Any:
        if not isinstance(entry, dict):
            return self.value(entry, True)
        return {name: self.value(details, True, _DRIVER_EXPANDED.get(name, frozenset())) for name, details in entry.items()}

    def value(self, value: Any, must_exist: bool, keep: frozenset[str] = frozenset()) -> Any:
        if isinstance(value, (dict, list)):
            key = (id(value), must_exist, keep)
            if key not in self.done:
                self.done[key] = self._map(value, must_exist, keep) if isinstance(value, dict) else [
                    self.value(item, must_exist, keep) for item in value
                ]
            return self.done[key]
        if not isinstance(value, str):
            return value
        value = expand_env(value)
        if self.base_dir is None or not value.startswith(_RELATIVE_PREFIXES):
            return value
        path = os.path.abspath(os.path.join(self.base_dir, value))
        if must_exist and not os.path.exists(path):
            raise OpticsError(Code.E0501, message=f"The config refers to {value}, but {path} does not exist.")
        return path

    def _map(self, value: dict, must_exist: bool, keep: frozenset[str]) -> dict:
        resolved = {
            key: _checked(item) if key in keep else self.value(item, must_exist, keep)
            for key, item in value.items()
            if key != BASE_KEY
        }
        return {**_base_map(value[BASE_KEY]), **resolved} if BASE_KEY in value else resolved


def _base_map(reference: Any) -> dict:
    """The JSON object a ``$from`` value names; the keys beside ``$from`` override it."""
    try:
        base = json.loads(expand_env(reference))
    except (TypeError, json.JSONDecodeError):
        base = None
    if not isinstance(base, dict):
        raise OpticsError(Code.E0501, message=f"The config takes $from: {_named(reference)}, but its value is not a JSON object.")
    return base


def _named(reference: Any) -> str:
    """A ``$from`` value as an error shows it: the reference as written, and never a value written in its place."""
    return reference if isinstance(reference, str) and env_names(reference) else "a value"


def _checked(value: Any) -> Any:
    """Raise for an unset reference in ``value``, but return it unexpanded."""
    if isinstance(value, dict):
        if BASE_KEY in value:
            raise OpticsError(
                Code.E0501,
                message="The config takes $from in a map the driver expands at run time, such as Playwright headers. Give its keys one by one.",
            )
        for item in value.values():
            _checked(item)
    elif isinstance(value, str):
        expand_env(value)
    return value


def _env_value(reference: re.Match[str]) -> str:
    if reference.group(0) == "$$":
        return "$"
    braced, default, bare = reference.groups()
    name = braced or bare
    value = os.environ.get(name) or default
    if value is None:
        raise OpticsError(
            Code.E0501,
            message=f"The config uses {reference.group(0)}, but the {name} environment variable is not set or is empty.",
        )
    register_config_secret(name, value)
    return value


class DependencyConfig(BaseModel):
    """Configuration for all dependency types."""
    enabled: bool
    url: Optional[str] = None
    capabilities: Dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(arbitrary_types_allowed=True)


def _register_secret_values(value: Any, name: str = "", seen: set[tuple[int, str]] | None = None) -> None:
    """Mask secret-named string values of a config file, such as ``appium:keystorePassword``, in logs and reports."""
    seen = set() if seen is None else seen
    if isinstance(value, (dict, list)):
        if (id(value), name) in seen:
            return
        seen.add((id(value), name))
    if isinstance(value, dict):
        for key, item in value.items():
            _register_secret_values(item, str(key), seen)
    elif isinstance(value, list):
        for item in value:
            _register_secret_values(item, name, seen)
    elif is_secret_entry(name, value):
        register_config_secret(name, value)


class NLAgentConfig(BaseModel):
    """Settings of the natural-language agent in ``optics live``."""
    vision: Literal["auto", "always", "never"] = "auto"
    max_steps: int = Field(default=15, ge=1)
    escalation_model: str = ""


Sources = List[Dict[str, DependencyConfig]]


def _quoted_text(value: Any) -> str:
    if not isinstance(value, str):
        # YAML reads 0123 as 83 and 12:30 as 750, so a value that is not text may not be what the file shows.
        raise ValueError("put the value in quotes, or YAML does not read it as text")
    return value


LEASE_PROVIDER = re.compile(r"[a-z][a-z0-9_]*")
# A pool device leased from an entry is the entry's identifier with this and its number: galaxy-1, galaxy-2.
LEASED_SEPARATOR = "-"


def _validate_http_url(url: str, label: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{label} must be an http:// or https:// URL, got '{url}'")
    return url


class LeaseConfig(BaseModel):
    """Lease the devices of an entry from a provider, such as a device cloud, instead of naming one device.

    The entry's own driver settings say which devices and how to reach them (a cloud's device selector, its
    credentials); ``count`` is how many the pool leases, and ``wait_s`` how long one may wait for a free device."""
    provider: str
    count: int = Field(default=1, ge=1, le=100)
    wait_s: float = Field(default=600.0, ge=0, allow_inf_nan=False)
    # The provider's REST API, when it is not the provider's own default (a private or regional deployment).
    api: Optional[str] = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("provider")
    @classmethod
    def _provider_name(cls, provider: str) -> str:
        if not LEASE_PROVIDER.fullmatch(provider):
            raise ValueError(f"'{provider}' is not a provider name; use lower-case letters, digits and '_'")
        return provider

    @field_validator("api")
    @classmethod
    def _api_url(cls, api: Optional[str]) -> Optional[str]:
        return _validate_http_url(api, "lease.api") if api is not None else None


class DeviceEntry(BaseModel):
    """One device of a ``devices`` block: its own stack, laid over the top-level settings, and its values."""
    driver_sources: Sources
    lease: Optional[LeaseConfig] = None
    elements_sources: Optional[Sources] = Field(
        default=None, validation_alias=AliasChoices("elements_sources", "element_sources"))
    text_detection: Optional[Sources] = None
    image_detection: Optional[Sources] = None
    llm_models: Optional[Sources] = None
    permissions: Optional[Permissions] = None
    popup_rules: Optional[List[PopupRule]] = None
    values: Dict[str, Annotated[str, BeforeValidator(_quoted_text)]] = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid")

    @field_validator("popup_rules")
    @classmethod
    def _unique_popup_rule_names(cls, rules: Optional[List[PopupRule]]) -> Optional[List[PopupRule]]:
        if rules is not None and len({rule.name for rule in rules}) != len(rules):
            raise ValueError("rule names must be unique")
        return rules

    @model_validator(mode="after")
    def _has_an_enabled_driver(self) -> "DeviceEntry":
        if not any(details.enabled for source in self.driver_sources for details in source.values()):
            raise ValueError("needs an enabled driver in its driver_sources")
        if self.lease is not None:
            enabled = [name for source in self.driver_sources for name, details in source.items() if details.enabled]
            driver = self.leased_driver()
            if enabled != ["appium"] or driver is None or driver.url is None:
                raise ValueError("leases its devices, so it needs one enabled appium driver with the provider's hub URL")
            _validate_http_url(driver.url, "appium.url")
        return self

    def leased_driver(self) -> Optional[DependencyConfig]:
        """The driver a leased device connects with: the provider grants a session on its WebDriver hub."""
        return next((details for source in self.driver_sources for name, details in source.items()
                     if name == "appium" and details.enabled and details.url), None)


def _comparable(identifier: str) -> str:
    # Failure files carry the identifier: some file systems ignore case, and a file name drops the '-'.
    return identifier.casefold().replace("-", "")


def _phone_platform(caps: Dict[str, Any]) -> bool:
    return str(caps.get("platformName") or caps.get("appium:platformName")).lower() in _PHONE_PLATFORMS


def _server_of(kind: str, details: DependencyConfig) -> Optional[str]:
    """A phone is at its server's url and a browser profile in its browser; None is this machine, or any browser."""
    if kind == "appium":
        return server_address(details.url or DEFAULT_APPIUM_URL)
    if kind == "chrome":
        return str(details.capabilities.get("browser") or "").strip().casefold() or None
    return None


def _refuse_shared_hardware(kind: str, keys: tuple[str, ...], users: Dict[str, List[DependencyConfig]]) -> None:
    """Refuse a device that does not name its own ``kind``, and one that names the ``kind`` of another device."""
    taken: Dict[tuple[str, str], List[tuple[Optional[str], str]]] = {}
    for identifier, details in ((identifier, details) for identifier, found in users.items() for details in found):
        caps = promote_appium_options(details.capabilities)
        key = next((key for key in keys if caps.get(key) is not None), None)
        if key is None and kind == "appium":
            # An Appium server or a device farm picks the phone; the connect step refuses one phone for two devices.
            continue
        if key is None:
            other = next(user for user in users if user != identifier)
            raise ValueError(
                f"devices: {identifier} sets no {keys[0]} for {kind}, and {other} uses {kind} too, so both can take the same one;"
                f" set {keys[0]} in the own entry of each device")
        name = key.removeprefix("appium:")
        # 0 and "0" are one camera.
        where, value = _server_of(kind, details), str(caps[key])
        holders = taken.setdefault((name, value), [])
        other = next((who for place, who in holders if who != identifier and (place == where or None in (place, where))), None)
        if other is not None:
            raise ValueError(
                f"devices: {other} and {identifier} both name {name} {value} for {kind};"
                f" set a different {name} in the own entry of each device")
        holders.append((where, identifier))


class Config(BaseModel):
    """Default configuration structure."""
    console: bool = True
    driver_sources: Sources = Field(default_factory=list)
    elements_sources: Sources = Field(default_factory=list)
    text_detection: Sources = Field(default_factory=list)
    image_detection: Sources = Field(default_factory=list)
    llm_models: Sources = Field(default_factory=list)
    file_log: bool = False
    json_log: bool = False
    save_captures: bool = True
    remote_caller: bool = False
    json_path: Optional[str] = None
    log_level: str = "INFO"
    log_path: Optional[str] = None
    name: Optional[str] = None
    project_path: Optional[str] = None
    execution_output_path: Optional[str] = None
    include: Optional[List[str]] = None
    exclude: Optional[List[str]] = None
    event_attributes_json: Optional[str] = None
    halt_duration: float = 0.1
    ai_self_heal: bool = False
    strict_element_match: bool = False
    ocr_while_waiting: bool = True
    nl_agent: NLAgentConfig = Field(default_factory=NLAgentConfig)
    popup_rules: List[PopupRule] = Field(default_factory=list)
    permissions: Permissions = Field(default_factory=dict)
    devices: Dict[str, DeviceEntry] = Field(default_factory=dict)

    @field_validator("devices", mode="before")
    @classmethod
    def _devices_block_only(cls, devices: Any) -> Any:
        # Config ignores a key it does not know, and a config written before the block may hold its own ``devices``.
        if not is_devices_block(devices):
            return {}
        if BASE_KEY in devices:
            raise ValueError(f"{BASE_KEY} gives the devices only when a run reads config.yaml; write each device out to use it here")
        return devices

    @field_validator("devices")
    @classmethod
    def _device_identifiers(cls, devices: Dict[str, DeviceEntry]) -> Dict[str, DeviceEntry]:
        seen: Dict[str, str] = {}
        for identifier in devices:
            if not DEVICE_IDENTIFIER.fullmatch(identifier):
                raise ValueError(f"'{identifier}' is not a device identifier; use letters, digits, '-' and '_'")
            twin = seen.setdefault(_comparable(identifier), identifier)
            if twin != identifier:
                how = "case" if twin.casefold() == identifier.casefold() else "'-'"
                raise ValueError(f"'{twin}' and '{identifier}' differ only by {how}")
        return devices

    @model_validator(mode="after")
    def _leased_names_are_free(self) -> "Config":
        taken = {_comparable(identifier): identifier for identifier in self.devices}
        for identifier in self.devices:
            for device in self.leased_names(identifier):
                if device == identifier:
                    continue
                key = _comparable(device)
                if key in taken:
                    raise ValueError(f"devices: {identifier} leases {device}, which conflicts with {taken[key]}")
                taken[key] = device
        return self

    def leased_names(self, identifier: str) -> List[str]:
        """The pool devices of an entry: itself, or ``<entry>-1`` to ``<entry>-<count>`` when it leases several."""
        lease = self.devices[identifier].lease
        if lease is None or lease.count == 1:
            return [identifier]
        return [f"{identifier}{LEASED_SEPARATOR}{number}" for number in range(1, lease.count + 1)]

    @model_validator(mode="after")
    def _no_driver_beside_devices(self) -> "Config":
        enabled = [name for source in self.driver_sources for name, details in source.items() if details.enabled]
        if self.devices and enabled:
            raise ValueError(
                f"driver_sources: {enabled[0]} is enabled beside a devices block; give each device its own driver and disable this one"
            )
        return self

    @model_validator(mode="after")
    def _each_device_has_its_own_hardware(self) -> "Config":
        for kind, keys in _PHYSICAL_THING.items():
            users = {identifier: found for identifier in self.devices if (found := self._hardware(identifier, kind))}
            if len(users) > 1:
                _refuse_shared_hardware(kind, keys, users)
        return self

    def _hardware(self, identifier: str, kind: str) -> List[DependencyConfig]:
        """Each enabled ``kind`` source of a device that is hardware one device alone can use."""
        entry = self.devices[identifier]
        elements = entry.elements_sources if entry.elements_sources is not None else self._shared_element_sources(identifier)
        found = [source[kind] for source in [*entry.driver_sources, *elements] if kind in source and source[kind].enabled]
        if kind != "appium":
            return found
        return [details for details in found if _phone_platform(promote_appium_options(details.capabilities))]

    @field_validator("popup_rules")
    @classmethod
    def _unique_popup_rule_names(cls, rules: List[PopupRule]) -> List[PopupRule]:
        require_unique_names(rules, "popup_rules")
        return rules

    def __init__(self, **data):
        super().__init__(**data)
        if not self.driver_sources:
            self.driver_sources = [
                {"appium": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"selenium": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"ble": DependencyConfig(enabled=False, url=None, capabilities={})},
            ]
        if not self.elements_sources:
            self.elements_sources = [
                {"appium_find_element": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"appium_page_source": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"appium_screenshot": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"camera_screenshot": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"selenium_find_element": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"selenium_screenshot": DependencyConfig(enabled=False, url=None, capabilities={})},
            ]
        if not self.text_detection:
            self.text_detection = [
                {"apple_vision": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"rapidocr": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"easyocr": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"pytesseract": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"google_vision": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"remote_ocr": DependencyConfig(enabled=False, url=None, capabilities={})},
            ]
        if not self.image_detection:
            self.image_detection = [
                {"templatematch": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"remote_oir": DependencyConfig(enabled=False, url=None, capabilities={})},
            ]
        if not self.llm_models:
            self.llm_models = [
                {"gemini": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"openai": DependencyConfig(enabled=False, url=None, capabilities={})},
                {"anthropic": DependencyConfig(enabled=False, url=None, capabilities={})},
            ]

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def for_device(self, identifier: str) -> "Config":
        """The config of one device of the ``devices`` block: its entry laid over the top-level settings."""
        own = {field: value for field, value in self.devices[identifier]
               if field not in ("values", "lease") and value is not None}
        own.setdefault("elements_sources", self._shared_element_sources(identifier))
        if "popup_rules" in own:
            # The first rule that matches wins, so the device's rules come before the shared ones.
            names = {rule.name for rule in own["popup_rules"]}
            own["popup_rules"] = [*own["popup_rules"], *(rule for rule in self.popup_rules if rule.name not in names)]
        # A session changes its config, so the deep copy leaves no list or mapping shared between two devices.
        return self.model_copy(update={**own, "devices": {}}).model_copy(deep=True)

    def lease_device(self, device: str, entry: str, capabilities: Optional[Dict[str, Any]] = None) -> None:
        """Add ``device``, leased from the entry ``entry``: that entry with the capabilities its provider granted."""
        own = self.devices[entry]
        driver = own.leased_driver()
        sources = [
            {
                name: details.model_copy(update={"capabilities": capabilities})
                if capabilities is not None and details is driver
                else details
                for name, details in source.items()
            }
            for source in own.driver_sources
        ]
        self.devices = {**self.devices, device: own.model_copy(update={"driver_sources": sources, "lease": None})}

    def _shared_element_sources(self, identifier: str) -> Sources:
        """The top-level element sources, without those of a driver that only another device has."""
        drivers = {
            device: {name for source in entry.driver_sources for name, details in source.items() if details.enabled}
            for device, entry in self.devices.items()
        }
        return sources_of_device(self.elements_sources, drivers, identifier)

    @property
    def capture_dir(self) -> Optional[str]:
        """Where screenshots, page sources and other screen captures go; None when captures are off."""
        return self.execution_output_path if self.save_captures else None

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a config attribute by key, returning default if not present.
        """
        return getattr(self, key, default)


def sources_of_device(sources: list, drivers: dict[str, set[str]], identifier: str) -> list:
    """``sources`` without the element sources of a driver that only another device has; ``drivers`` holds each device's enabled drivers."""
    of_others = set().union(*drivers.values()) - drivers[identifier]
    # An element source is named after its driver: appium_find_element is for the appium driver.
    return [kept for source in sources
            if (kept := {name: details for name, details in source.items() if name.split("_")[0] not in of_others})]


def config_from(data: Mapping[str, Any]) -> Config:
    """``Config(**data)``; a value that is not valid raises E0501 naming its field and the value."""
    try:
        return Config(**data)
    except ValidationError as e:
        raise OpticsError(Code.E0501, message=invalid_fields(e, data)) from e


def deep_merge(c1: Config, c2: Config) -> Config:
    """
    Recursively merge two Config objects, giving priority to c2.

    Note on list-valued keys: a list in ``c2`` REPLACES the one in ``c1``
    wholesale — it is not merged item-by-item. This matters for a project's
    ``driver_sources``/``elements_sources`` etc.: a project that lists its
    sources overrides the defaults' source list rather than appending to it.
    """
    d1 = c1.model_dump()
    d2 = c2.model_dump()

    def _merge_dicts(d1, d2):
        merged = d1.copy()
        for key, value in d2.items():
            if (
                isinstance(value, Mapping)
                and key in merged
                and isinstance(merged[key], Mapping)
            ):
                merged[key] = _merge_dicts(dict(merged[key]), dict(value))
            else:
                merged[key] = value
        return merged

    merged_dict = _merge_dicts(d1, d2)
    return Config(**merged_dict)


class ConfigHandler:
    """Holds a project's resolved configuration.

    Configuration is always project-specific: the runner loads a project's own
    ``config.yaml`` directly (see ``optics execute``/``optics.py``). There is no
    global config layer anymore — the old ``~/.optics/global_config.yaml`` was
    edited by ``optics config`` but never read on the execution path, so it has
    been removed."""

    DEPENDENCY_KEYS: List[str] = [
        "driver_sources",
        "elements_sources",
        "text_detection",
        "image_detection",
        "llm_models"
    ]

    def __init__(self, config: Config):
        self.project_name: Optional[str] = None
        if config.execution_output_path is None:
            if config.project_path is not None:
                config.execution_output_path = os.path.join(
                    config.project_path, "execution_output"
                )
            else:
                config.execution_output_path = os.path.join(
                    os.getcwd(), "execution_output"
                )
            os.makedirs(config.execution_output_path, exist_ok=True)

        self.config: Config = config
        self._enabled_configs: Dict[str, List[str]] = {}
        self._precompute_enabled_configs()
        initialize_handlers(self.config)

    def set_project(self, project_name: str) -> None:
        self.project_name = project_name

    def update_config(self, new_config: dict) -> None:
        """
        Update the current configuration with a new configuration dictionary or Config object.
        This will merge the new configuration into the existing one.
        """
        current_config = self.config
        if isinstance(new_config, dict):
            new_config_obj = Config(**new_config)
        elif isinstance(new_config, Config):
            new_config_obj = new_config
        else:
            raise OpticsError(Code.E0503, message="new_config must be a dict or Config object")
        merged_config = deep_merge(current_config, new_config_obj)
        self.config = merged_config
        self._precompute_enabled_configs()

    def _is_enabled(self, details: Any) -> bool:
        """Check if a configuration is enabled."""
        return details.enabled

    def _precompute_enabled_configs(self) -> None:
        """Precompute enabled configuration names for each dependency type."""
        for key in self.DEPENDENCY_KEYS:
            dependencies = getattr(self.config, key, [])
            self._enabled_configs[key] = [
                name for item in dependencies
                for name, details in item.items()
                if self._is_enabled(details)
            ]

    def get_dependency_config(self, dependency_type: str, name: str) -> Optional[Dict[str, Any]]:
        for item in getattr(self.config, dependency_type):
            if name in item and item[name].enabled:
                return {
                    "url": item[name].url,
                    "capabilities": item[name].capabilities
                }
        return None

    def get(self, key: str, default: Any = None) -> Any:
        if key in self.DEPENDENCY_KEYS:
            return self._enabled_configs.get(key, default if default is not None else [])
        return getattr(self.config, key, default)


_AUTH_SCHEME_PREFIX = re.compile(
    r"^(?:Bearer|Basic|Digest|Token|ApiKey|Negotiate|HOBA|Mutual)\s+",
    re.IGNORECASE,
)


def mask_env_defaults(value: str, mask: str = "****") -> str:
    """Redact literal fragments and non-empty ``${NAME:-default}`` fallbacks, preserving ``${NAME}`` tokens and leading auth schemes."""
    scheme = _AUTH_SCHEME_PREFIX.match(value)
    prefix = scheme.group(0) if scheme else ""
    rest = value[len(prefix):]
    parts: list[str] = []
    pos = 0
    for match in _ENV_REFERENCE.finditer(rest):
        if match.start() > pos:
            parts.append(mask)
        braced, default, bare = match.groups()
        if braced and default and default != mask:
            parts.append(f"${{{braced}:-{mask}}}")
        elif braced or bare:
            parts.append(match.group(0))
        else:
            parts.append(mask)
        pos = match.end()
    if pos < len(rest):
        parts.append(mask)
    return prefix + "".join(parts)


ANY_KEY = "*"
# How a scalar at a key path is typed (``_ProjectLoader._text_tag`` and ``_json_tag``).
ScalarRule = Literal["text", "json"]
ScalarRules = Mapping[tuple[str, ...], ScalarRule]
_YAML_TAG = "tag:yaml.org,2002:"
_STR_TAG, _BOOL_TAG, _NULL_TAG, _INT_TAG, _MERGE_TAG = (_YAML_TAG + kind for kind in ("str", "bool", "null", "int", "merge"))
_JSON_NUMBER_TAG = "tag:optics-framework.org,2026:json-number"
_TYPE_GUESS_TAGS = frozenset(_YAML_TAG + kind for kind in ("bool", "float", "int", "timestamp"))
_BOOL_SPELLINGS = frozenset({"true", "True", "TRUE", "false", "False", "FALSE"})
_NULL_SPELLINGS = frozenset({"", "~", "null", "Null", "NULL"})


class _ProjectLoader(yaml.SafeLoader):
    """A SafeLoader that notes the tag a file writes on each scalar, which a node does not say, and types the scalars at
    the key paths ``parse_yaml`` names by their rule (``retyped``), constructing a number the "json" rule keeps the
    text of as a ``JsonNumber``."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._tags: dict[yaml.Node, str] = {}
        self._copies: dict[tuple[yaml.Node, ScalarRule], yaml.Node] = {}

    def compose_scalar_node(self, anchor: str | None) -> yaml.ScalarNode:
        tag = self.peek_event().tag
        node = super().compose_scalar_node(anchor)
        if tag is not None:
            self._tags[node] = tag
        return node

    def retyped(self, node: yaml.Node, scalars: ScalarRules) -> yaml.Node:
        """``node`` with what sits at a key path of ``scalars`` (``ANY_KEY`` for any key) typed by that path's rule.

        Merge keys on the way are expanded in place first, as construction would, so what they bring in is reached too.
        The rest is rebuilt from copies, since an alias elsewhere, such as a header shared with a body, may share a
        node; a node that several paths of one rule share gets one copy."""
        if () in scalars:
            return self._copy(node, scalars[()])
        if not scalars or not isinstance(node, yaml.MappingNode):
            return node
        self.flatten_mapping(node)
        pairs = []
        for key, value in node.value:
            below: dict[tuple[str, ...], ScalarRule] = {}
            if isinstance(key, yaml.ScalarNode):
                below = {path[1:]: rule for path, rule in scalars.items() if path[0] in (ANY_KEY, key.value)}
            pairs.append((key, self.retyped(value, below)))
        return yaml.MappingNode(node.tag, pairs, node.start_mark, node.end_mark, node.flow_style)

    def _guessed(self, node: yaml.ScalarNode) -> bool:
        """Whether YAML guessed the scalar's type: it is neither quoted, a block nor tagged."""
        return node.style is None and node not in self._tags

    def _copy(self, node: yaml.Node, rule: ScalarRule) -> yaml.Node:
        shared = (node, rule)
        if shared not in self._copies:
            if isinstance(node, yaml.ScalarNode):
                tag = self._json_tag(node) if rule == "json" else self._text_tag(node)
                self._copies[shared] = yaml.ScalarNode(tag, node.value, node.start_mark, node.end_mark, node.style)
            elif isinstance(node, yaml.SequenceNode):
                items = [self._copy(item, rule) for item in node.value]
                self._copies[shared] = yaml.SequenceNode(node.tag, items, node.start_mark, node.end_mark, node.flow_style)
            else:
                pairs = [(self._key(key, rule), self._copy(value, rule)) for key, value in node.value]
                self._copies[shared] = yaml.MappingNode(node.tag, pairs, node.start_mark, node.end_mark, node.flow_style)
        return self._copies[shared]

    def _key(self, key: yaml.Node, rule: ScalarRule) -> yaml.Node:
        """A merge key stays one; under the JSON rule any other unquoted, untagged key is text, as JSON's keys are,
        ``~`` and ``null`` included."""
        if not isinstance(key, yaml.ScalarNode):
            return self._copy(key, rule)
        if key.tag == _MERGE_TAG:
            return key
        if rule == "json" and self._guessed(key):
            return yaml.ScalarNode(_STR_TAG, key.value, key.start_mark, key.end_mark, key.style)
        return self._copy(key, rule)

    @staticmethod
    def _text_tag(node: yaml.ScalarNode) -> str:
        """The "text" rule: text where YAML would read a number, a boolean or a date, an explicit tag such as ``!!int``
        included; null, ``~`` and an empty value are still no value."""
        return _STR_TAG if node.tag in _TYPE_GUESS_TAGS else node.tag

    def _json_tag(self, node: yaml.ScalarNode) -> str:
        """The "json" rule: a value written with the non-specific tag ``!`` is text, as YAML says, and one YAML would
        guess a type for is typed by ``_guessed_json_tag``. Any other quoted, block or tagged value is read as YAML reads it."""
        if self._tags.get(node) == "!":
            return _STR_TAG
        return self._guessed_json_tag(node.value) if self._guessed(node) else node.tag

    @staticmethod
    def _guessed_json_tag(text: str) -> str:
        """A boolean or no value as YAML 1.2 spells them (``true``, ``False``, ``NULL``, ``~``, an empty value; not YAML
        1.1's ``yes``, ``no``, ``on`` and ``off``), a number as JSON writes one, with a fraction, an exponent or ``-0`` as
        a ``JsonNumber`` that keeps its text, and anything else (``0123``, ``12:30``, ``NO``, ``1_000``, ``.5``, ``1.``,
        ``.nan``, ``NaN``, ``+1``, a date) as the text written."""
        if text in _BOOL_SPELLINGS:
            return _BOOL_TAG
        if text in _NULL_SPELLINGS:
            return _NULL_TAG
        try:
            number = json.loads(text, parse_constant=_ProjectLoader._refuse_constant)
        except ValueError:
            return _STR_TAG
        return _JSON_NUMBER_TAG if isinstance(number, float) or text.startswith("-0") else _INT_TAG

    @staticmethod
    def _refuse_constant(name: str) -> Any:
        raise ValueError(f"{name} is not a JSON number")

    def _json_number(self, node: yaml.ScalarNode) -> JsonNumber:
        """The constructor of ``_JSON_NUMBER_TAG``, which a file can also write by hand, so the text must be a number
        JSON writes with a fraction or an exponent: the body sends it as it is."""
        if self._guessed_json_tag(node.value) != _JSON_NUMBER_TAG:
            raise yaml.constructor.ConstructorError(None, None, f"{node.value!r} is not a JSON number", node.start_mark)
        return JsonNumber(node.value)


_ProjectLoader.add_constructor(_JSON_NUMBER_TAG, _ProjectLoader._json_number)
