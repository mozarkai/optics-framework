from typing import List, Dict, Optional, Type, TypeVar, Any
from pydantic import BaseModel
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.image_interface import ImageInterface
from optics_framework.common.text_interface import TextInterface
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.factories import (
    DeviceFactory,
    ElementSourceFactory,
    ImageFactory,
    TextFactory,
    LLMFactory,
)

T = TypeVar("T")  # Generic type for the build method


def _config_placement(
    entry_cfg: Optional[Dict[Any, Any]],
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    if not isinstance(entry_cfg, dict) or not entry_cfg:
        return None, None, None
    driver_name = next(iter(entry_cfg.keys()), None)
    details = entry_cfg.get(driver_name, {}) if driver_name else {}
    if not isinstance(details, dict):
        return driver_name, None, None
    endpoint = details.get("url") or details.get("endpoint")
    caps = details.get("capabilities") or {}
    device_id = (
        caps.get("udid")
        or caps.get("appium:udid")
        or caps.get("deviceName")
        or caps.get("appium:deviceName")
    ) if isinstance(caps, dict) else None
    return driver_name, endpoint, device_id


def _entry_placement_values(entry: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    params = entry.get("reattach_params") or {}
    ep = entry.get("endpoint") or params.get("endpoint") or params.get("url")
    dev = entry.get("device_id") or params.get("device_id")
    return ep, dev


def _placement_conflicts(
    entry: Dict[str, Any],
    target_endpoint: Optional[str],
    target_device_id: Optional[str],
) -> bool:
    entry_ep, entry_dev = _entry_placement_values(entry)
    if target_endpoint and entry_ep and target_endpoint.rstrip("/") != str(entry_ep).rstrip("/"):
        return True
    return bool(target_device_id and entry_dev and str(target_device_id) != str(entry_dev))


def _match_duplicate_driver_entry(
    same_name: List[Dict[str, Any]],
    idx: int,
    driver_name: Optional[str],
    target_endpoint: Optional[str],
    target_device_id: Optional[str],
    *,
    strict: bool,
) -> Optional[Dict[str, Any]]:
    by_idx = next((e for e in same_name if e.get("index") == idx), None)
    if by_idx is not None and not _placement_conflicts(by_idx, target_endpoint, target_device_id):
        return by_idx
    if strict:
        raise OpticsError(
            Code.E0105,
            message=f"Ambiguous or changed driver placement for duplicate driver '{driver_name}' at index {idx}.",
        )
    return None


def _match_driver_entry(
    entries: List[Dict[str, Any]],
    idx: int,
    driver_name: Optional[str],
    target_endpoint: Optional[str] = None,
    target_device_id: Optional[str] = None,
    *,
    strict: bool = False,
) -> Optional[Dict[str, Any]]:
    same_name = [e for e in entries if driver_name and e.get("driver_name") == driver_name]
    if len(same_name) > 1:
        return _match_duplicate_driver_entry(
            same_name, idx, driver_name, target_endpoint, target_device_id, strict=strict
        )
    for entry in entries:
        entry_name = entry.get("driver_name")
        if entry.get("index") == idx and (not driver_name or not entry_name or entry_name == driver_name):
            return entry
    if len(same_name) == 1:
        return same_name[0]
    return next((entry for entry in entries if entry.get("index") == idx), None)


def _is_keyed_driver_map(reattach_params: Dict[str, Any]) -> bool:
    if not reattach_params or "capabilities" in reattach_params:
        return False
    return all(isinstance(v, dict) or v is None for v in reattach_params.values())


def _select_from_drivers_list(
    drivers_list: Any,
    idx: int,
    driver_name: Optional[str],
    target_endpoint: Optional[str] = None,
    target_device_id: Optional[str] = None,
    *,
    strict: bool = False,
) -> tuple[Optional[Dict[str, Any]], bool]:
    if not isinstance(drivers_list, list) or any(not isinstance(e, dict) for e in drivers_list):
        raise OpticsError(Code.E0503, message="Malformed '__drivers__' entries in reattach_params.")
    entry = _match_driver_entry(
        drivers_list,
        idx,
        driver_name,
        target_endpoint=target_endpoint,
        target_device_id=target_device_id,
        strict=strict,
    )
    if entry is None or not entry.get("migratable", True):
        return None, False
    raw_entry_params = entry.get("reattach_params")
    if raw_entry_params is not None and not isinstance(raw_entry_params, dict):
        raise OpticsError(Code.E0503, message="Malformed per-driver reattach_params entry.")
    return dict(raw_entry_params or {}), True


def _as_driver_params_entry(value: Any) -> tuple[Optional[Dict[str, Any]], bool]:
    return (dict(value), True) if isinstance(value, dict) else (None, False)


def _select_reattach_params(
    reattach_params: Optional[Dict[str, Any]],
    idx: int,
    driver_name: Optional[str],
    target_endpoint: Optional[str] = None,
    target_device_id: Optional[str] = None,
    *,
    strict: bool = False,
) -> tuple[Optional[Dict[str, Any]], bool]:
    if reattach_params is None:
        return {}, True
    if "__drivers__" in reattach_params and reattach_params["__drivers__"] is not None:
        return _select_from_drivers_list(
            reattach_params["__drivers__"],
            idx,
            driver_name,
            target_endpoint=target_endpoint,
            target_device_id=target_device_id,
            strict=strict,
        )
    if driver_name and driver_name != "capabilities" and driver_name in reattach_params:
        return _as_driver_params_entry(reattach_params[driver_name])
    if str(idx) in reattach_params:
        return _as_driver_params_entry(reattach_params[str(idx)])
    if _is_keyed_driver_map(reattach_params):
        return None, False
    return dict(reattach_params), True


class OpticsConfig(BaseModel):
    """Configuration for OpticsBuilder."""

    driver_config: Optional[str | List[str | Dict]] = None
    element_source_config: Optional[str | List[str | Dict]] = None
    image_config: Optional[str | List[str | Dict] | List[Dict[Any, Any]]] = None
    text_config: Optional[str | List[str | Dict] | List[Dict[Any, Any]]] = None
    llm_config: Optional[str | List[str | Dict] | List[Dict[Any, Any]]] = None


class OpticsBuilder:
    """
    A builder that sets configurations and instantiates drivers for Optics Framework API classes.
    """

    def __init__(self, session) -> None:
        self.config: OpticsConfig = OpticsConfig()
        self._instances: Dict[str, Any] = {}
        self.session = session
        self.event_sdk = session.event_sdk
        self.session_config = session.config
        self.project_path = session.config.project_path

    def normalise_config(self, config: str | List[str | Dict[Any, Any]] | List[Dict[Any, Any]]) -> List[Dict[Any, Any]]:
        """
        Normalize config to a list of dicts matching the expected factory input.
        - If string: convert to {string: {}}.
        - If dict: wrap in list.
        - If list: return as is (assume already normalized).
        """
        if isinstance(config, str):
            return [{config: {}}]
        elif isinstance(config, dict):
            return [config]
        elif isinstance(config, list):
            # Ensure all items are dicts: convert strings to {string: {}}
            normalized = []
            for item in config:
                if isinstance(item, str):
                    normalized.append({item: {}})
                elif isinstance(item, dict):
                    normalized.append(item)
                else:
                    raise OpticsError(Code.E0503, message=f"Invalid item type in config list: {type(item)}")
            return normalized
        else:
            raise OpticsError(Code.E0503, message="Invalid configuration type")

    # Fluent methods to set configurations
    def add_driver(self, config: str | List[str | Dict]) -> "OpticsBuilder":
        self.config.driver_config = config
        return self

    def add_element_source(
        self, config: str | List[str | Dict]
    ) -> "OpticsBuilder":
        self.config.element_source_config = config
        return self

    def add_image_detection(
        self, config: str | List[str | Dict], project_path: str, templates = None
    ) -> "OpticsBuilder":
        normalized = self.normalise_config(config)
        # Inject project_path and templates into each config dict
        for item in normalized:
            # item is a dict like {"templatematch": {...}}
            for key in item:
                if isinstance(item[key], dict):
                    item[key]["project_path"] = project_path
                    item[key]["execution_output_path"] = self.session_config.capture_dir
                    if templates is not None:
                        item[key]["templates"] = templates
        self.config.image_config = normalized
        return self

    def add_text_detection(
        self, config: str | List[str | Dict]
    ) -> "OpticsBuilder":
        normalized = self.normalise_config(config)
        for item in normalized:
            for key in item:
                if isinstance(item[key], dict):
                    item[key]["execution_output_path"] = self.session_config.capture_dir
        self.config.text_config = normalized
        return self

    def add_llm(
        self, config: str | List[str | Dict]
    ) -> "OpticsBuilder":
        self.config.llm_config = self.normalise_config(config)
        return self

    # Instantiation methods
    def _reattach_driver_instances(
        self,
        driver: InstanceFallback[DriverInterface],
        normalized_config: List[Dict[Any, Any]],
        reattach_params: Optional[Dict[str, Any]],
        strict: bool,
    ) -> None:
        instances = getattr(driver, "instances", [driver])
        reattached = 0
        for idx, instance in enumerate(instances):
            if not getattr(instance, "supports_session_migration", False):
                continue
            entry_cfg = normalized_config[idx] if idx < len(normalized_config) else None
            cfg_name, target_ep, target_dev = _config_placement(entry_cfg)
            driver_name = cfg_name or getattr(instance, "NAME", None) or type(instance).__name__.lower()
            inst_params, should_reattach = _select_reattach_params(
                reattach_params,
                idx,
                driver_name,
                target_endpoint=target_ep,
                target_device_id=target_dev,
                strict=strict,
            )
            if not should_reattach or inst_params is None:
                continue
            instance.reattach(inst_params, strict=strict)
            reattached += 1
        drivers_list = reattach_params.get("__drivers__") if isinstance(reattach_params, dict) else None
        expected_migratable = (
            sum(1 for e in drivers_list if isinstance(e, dict) and e.get("migratable", True))
            if isinstance(drivers_list, list)
            else 1
        )
        if strict and (reattached == 0 or reattached < expected_migratable):
            raise OpticsError(
                Code.E0105,
                message="No configured driver supports strict session reattachment.",
            )

    def instantiate_driver(
        self,
        reattach_params: Optional[Dict[str, Any]] = None,
        strict: bool = False,
    ) -> InstanceFallback[DriverInterface]:
        if not self.config.driver_config:
            raise OpticsError(Code.E0501, message="Driver configuration must be set")
        normalized_config = self.normalise_config(self.config.driver_config)
        driver: InstanceFallback[DriverInterface] = DeviceFactory.get_driver(
            normalized_config,
            event_sdk=self.event_sdk,
        )
        if reattach_params is not None or strict:
            self._reattach_driver_instances(driver, normalized_config, reattach_params, strict)
        self._instances["driver"] = driver
        return driver

    def instantiate_element_source(self) -> InstanceFallback[ElementSourceInterface]:
        if not self.config.element_source_config:
            self._instances["element_source"] = InstanceFallback([])
            return self._instances["element_source"]
        driver: InstanceFallback[DriverInterface] = self.get_driver()
        # Normalize config before passing to factory
        normalized_config = self.normalise_config(self.config.element_source_config)
        element_source: InstanceFallback[ElementSourceInterface] = (
            ElementSourceFactory.get_driver(normalized_config, driver)
        )
        self._instances["element_source"] = element_source
        return element_source

    def close_element_sources(self) -> None:
        """Release what each element source built so far holds, such as a camera."""
        built = self._instances.get("element_source")
        for source in getattr(built, "instances", []):
            close = getattr(source, "close", None)
            if close is not None:
                close()

    def instantiate_image_detection(self) -> Optional[InstanceFallback[ImageInterface]]:
        if not self.config.image_config:
            return None
        normalized_config = self.normalise_config(self.config.image_config)
        image_detection: InstanceFallback[ImageInterface] = ImageFactory.get_driver(
            normalized_config
        )
        self._instances["image_detection"] = image_detection
        return image_detection

    def instantiate_text_detection(self) -> Optional[InstanceFallback[TextInterface]]:
        if not self.config.text_config:
            return None
        normalized_config = self.normalise_config(self.config.text_config)
        text_detection: InstanceFallback[TextInterface] = TextFactory.get_driver(
            normalized_config
        )
        self._instances["text_detection"] = text_detection
        return text_detection

    def instantiate_llm(self) -> Optional[InstanceFallback[LLMInterface]]:
        if not self.config.llm_config:
            return None
        normalized_config = self.normalise_config(self.config.llm_config)
        llm: InstanceFallback[LLMInterface] = LLMFactory.get_driver(normalized_config)
        self._instances["llm"] = llm
        return llm

    # Retrieval methods
    def get_driver(self) -> InstanceFallback[DriverInterface]:
        if "driver" not in self._instances:
            self.instantiate_driver()
        return self._instances["driver"]

    def get_element_source(self) -> InstanceFallback[ElementSourceInterface]:
        if "element_source" not in self._instances:
            self.instantiate_element_source()
        return self._instances["element_source"]

    def get_image_detection(self) -> Optional[InstanceFallback[ImageInterface]]:
        if "image_detection" not in self._instances:
            self.instantiate_image_detection()
        return self._instances.get("image_detection", None)

    def get_text_detection(self) -> Optional[InstanceFallback[TextInterface]]:
        if "text_detection" not in self._instances:
            self.instantiate_text_detection()
        return self._instances.get("text_detection", None)

    def get_llm(self) -> Optional[InstanceFallback[LLMInterface]]:
        if "llm" not in self._instances:
            self.instantiate_llm()
        return self._instances.get("llm", None)

    def build(self, cls: Type[T]) -> T:
        """
        Build an instance of the specified class using the stored configurations.

        :param cls: The class to instantiate (e.g., ActionKeyword, AppManagement, Verifier).
        :return: An instance of the specified class.
        :raises OpticsError: If required configurations are missing for the specified class.
        """
        instance: T = cls(self)  # type: ignore
        return instance
