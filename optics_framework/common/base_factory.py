from typing import Type, Dict, Optional, TypeVar, Generic
from types import ModuleType
import importlib
import inspect
from pydantic import BaseModel, Field
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import OpticsError, Code

T = TypeVar("T")


class GenericFactory(Generic[T]):
    class ModuleRegistry(BaseModel):
        """Tracks registered module paths."""
        module_paths: Dict[str, str] = Field(default_factory=dict)

    _registry: ModuleRegistry = ModuleRegistry()

    @staticmethod
    def _locate_implementation(module: ModuleType, interface: Type[T]) -> Optional[Type[T]]:
        """The engine of ``module``: a class it defines, or names in ``__all__`` as an alias module does.

        A class a module only imports is another module's engine: by a helper module's name it would run with none of
        the checks made for its own name."""
        exported = getattr(module, "__all__", ())
        for name, obj in inspect.getmembers(module, inspect.isclass):
            its_own = obj.__module__ == module.__name__ or name in exported
            if its_own and issubclass(obj, interface) and not inspect.isabstract(obj):
                return obj
        return None

    @classmethod
    def create_instance_dynamic(
        cls,
        config_dict: dict,
        interface: Type[T],
        package: str,
        extra_kwargs: dict|None = None,
    ) -> T:
        """Unified instance creation supporting config and extra dependencies (e.g., driver)."""
        if not isinstance(config_dict, dict):
            raise OpticsError(Code.E0503, message="Each item must be a dict of {name: config}")
        key = next(iter(config_dict.keys()))
        config = config_dict[key]
        name = key

        if name not in cls._registry.module_paths:
            cls._load_module(name, package)

        try:
            module_path = cls._registry.module_paths[name]
        except KeyError as exc:
            raise OpticsError(Code.E0601, message=f"Unknown module requested: '{name}' in package '{package}'") from exc

        module = importlib.import_module(module_path)
        implementation = cls._locate_implementation(module, interface)
        if not implementation:
            raise OpticsError(Code.E0603, message=f"No implementation found in '{module_path}' for {interface.__name__}")

        sig = inspect.signature(implementation.__init__)
        kwargs = {}
        if "config" in sig.parameters:
            kwargs["config"] = config
        if extra_kwargs:
            for k, v in extra_kwargs.items():
                if k in sig.parameters:
                    kwargs[k] = v
        instance = implementation(**kwargs)
        internal_logger.debug(
            f"Instantiated {implementation.__name__} from {module_path}"
        )
        return instance

    @classmethod
    def _load_module(cls, name: str, package: str) -> None:
        """Loads a specific module dynamically."""
        full_module_name = f"{package}.{name}"
        try:
            importlib.import_module(full_module_name)
            cls._registry.module_paths[name] = full_module_name
            internal_logger.debug(f"Lazily loaded module: {full_module_name}")
        except ModuleNotFoundError as e:
            internal_logger.error(
                f"Failed to load module '{full_module_name}': {e}")
            raise OpticsError(Code.E0601, message=f"Module '{name}' not found in package '{package}'") from e
