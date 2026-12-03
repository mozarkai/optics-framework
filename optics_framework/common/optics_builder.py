from typing import List, Dict, Optional, Type, TypeVar, Any
from pydantic import BaseModel
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.models import DriverBinding
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.image_interface import ImageInterface
from optics_framework.common.text_interface import TextInterface
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.factories import (
    DeviceFactory,
    ElementSourceFactory,
    ImageFactory,
    TextFactory,
    LLMFactory,
)

T = TypeVar("T")  # Generic type for the build method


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
    def instantiate_driver(self) -> InstanceFallback[DriverInterface]:
        if not self.config.driver_config:
            raise OpticsError(Code.E0501, message="Driver configuration must be set")
        normalized_config = self.normalise_config(self.config.driver_config)
        driver: InstanceFallback[DriverInterface] = DeviceFactory.get_driver(
            normalized_config,
            event_sdk=self.event_sdk
        )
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

    def _select_indexed_reattach_target(
        self,
        driver_fallback: InstanceFallback[DriverInterface],
        instances: List[DriverInterface],
        binding: DriverBinding,
        *,
        strict: bool,
    ) -> Optional[DriverInterface]:
        if binding.driver_index is None:
            return None
        pinned_idx = getattr(driver_fallback, "pinned_index", None)
        if (
            pinned_idx == binding.driver_index
            and len(instances) == 1
            and getattr(instances[0], "NAME", None) == binding.driver_type
        ):
            return instances[0]
        indexed = instances[binding.driver_index] if 0 <= binding.driver_index < len(instances) else None
        if indexed is not None and getattr(indexed, "NAME", None) == binding.driver_type:
            return indexed
        if strict:
            raise OpticsError(
                Code.E0102,
                message=f"Configured driver entry #{binding.driver_index} does not match '{binding.driver_type}'.",
            )
        return None

    def _select_reattach_target(
        self, driver_fallback: InstanceFallback[DriverInterface], binding: DriverBinding, *, strict: bool
    ) -> DriverInterface:
        instances = getattr(driver_fallback, "instances", [])
        indexed_target = self._select_indexed_reattach_target(driver_fallback, instances, binding, strict=strict)
        if indexed_target is not None:
            return indexed_target
        matching = [drv for drv in instances if getattr(drv, "NAME", None) == binding.driver_type]
        if strict and len(matching) > 1:
            raise OpticsError(
                Code.E0102,
                message=f"Ambiguous '{binding.driver_type}' driver entries for strict reattachment without driver_index.",
            )
        fallback_target = None if strict else driver_fallback.active_instance
        target = matching[0] if matching else fallback_target
        if target is None:
            raise OpticsError(Code.E0102, message=f"No driver instance matches '{binding.driver_type}' for reattachment.")
        return target

    @staticmethod
    def _prune_non_target_drivers(instances: List[DriverInterface], target: DriverInterface) -> None:
        for cand in instances:
            if cand is target:
                continue
            try:
                cand.terminate()
            except Exception as exc:
                internal_logger.debug(
                    f"Ignoring driver terminate error while pruning non-target driver: {exc}"
                )

    @staticmethod
    def _finalize_reattached_fallback(
        driver_fallback: InstanceFallback[DriverInterface],
        target: DriverInterface,
        *,
        strict: bool,
    ) -> None:
        if not hasattr(driver_fallback, "instances"):
            driver_fallback.current_instance = target
            return
        instances = list(getattr(driver_fallback, "instances", []))
        orig_idx = next((idx for idx, cand in enumerate(instances) if cand is target), None)
        if orig_idx is None:
            orig_idx = getattr(driver_fallback, "pinned_index", None)
        if strict:
            OpticsBuilder._prune_non_target_drivers(instances, target)
            driver_fallback.instances = [target]
            if hasattr(driver_fallback, "pinned_index"):
                driver_fallback.pinned_index = orig_idx
        else:
            driver_fallback.instances = [target, *[cand for cand in instances if cand is not target]]
        driver_fallback.current_instance = target

    def reattach_driver(self, binding: DriverBinding, *, strict: bool = True) -> InstanceFallback[DriverInterface]:
        """Instantiate configured drivers and strictly reattach to an existing backend session."""
        driver_fallback = self.get_driver()
        if not binding.migratable or not binding.reattach_handle:
            return driver_fallback

        target = self._select_reattach_target(driver_fallback, binding, strict=strict)
        reattach_params = {
            "session_id": binding.reattach_handle,
            "executor_url": binding.endpoint,
            "capabilities": dict(binding.capabilities),
        }
        try:
            target.attach_to_existing(reattach_params, strict=strict)
        except OpticsError as exc:
            if strict and exc.code == Code.E0105:
                raise OpticsError(Code.E0102, message=exc.message, cause=exc) from exc
            raise
        self._finalize_reattached_fallback(driver_fallback, target, strict=strict)
        return driver_fallback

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
