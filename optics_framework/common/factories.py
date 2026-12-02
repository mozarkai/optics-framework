import importlib
import pkgutil
from typing import List

from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.audio_interface import AudioSourceInterface, close_all
from optics_framework.common.base_factory import GenericFactory
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.image_interface import ImageInterface
from optics_framework.common.text_interface import TextInterface
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.speech_interface import SpeechInterface


class DeviceFactory(GenericFactory[DriverInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.drivers"

    @classmethod
    def get_driver(cls, name: List[dict], event_sdk=None) -> InstanceFallback[DriverInterface]:
        """
        Instantiate all driver instances, passing event_sdk to those that accept it.
        """
        instances = [
            cls.create_instance_dynamic(
                config_dict,
                DriverInterface,
                cls.DEFAULT_PACKAGE,
                extra_kwargs={"event_sdk": event_sdk} if event_sdk is not None else {}
            )
            for config_dict in name
        ]
        return InstanceFallback(instances)


class ElementSourceFactory(GenericFactory[ElementSourceInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.elementsources"

    @classmethod
    def available_sources(cls, driver: str) -> List[str]:
        """Installed element-source module names for a driver.

        Matches the leading ``{driver}_`` segment (e.g. ``appium`` yields
        ``appium_find_element`` / ``appium_page_source`` / ``appium_screenshot``).
        Name-level only: nothing is imported, so a missing optional engine extra
        never breaks it.
        """
        try:
            pkg = importlib.import_module(cls.DEFAULT_PACKAGE)
        except ImportError:  # pragma: no cover - the engines package always imports
            return []
        return sorted(
            m.name
            for m in pkgutil.iter_modules(pkg.__path__)
            if not m.name.startswith("_") and m.name.split("_", 1)[0] == driver
        )

    @classmethod
    def get_driver(
        cls,
        name: List[dict],
        driver: InstanceFallback[DriverInterface]
    ) -> InstanceFallback[ElementSourceInterface]:
        driver_instances = driver.instances if hasattr(driver, "instances") else [driver]
        instances = []
        for config_dict in name:
            es_name = next(iter(config_dict.keys()))
            implementation = cls._load_element_source_implementation(es_name)
            matched_driver = cls._find_matching_driver(implementation, driver_instances)
            extra_kwargs = {"driver": matched_driver} if matched_driver is not None else {}
            instance = cls.create_instance_dynamic(config_dict, ElementSourceInterface, cls.DEFAULT_PACKAGE, extra_kwargs=extra_kwargs)
            instances.append(instance)
        return InstanceFallback(instances)

    @classmethod
    def _load_element_source_implementation(cls, es_name: str):
        """Load and return the implementation class for the given element source name."""
        if es_name not in cls._registry.module_paths:
            cls._load_module(es_name, cls.DEFAULT_PACKAGE)
        module_path = cls._registry.module_paths[es_name]
        module = __import__(module_path, fromlist=[''])
        return cls._locate_implementation(module, ElementSourceInterface)

    @classmethod
    def _find_matching_driver(cls, implementation, driver_instances):
        """Find a driver instance that matches the required driver type, or the first driver for a source that takes any."""
        if getattr(implementation, "ACCEPTS_ANY_DRIVER", False):
            return next((drv for drv in driver_instances if drv is not None), None)
        required_type = getattr(implementation, "REQUIRED_DRIVER_TYPE", None)
        if not required_type:
            return None

        for drv in driver_instances:
            drv_type = getattr(drv, "NAME", None)
            if drv_type == required_type:
                return drv
        return None


class ImageFactory(GenericFactory[ImageInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.vision_models.image_models"

    @classmethod
    def get_driver(cls, name: List[dict]) -> InstanceFallback[ImageInterface]:
        instances = [cls.create_instance_dynamic(config_dict, ImageInterface, cls.DEFAULT_PACKAGE) for config_dict in name]
        return InstanceFallback(instances)


class TextFactory(GenericFactory[TextInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.vision_models.ocr_models"

    @classmethod
    def get_driver(cls, name: List[dict]) -> InstanceFallback[TextInterface]:
        instances = [cls.create_instance_dynamic(config_dict, TextInterface, cls.DEFAULT_PACKAGE) for config_dict in name]
        return InstanceFallback(instances)


class LLMFactory(GenericFactory[LLMInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.llm_models"

    @classmethod
    def get_driver(cls, name: List[dict]) -> InstanceFallback[LLMInterface]:
        instances = [cls.create_instance_dynamic(config_dict, LLMInterface, cls.DEFAULT_PACKAGE) for config_dict in name]
        return InstanceFallback(instances)


class AudioSourceFactory(GenericFactory[AudioSourceInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.audio_sources"

    @classmethod
    def get_driver(cls, name: List[dict]) -> InstanceFallback[AudioSourceInterface]:
        """Each source listens from when it is built, so one that fails to open closes those built before it."""
        instances: List[AudioSourceInterface] = []
        try:
            for config_dict in name:
                instances.append(cls.create_instance_dynamic(config_dict, AudioSourceInterface, cls.DEFAULT_PACKAGE))
        except BaseException:
            try:
                close_all(instances)
            except Exception as e:
                internal_logger.warning("Failed to close an audio source after another failed to open: %s", e)
            raise
        return InstanceFallback(instances)


class SpeechFactory(GenericFactory[SpeechInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.speech_models"

    @classmethod
    def get_driver(cls, name: List[dict]) -> InstanceFallback[SpeechInterface]:
        instances = [cls.create_instance_dynamic(config_dict, SpeechInterface, cls.DEFAULT_PACKAGE) for config_dict in name]
        return InstanceFallback(instances)
