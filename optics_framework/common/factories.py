import importlib
import pkgutil
from copy import deepcopy
from typing import List

from pydantic import Field

from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.base_factory import GenericFactory
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.image_interface import ImageInterface
from optics_framework.common.text_interface import TextInterface
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.audio_interface import AudioSourceInterface
from optics_framework.common.speech_interface import SpeechToTextInterface, TextToSpeechInterface
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import Code, OpticsError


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
        built: list[tuple[str, ElementSourceInterface]] = []
        try:
            for config_dict in name:
                es_name = next(iter(config_dict.keys()))
                implementation = cls._load_element_source_implementation(es_name)
                matched_driver = cls._find_matching_driver(implementation, driver_instances)
                extra_kwargs = {"driver": matched_driver} if matched_driver is not None else {}
                instance = cls.create_instance_dynamic(config_dict, ElementSourceInterface, cls.DEFAULT_PACKAGE, extra_kwargs=extra_kwargs)
                built.append((es_name, instance))
            return InstanceFallback([instance for _, instance in built])
        except BaseException:
            cls._discard_sources(built)
            raise

    @classmethod
    def _discard_sources(cls, built: list[tuple[str, ElementSourceInterface]]) -> None:
        """Release a batch its builder never received, preserving the error that stopped construction."""
        for name, source in reversed(built):
            try:
                close = getattr(source, "close", None)
                if close is not None:
                    close()
            except Exception as exc:
                internal_logger.warning("Failed to close element source %s after initialization failed: %s", name, exc)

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


class AudioSourceFactory(GenericFactory[AudioSourceInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.audiosources"

    @classmethod
    def get_sources(cls, name: List[dict], driver: InstanceFallback[DriverInterface] | None) -> List[AudioSourceInterface]:
        """Each audio source of ``name``, with the driver it needs."""
        drivers = getattr(driver, "instances", [])
        sources = []
        for config_dict in name:
            source_name = next(iter(config_dict))
            if source_name not in cls._registry.module_paths:
                cls._load_module(source_name, cls.DEFAULT_PACKAGE)
            module = importlib.import_module(cls._registry.module_paths[source_name])
            implementation = cls._locate_implementation(module, AudioSourceInterface)
            matched = ElementSourceFactory._find_matching_driver(implementation, drivers)
            sources.append(cls.create_instance_dynamic(
                config_dict, AudioSourceInterface, cls.DEFAULT_PACKAGE, extra_kwargs={"driver": matched}))
        return sources


class SpeechToTextFactory(GenericFactory[SpeechToTextInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.speech_to_text"

    @classmethod
    def get_driver(cls, name: List[dict]) -> InstanceFallback[SpeechToTextInterface]:
        return InstanceFallback([cls.create_instance_dynamic(config_dict, SpeechToTextInterface, cls.DEFAULT_PACKAGE) for config_dict in name])


class TextToSpeechFactory(GenericFactory[TextToSpeechInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.text_to_speech"

    @classmethod
    def get_driver(cls, name: List[dict]) -> InstanceFallback[TextToSpeechInterface]:
        return InstanceFallback([cls.create_instance_dynamic(config_dict, TextToSpeechInterface, cls.DEFAULT_PACKAGE) for config_dict in name])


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


class LLMFallback(InstanceFallback[LLMInterface]):
    """A fallback whose initialized providers retain their own settings."""

    provider_configs: list[tuple[LLMInterface, dict | None]] = Field(exclude=True, repr=False)

    def end_session(self) -> None:
        # The settings pair owns references to the original providers as well.
        self.provider_configs = []
        super().end_session()

    def with_model(self, model: str) -> LLMInterface | None:
        """Rebuild the first working provider without changing its primary settings."""
        if not model or not self.provider_configs:
            return None
        provider, original = self.provider_configs[0]
        config = deepcopy(original or {})
        config["capabilities"] = {**(config.get("capabilities") or {}), "model": model}
        return type(provider)(config=config)


class LLMFactory(GenericFactory[LLMInterface]):
    DEFAULT_PACKAGE = "optics_framework.engines.llm_models"

    @classmethod
    def get_driver(cls, name: List[dict]) -> LLMFallback:
        """Initialize available LLM engines in configured fallback order."""
        providers = []
        last_error = None
        config_error = None
        for config_dict in name:
            try:
                instance = cls.create_instance_dynamic(config_dict, LLMInterface, cls.DEFAULT_PACKAGE)
                providers.append((instance, next(iter(config_dict.values()))))
            except OpticsError as exc:
                last_error = exc
                if exc.code == Code.E0501 and config_error is None:
                    config_error = exc
                provider = next(iter(config_dict), "unknown") if isinstance(config_dict, dict) else "unknown"
                _log_skipped_llm(provider, exc)
        if not providers and last_error is not None:
            # ActionKeyword treats E0501 as fatal, unlike an unavailable provider.
            raise config_error or last_error
        return LLMFallback([instance for instance, _ in providers], provider_configs=providers)


def _log_skipped_llm(provider: str, error: OpticsError) -> None:
    internal_logger.warning("Skipping LLM engine '%s' (%s)", provider, error.code)
