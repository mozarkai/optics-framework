from copy import deepcopy
import json
import os
import re
from urllib.parse import urlsplit
from collections.abc import Mapping
from typing import Any, Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from optics_framework.common.error import OpticsError, Code
from optics_framework.common.logging_config import initialize_handlers, is_secret_entry, register_config_secret
from optics_framework.common.models import PopupRule, invalid_fields, require_unique_names
from optics_framework.common.permissions import Permissions
from optics_framework.common.utils import promote_appium_options, server_address

_ENV_REFERENCE = re.compile(r"\$(?:\$|\{([A-Za-z_]\w*)(?::-([^}]*))?\}|([A-Za-z_]\w*))")
_RELATIVE_PREFIXES = ("./", "../")
_OUTPUT_PATH_FIELDS = frozenset({"project_path", "execution_output_path", "log_path", "json_path"})
_VERBATIM_FIELDS = frozenset({"popup_rules"})
# Expanded by the driver at connect time, which also masks the referenced values out of its errors.
_DRIVER_EXPANDED = {"playwright": frozenset({"url", "headers"})}
_BASE_KEY = "$from"
_SOURCE_LIST_FIELDS = frozenset({
    "driver_sources",
    "elements_sources",
    "text_detection",
    "image_detection",
    "llm_models",
})
_DEVICE_ENTRY_KEYS = frozenset({
    _BASE_KEY,
    "element_sources",
    "popup_rules",
    "permissions",
    "values",
    *_SOURCE_LIST_FIELDS,
})
_DRIVER_ELEMENT_PREFIXES = ("appium_", "selenium_", "playwright_")
DEVICE_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RESERVED_DEVICE_IDS = frozenset({"junit_output.xml"})
MAX_YAML_NODES = 1_000_000


def is_devices_block(data: Any) -> bool:
    """True when ``data`` declares a ``devices`` mapping for project configuration."""
    if not isinstance(data, dict):
        return False
    devices = data.get("devices")
    if not isinstance(devices, dict) or not devices:
        return False
    return all(
        isinstance(entry, dict) and (not entry or bool(_DEVICE_ENTRY_KEYS & entry.keys()))
        for entry in devices.values()
    )


def expand_env(value: str) -> str:
    """Replace ``$NAME``, ``${NAME}`` and ``${NAME:-default}`` with the environment; ``$$`` is a literal ``$``."""
    return _ENV_REFERENCE.sub(_env_value, value)


def env_names(value: str) -> list[str]:
    """The NAMEs of the environment references in ``value``."""
    return [braced or bare for braced, _default, bare in _ENV_REFERENCE.findall(value) if braced or bare]


class ProjectYamlError(OpticsError, yaml.YAMLError):
    """A project YAML file the loader refuses; also a YAMLError, so every reader reports it as a bad file."""


def load_project_yaml(path: str) -> Any:
    """Parse a project YAML file, refusing alias graphs that would expand past ``MAX_YAML_NODES`` nodes."""
    with open(path, encoding="utf-8") as stream:
        return parse_yaml(stream, path)


def parse_yaml(source: Any, name: str) -> Any:
    """Parse YAML text or a stream with the alias limit of ``load_project_yaml``; ``name`` labels errors."""
    loader = yaml.SafeLoader(source)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        _ExpandedSize(name).count(node)
        return loader.construct_document(node)
    finally:
        loader.dispose()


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


def resolve_config_file(data: dict, base_dir: str) -> dict:
    """Expand environment references and resolve ``./`` paths against ``base_dir`` in a parsed config file.

    ``element_sources`` is read as ``elements_sources``; when both are set, ``elements_sources`` wins."""
    if "element_sources" in data:
        data = dict(data)
        data.setdefault("elements_sources", data.pop("element_sources"))
    resolver = _Resolver(base_dir)
    resolved = {key: _resolve_field(resolver, key, value) for key, value in data.items()}
    _register_secret_values(resolved)
    return resolved


def _resolve_field(resolver: "_Resolver", key: str, value: Any) -> Any:
    if key in _VERBATIM_FIELDS:
        return value
    if key == "devices" and isinstance(value, dict):
        return _resolve_devices(resolver, value)
    if key == "driver_sources" and isinstance(value, list):
        return [resolver.driver(entry) for entry in value]
    return resolver.value(value, key not in _OUTPUT_PATH_FIELDS)


def _resolve_devices(resolver: "_Resolver", raw_devices: dict[str, Any]) -> dict[str, Any]:
    """Expand ``$from`` inheritance and resolve env/path values for each entry in ``devices``."""
    _require_string_device_ids(raw_devices)
    cache: dict[str, dict[str, Any]] = {}
    out: dict[str, Any] = {}
    for name, entry in raw_devices.items():
        if not isinstance(entry, dict):
            out[name] = resolver.value(entry, True)
            continue
        merged = _resolve_device(str(name), raw_devices, cache, [])
        out[name] = {k: _resolve_field(resolver, k, v) for k, v in merged.items()}
    return out


def _require_string_device_ids(raw_devices: Mapping[Any, Any]) -> None:
    for name in raw_devices:
        if not isinstance(name, str):
            raise OpticsError(Code.E0501, message=f"device id {name!r} must be text; quote it in config.yaml.")


def _normalize_device_entry_dict(entry: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(entry)
    if "element_sources" in normalized:
        normalized.setdefault("elements_sources", normalized.pop("element_sources"))
    return normalized


def _resolve_device(
    name: str,
    raw_devices: Mapping[str, Any],
    cache: dict[str, dict[str, Any]],
    stack: list[str],
    *,
    allow_env_json: bool = True,
) -> dict[str, Any]:
    if name in cache:
        return deepcopy(cache[name])
    if name in stack:
        chain = " -> ".join([*stack, name])
        raise OpticsError(Code.E0501, message=f"devices.{name}: circular $from reference ({chain})")
    entry = _normalize_device_entry_dict(raw_devices[name])
    if _BASE_KEY not in entry:
        cache[name] = entry
        return deepcopy(entry)
    ref = entry[_BASE_KEY]
    if isinstance(ref, str) and ref in raw_devices and isinstance(raw_devices[ref], Mapping):
        base = _resolve_device(ref, raw_devices, cache, [*stack, name], allow_env_json=allow_env_json)
    elif allow_env_json and isinstance(ref, str) and (env_names(ref) or ref.lstrip().startswith("{")):
        base = _normalize_device_entry_dict(_base_map(ref))
    elif not allow_env_json and isinstance(ref, str) and (env_names(ref) or ref.lstrip().startswith("{")):
        return dict(raw_devices[name])
    else:
        raise OpticsError(Code.E0501, message=f"devices.{name}: $from references unknown device {ref!r}.")
    merged = _merge_device_dicts(base, entry)
    cache[name] = merged
    return deepcopy(merged)


def _merge_device_dicts(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if key == _BASE_KEY:
            continue
        if key in _SOURCE_LIST_FIELDS and isinstance(merged.get(key), list) and isinstance(val, list):
            merged[key] = _merge_source_lists(merged[key], val)
        elif isinstance(merged.get(key), Mapping) and isinstance(val, Mapping):
            merged[key] = _deep_merge_mappings(merged[key], val)
        else:
            merged[key] = deepcopy(val)
    return merged


def _merge_source_lists(base_list: list[Any], override_list: list[Any]) -> list[Any]:
    base_by_name: dict[str, Mapping[str, Any]] = {}
    for item in base_list:
        if isinstance(item, Mapping) and len(item) == 1:
            name, cfg = next(iter(item.items()))
            if isinstance(cfg, Mapping):
                base_by_name[str(name)] = cfg
    merged_list: list[Any] = []
    for item in override_list:
        if isinstance(item, Mapping) and len(item) == 1:
            name, cfg = next(iter(item.items()))
            if str(name) in base_by_name and isinstance(cfg, Mapping):
                merged_list.append({name: _deep_merge_mappings(base_by_name[str(name)], cfg)})
                continue
        merged_list.append(deepcopy(item))
    return merged_list


def _deep_merge_mappings(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out = deepcopy(dict(base))
    for key, val in override.items():
        if key in out and isinstance(out[key], Mapping) and isinstance(val, Mapping):
            out[key] = _deep_merge_mappings(out[key], val)
        else:
            out[key] = deepcopy(val)
    return out


class _Resolver:
    """Resolves one config file; a container that YAML aliases share is resolved once and stays shared."""

    def __init__(self, base_dir: str) -> None:
        self.base_dir = base_dir
        self.done: dict[tuple[int, bool, frozenset[str]], Any] = {}
        self._inputs: list[Any] = []

    def driver(self, entry: Any) -> Any:
        if not isinstance(entry, dict):
            return self.value(entry, True)
        return {name: self.value(details, True, _DRIVER_EXPANDED.get(name, frozenset())) for name, details in entry.items()}

    def value(self, value: Any, must_exist: bool, keep: frozenset[str] = frozenset()) -> Any:
        if isinstance(value, (dict, list)):
            key = (id(value), must_exist, keep)
            if key not in self.done:
                self._inputs.append(value)
                self.done[key] = self._map(value, must_exist, keep) if isinstance(value, dict) else [
                    self.value(item, must_exist, keep) for item in value
                ]
            return self.done[key]
        if not isinstance(value, str):
            return value
        value = expand_env(value)
        if not value.startswith(_RELATIVE_PREFIXES):
            return value
        path = os.path.abspath(os.path.join(self.base_dir, value))
        if must_exist and not os.path.exists(path):
            raise OpticsError(Code.E0501, message=f"The config refers to {value}, but {path} does not exist.")
        return path

    def _map(self, value: dict, must_exist: bool, keep: frozenset[str]) -> dict:
        resolved = {
            key: _checked(item) if key in keep else self.value(item, must_exist, keep)
            for key, item in value.items()
            if key != _BASE_KEY
        }
        return {**_base_map(value[_BASE_KEY]), **resolved} if _BASE_KEY in value else resolved


def _base_map(reference: Any) -> dict:
    """The JSON object a ``$from`` value names; the keys beside ``$from`` override it."""
    try:
        base = json.loads(expand_env(reference))
    except (TypeError, json.JSONDecodeError):
        base = None
    if not isinstance(base, dict):
        named = reference if isinstance(reference, str) and env_names(reference) else "a value"
        raise OpticsError(Code.E0501, message=f"The config takes $from: {named}, but its value is not a JSON object.")
    return base


def _checked(value: Any) -> Any:
    """Raise for an unset reference in ``value``, but return it unexpanded."""
    if isinstance(value, dict):
        if _BASE_KEY in value:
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


def _normalize_device_value(name: str, raw: Any) -> List[str]:
    if isinstance(raw, list):
        if not raw:
            raise ValueError(f"values.{name} cannot be an empty list")
        return [_device_scalar(name, item) for item in raw]
    return [_device_scalar(name, raw)]


def _device_scalar(name: str, raw: Any) -> str:
    if raw is None or isinstance(raw, (dict, list)):
        raise ValueError(f"values.{name} must be a string or list of strings")
    return str(raw)


class DeviceEntry(BaseModel):
    """Per-device overrides and variable substitutions under ``devices:``."""

    driver_sources: Optional[List[Dict[str, DependencyConfig]]] = None
    elements_sources: Optional[List[Dict[str, DependencyConfig]]] = None
    text_detection: Optional[List[Dict[str, DependencyConfig]]] = None
    image_detection: Optional[List[Dict[str, DependencyConfig]]] = None
    llm_models: Optional[List[Dict[str, DependencyConfig]]] = None
    popup_rules: Optional[List[PopupRule]] = None
    permissions: Optional[Permissions] = None
    values: Dict[str, List[str]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_entry(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return _normalize_device_entry_dict(data)
        return data

    @field_validator("popup_rules")
    @classmethod
    def _unique_device_popup_rules(cls, rules: Optional[List[PopupRule]]) -> Optional[List[PopupRule]]:
        if rules is not None:
            require_unique_names(rules, "popup_rules")
        return rules

    @field_validator("values", mode="before")
    @classmethod
    def _normalize_values(cls, raw: Any) -> Dict[str, List[str]]:
        if raw is None:
            return {}
        if not isinstance(raw, Mapping):
            raise ValueError("values must be a mapping of name to string or list of strings")
        return {str(k): _normalize_device_value(str(k), v) for k, v in raw.items()}


def _filter_elements_sources(
    sources: list[dict[str, Any]], enabled_drivers: set[str]
) -> list[dict[str, Any]]:
    """Keep sources matching one of ``enabled_drivers`` or not bound to a specific driver prefix."""
    if not enabled_drivers:
        return sources
    filtered: list[dict[str, Any]] = []
    for entry in sources:
        name = next(iter(entry.keys()), "")
        matched_prefix = next((p for p in _DRIVER_ELEMENT_PREFIXES if name.startswith(p)), None)
        if matched_prefix is None or matched_prefix.rstrip("_") in enabled_drivers:
            filtered.append(entry)
    return filtered


def _enabled_driver_entries(driver_sources: list[dict[str, DependencyConfig]]) -> list[tuple[str, DependencyConfig]]:
    enabled: list[tuple[str, DependencyConfig]] = []
    for item in driver_sources:
        for drv_name, dep in item.items():
            if dep.enabled:
                enabled.append((drv_name, dep))
    return enabled


def _nested_cap(caps: Mapping[str, Any], outer: str, inner: str) -> str:
    section = caps.get(outer)
    return str(section.get(inner) or "").strip() if isinstance(section, Mapping) else ""


def _appium_hardware_keys(dep: DependencyConfig) -> list[tuple[tuple[Any, ...], str]]:
    caps = promote_appium_options(dict(dep.capabilities or {}))
    url_key = server_address(dep.url or "")
    udid = str(caps.get("appium:udid") or caps.get("udid") or "").strip()
    keys: list[tuple[tuple[Any, ...], str]] = []
    if udid:
        keys.append((("appium", "udid", udid), f"Appium device {udid!r}"))
    elif url_key:
        avd = str(caps.get("appium:avd") or caps.get("avd") or "").strip()
        dev_name = (
            str(caps.get("appium:deviceName") or caps.get("deviceName") or "").strip()
            or _nested_cap(caps, "bstack:options", "deviceName")
            or _nested_cap(caps, "sauce:options", "deviceName")
        )
        target = avd or dev_name or "<default>"
        keys.append((("appium", "target", url_key, target), f"Appium target {target!r} at {url_key}"))
    for port_key in ("appium:systemPort", "systemPort", "appium:wdaLocalPort", "wdaLocalPort"):
        port_val = caps.get(port_key)
        if port_val is not None and str(port_val).strip():
            canonical = port_key.removeprefix("appium:")
            keys.append((("appium", canonical, url_key, str(port_val).strip()), f"Appium {canonical}={port_val} at {url_key or 'local'}"))
    return keys


def _ble_hardware_keys(dep: DependencyConfig) -> list[tuple[tuple[Any, ...], str]]:
    caps = dict(dep.capabilities or {})
    serial = str(caps.get("serial") or "").strip()
    port = str(caps.get("port") or "").strip()
    host = str(caps.get("host") or "").strip()
    keys: list[tuple[tuple[Any, ...], str]] = []
    if serial:
        keys.append((("ble", "serial", serial), f"BLE dongle {serial!r}"))
    if port:
        keys.append((("ble", "port", port), f"BLE port {port!r}"))
    if not serial and not port:
        keys.append((("ble", "dongle", "default"), "default BLE dongle"))
    if host:
        keys.append((("ble", "host", host), f"BLE host {host!r}"))
    return keys


def _playwright_endpoint(url: str, expand: bool) -> str:
    text = url
    if expand:
        try:
            text = expand_env(url)
        except OpticsError:
            text = url
    addr = server_address(text)
    if not addr:
        return ""
    path = urlsplit(text if "://" in text else f"//{text}").path.rstrip("/")
    return f"{addr}{path}"


def _playwright_hardware_keys(dep: DependencyConfig, expand: bool) -> list[tuple[tuple[Any, ...], str]]:
    caps = dict(dep.capabilities or {})
    keys: list[tuple[tuple[Any, ...], str]] = []
    if dep.url:
        addr = _playwright_endpoint(dep.url, expand)
        if addr:
            keys.append((("playwright", "url", addr), f"Playwright endpoint {addr}"))
    user_data_dir = str(caps.get("user_data_dir") or "").strip()
    if user_data_dir:
        resolved = os.path.abspath(user_data_dir)
        keys.append((("playwright", "user_data_dir", resolved), f"Playwright user_data_dir {user_data_dir!r}"))
    return keys


def _device_hardware_keys(drv_name: str, dep: DependencyConfig, expand: bool) -> list[tuple[tuple[Any, ...], str]]:
    if drv_name == "appium":
        return _appium_hardware_keys(dep)
    if drv_name == "ble":
        return _ble_hardware_keys(dep)
    if drv_name == "playwright":
        return _playwright_hardware_keys(dep, expand)
    return []


def _each_device_has_its_own_hardware(config: "Config") -> None:
    if len(config.devices) < 2:
        return
    seen: dict[tuple[Any, ...], tuple[str, str]] = {}
    for dev_id, entry in config.devices.items():
        drivers = entry.driver_sources if entry.driver_sources is not None else config.driver_sources
        for drv_name, dep in _enabled_driver_entries(drivers):
            for key, desc in _device_hardware_keys(drv_name, dep, not config.remote_caller):
                if key in seen and seen[key][0] != dev_id:
                    first, _ = seen[key]
                    raise OpticsError(
                        Code.E0501,
                        message=f"Devices {first!r} and {dev_id!r} point to the same hardware ({desc}). Give each device its own hardware target.",
                    )
                seen[key] = (dev_id, desc)


class Config(BaseModel):
    """Default configuration structure."""
    console: bool = True
    driver_sources: List[Dict[str, DependencyConfig]] = Field(default_factory=list)
    elements_sources: List[Dict[str, DependencyConfig]] = Field(default_factory=list)
    text_detection: List[Dict[str, DependencyConfig]] = Field(default_factory=list)
    image_detection: List[Dict[str, DependencyConfig]] = Field(default_factory=list)
    llm_models: List[Dict[str, DependencyConfig]] = Field(default_factory=list)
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
    nl_agent: NLAgentConfig = Field(default_factory=NLAgentConfig)
    popup_rules: List[PopupRule] = Field(default_factory=list)
    permissions: Permissions = Field(default_factory=dict)
    devices: Dict[str, DeviceEntry] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_devices_block(cls, data: Any) -> Any:
        if not isinstance(data, Mapping) or not isinstance(data.get("devices"), Mapping):
            return data
        raw_devices = data["devices"]
        _require_string_device_ids(raw_devices)
        cache: dict[str, dict[str, Any]] = {}
        expanded: dict[str, Any] = {}
        for name, entry in raw_devices.items():
            if not isinstance(entry, Mapping):
                expanded[name] = entry
                continue
            expanded[name] = _resolve_device(str(name), raw_devices, cache, [], allow_env_json=False)
        out = dict(data)
        out["devices"] = expanded
        return out

    @field_validator("devices")
    @classmethod
    def _validate_device_ids(cls, devices: Dict[str, DeviceEntry]) -> Dict[str, DeviceEntry]:
        folded: dict[str, str] = {}
        for dev_id in devices:
            if folded.setdefault(dev_id.casefold(), dev_id) != dev_id:
                raise ValueError(f"device ids {folded[dev_id.casefold()]!r} and {dev_id!r} differ only by case and would share an output folder")
            if dev_id.casefold() in RESERVED_DEVICE_IDS:
                raise ValueError(f"device id {dev_id!r} is reserved for the merged report")
            if not DEVICE_IDENTIFIER.fullmatch(dev_id):
                raise ValueError(
                    f"device id {dev_id!r} must start with a letter or digit and use only letters, digits, '.', '_' or '-'"
                )
        return devices

    @model_validator(mode="after")
    def _validate_hardware_uniqueness(self) -> "Config":
        _each_device_has_its_own_hardware(self)
        return self

    @field_validator("popup_rules")
    @classmethod
    def _unique_popup_rule_names(cls, rules: List[PopupRule]) -> List[PopupRule]:
        require_unique_names(rules, "popup_rules")
        return rules

    def for_device(self, identifier: str) -> "Config":
        """Build an execution ``Config`` for one device in ``self.devices``."""
        entry = self.devices.get(identifier)
        if entry is None:
            available = ", ".join(self.devices) or "none"
            raise OpticsError(Code.E0501, message=f"Unknown device {identifier!r} (configured: {available}).")
        data = self.model_dump()
        data["devices"] = {}
        for field in (
            "driver_sources",
            "elements_sources",
            "text_detection",
            "image_detection",
            "llm_models",
            "popup_rules",
            "permissions",
        ):
            override = getattr(entry, field)
            if override is not None:
                data[field] = entry.model_dump()[field]
        if entry.elements_sources is None and entry.driver_sources is not None:
            enabled = {name for name, _dep in _enabled_driver_entries(entry.driver_sources)}
            data["elements_sources"] = _filter_elements_sources(data.get("elements_sources", []), enabled)
        return Config(**data)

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

    @property
    def capture_dir(self) -> Optional[str]:
        """Where screenshots, page sources and other screen captures go; None when captures are off."""
        return self.execution_output_path if self.save_captures else None

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a config attribute by key, returning default if not present.
        """
        return getattr(self, key, default)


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
