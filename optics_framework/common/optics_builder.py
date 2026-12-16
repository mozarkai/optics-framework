from functools import partial
from typing import List, Dict, Optional, Type, TypeVar, Any
from pydantic import BaseModel
from optics_framework.common.config_handler import Config, Sources
from optics_framework.common.decision_model import Decider, decider_from_config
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


def engine_llm(sources: Sources, engine: str, model: str) -> LLMInterface:
    """A new instance of the enabled ``llm_models`` entry ``engine``, with ``model`` in place of its own when given."""
    details = next((details for source in sources for name, details in source.items()
                    if name == engine and details.enabled), None)
    if details is None:
        raise OpticsError(Code.E0501, message=f"'{engine}' is not an enabled entry in the llm_models")
    config = details.model_dump()
    if model:
        config["capabilities"] = {**config["capabilities"], "model": model}
    return LLMFactory.create_instance_dynamic({engine: config}, LLMInterface, LLMFactory.DEFAULT_PACKAGE)


def session_decider(config: Config) -> Decider:
    """The Decider of a session with ``config``: one decision model for each feature of its ``decision_models``."""
    return decider_from_config(config.decision_models, partial(engine_llm, config.llm_models))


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
        self._decider: Optional[Decider] = None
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
                    item[key]["remote_caller"] = self.session_config.remote_caller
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
                    item[key]["remote_caller"] = self.session_config.remote_caller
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

    def drop_engines(self) -> None:
        """Close every fallback this builder made: keywords a caller still holds cannot keep the engines alive, and a call through them raises E0106."""
        for built in self._instances.values():
            built.end_session()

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

    def get_decider(self) -> Decider:
        """The session's Decider, so its decision budget and its answers last the whole run."""
        if self._decider is None:
            self._decider = session_decider(self.session_config)
        return self._decider

    def build(self, cls: Type[T]) -> T:
        """Build an instance of the specified class using the stored configurations; raises ``OpticsError`` if required configurations are missing."""
        instance: T = cls(self)  # type: ignore
        return instance
