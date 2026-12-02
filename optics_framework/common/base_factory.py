from typing import Any, Dict, Generic, List, Optional, Tuple, Type, TypeVar, cast
from types import ModuleType
import importlib
import pkgutil
import inspect
from pydantic import BaseModel, ConfigDict, Field
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import OpticsError, Code

T = TypeVar("T")
S = TypeVar("S")


class GenericFactory(Generic[T]):
    class ModuleRegistry(BaseModel, Generic[S]):
        """Tracks registered module paths and their instances."""
        module_paths: Dict[str, str] = Field(default_factory=dict)
        instances: Dict[str, S] = Field(default_factory=dict)

        model_config = ConfigDict(arbitrary_types_allowed=True)

    _registry: ModuleRegistry[Any] = ModuleRegistry()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Each concrete factory subclass owns an isolated module and instance registry.
        cls._registry = cls.ModuleRegistry()

    @classmethod
    def _registry_key(cls, name: str, package: str) -> str:
        """Return a package-qualified registry key to prevent name collisions across packages."""
        return name if name.startswith(f"{package}.") else f"{package}.{name}"

    @classmethod
    def register_package(cls, package: str) -> None:
        """Registers all modules within the specified package."""
        internal_logger.debug(f"Registering modules in package: {package}")
        package_obj = cls._load_package(package)
        if package_obj:
            cls._register_submodules(package_obj.__path__, package, root_package=package)

    @classmethod
    def _load_package(cls, package: str) -> Optional[ModuleType]:
        """Loads a package, returning None if it fails."""
        try:
            return importlib.import_module(package)
        except ModuleNotFoundError as e:
            internal_logger.debug(
                f"Package '{package}' not found, skipping: {e}")
            return None

    @classmethod
    def _register_submodules(
        cls,
        package_paths,
        base_package: str,
        root_package: Optional[str] = None,
    ) -> None:
        """Recursively registers all submodules in a package.

        Qualified paths (``sub_a.worker`` or ``root.sub_a.worker``) always resolve to their
        exact submodule. Unqualified names (``worker``) are bound via ``setdefault`` in
        top-down sorted order (top-level modules first, then subpackages alphabetically), so
        ambiguous unqualified names deterministically resolve to the first registered match.
        """
        root = root_package or base_package
        subpackages: List[str] = []
        for _, module_name, is_pkg in sorted(pkgutil.iter_modules(package_paths), key=lambda m: m.name):
            full_module_name = f"{base_package}.{module_name}"
            cls._registry.module_paths[full_module_name] = full_module_name
            cls._registry.module_paths.setdefault(f"{root}.{module_name}", full_module_name)
            internal_logger.debug(f"Registered module: {full_module_name}")
            if is_pkg:
                subpackages.append(full_module_name)
        for subpackage_name in subpackages:
            cls._register_subpackage(subpackage_name, root_package=root)

    @classmethod
    def _register_subpackage(
        cls,
        full_module_name: str,
        root_package: Optional[str] = None,
    ) -> None:
        """Registers a subpackage and its contents recursively."""
        try:
            sub_package = importlib.import_module(full_module_name)
            cls._register_submodules(sub_package.__path__, full_module_name, root_package=root_package)
        except ModuleNotFoundError as e:
            internal_logger.debug(
                f"Skipping subpackage '{full_module_name}': {e}")

    @staticmethod
    def _locate_implementation(module: ModuleType, interface: Type[T]) -> Optional[Type[T]]:
        """Locates a class in the module that implements the given interface."""
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if obj is not interface and issubclass(obj, interface) and not inspect.isabstract(obj):
                return obj
        return None

    @staticmethod
    def _parse_config_entry(config_dict: Any) -> Tuple[str, Any]:
        """Validate and extract the single (name, config) entry from a factory config dict."""
        if not isinstance(config_dict, dict) or not config_dict:
            raise OpticsError(Code.E0503, message="Each item must be a dict of {name: config}")
        name = next(iter(config_dict.keys()))
        if not isinstance(name, str):
            raise OpticsError(Code.E0503, message="Each item key must be a string")
        return name, config_dict[name]

    @classmethod
    def _canonical_module_path(cls, name: str, package: str) -> str:
        """Return the canonical registered module path for ``name`` under ``package``."""
        key = cls._registry_key(name, package)
        return cls._registry.module_paths.get(key, key)

    @classmethod
    def _resolve_module(cls, name: str, package: str) -> ModuleType:
        """Load or re-import the module for ``name`` under ``package``."""
        key = cls._registry_key(name, package)
        module_path = cls._registry.module_paths.get(key)
        if module_path is not None:
            return importlib.import_module(module_path)
        return cls._load_module(name, package)

    @classmethod
    def _resolve_implementation(cls, name: str, interface: Type[T], package: str) -> Type[T]:
        """Resolve and validate the concrete implementation class for ``name`` once."""
        module = cls._resolve_module(name, package)
        implementation = cls._locate_implementation(module, interface)
        if not implementation:
            raise OpticsError(
                Code.E0603,
                message=f"No implementation found in '{module.__name__}' for {interface.__name__}",
            )
        return implementation

    @staticmethod
    def _build_init_kwargs(
        implementation: Type[T],
        config: Any,
        extra_kwargs: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Collect constructor kwargs accepted by ``implementation.__init__``."""
        sig = inspect.signature(implementation.__init__)
        kwargs: Dict[str, Any] = {}
        if "config" in sig.parameters:
            kwargs["config"] = config
        if extra_kwargs:
            for k, v in extra_kwargs.items():
                if k in sig.parameters:
                    kwargs[k] = v
        return kwargs

    @classmethod
    def _instantiate_implementation(
        cls,
        cache_key: str,
        implementation: Type[T],
        config: Any,
        extra_kwargs: Optional[Dict[str, Any]] = None,
    ) -> T:
        """Instantiate an already-resolved implementation class and record it in this factory's cache."""
        kwargs = cls._build_init_kwargs(implementation, config, extra_kwargs=extra_kwargs)
        instance = implementation(**kwargs)
        cls._registry.instances[cache_key] = instance
        internal_logger.debug(
            f"Instantiated {implementation.__name__} from {implementation.__module__}"
        )
        return instance

    @classmethod
    def create_instance_dynamic(
        cls,
        config_dict: dict,
        interface: Type[T],
        package: str,
        extra_kwargs: dict|None = None,
    ) -> T:
        """Unified instance creation supporting config and extra dependencies (e.g., driver)."""
        name, config = cls._parse_config_entry(config_dict)
        implementation = cls._resolve_implementation(name, interface, package)
        cache_key = cls._canonical_module_path(name, package)
        return cls._instantiate_implementation(cache_key, implementation, config, extra_kwargs=extra_kwargs)

    @classmethod
    def create_instance(cls, name: List[dict], interface: Type[T], package: str) -> T:
        """Creates or retrieves instances from a list of config dicts."""
        if not isinstance(name, list):
            raise OpticsError(Code.E0503, message="Name must be a list of config dicts")
        return cls._create_fallback(name, interface, package)

    @classmethod
    def _create_or_retrieve(cls, config_dict: dict, interface: Type[T], package: str) -> T:
        """Creates a new instance or retrieves a cached one for the given config dict."""
        name, config = cls._parse_config_entry(config_dict)
        cache_key = cls._canonical_module_path(name, package)
        if cache_key in cls._registry.instances:
            internal_logger.debug(f"Returning cached instance for: {name}")
            return cls._registry.instances[cache_key]

        implementation = cls._resolve_implementation(name, interface, package)
        cache_key = cls._canonical_module_path(name, package)
        try:
            instance = cls._instantiate_implementation(cache_key, implementation, config)
        except TypeError as e:
            internal_logger.warning(f"TypeError when passing config to {implementation.__name__}: {e}. Retrying without config.")
            instance = implementation()
            cls._registry.instances[cache_key] = instance
        return instance

    @classmethod
    def _load_module(cls, name: str, package: str) -> ModuleType:
        """Loads a specific module dynamically and returns it."""
        full_module_name = cls._registry_key(name, package)
        try:
            module = importlib.import_module(full_module_name)
            cls._registry.module_paths[full_module_name] = full_module_name
            internal_logger.debug(f"Lazily loaded module: {full_module_name}")
            return module
        except ModuleNotFoundError as e:
            internal_logger.error(
                f"Failed to load module '{full_module_name}': {e}")
            raise OpticsError(Code.E0601, message=f"Module '{name}' not found in package '{package}'") from e

    @classmethod
    def _extract_names(cls, name: List[str | dict] | dict) -> List[str]:
        """Extracts module names from a list or dictionary."""
        if isinstance(name, dict):
            return [k for k, v in name.items() if v]
        if not name or not isinstance(name[0], dict):
            return [str(n) for n in name]
        normalized = []
        for item in name:
            if isinstance(item, dict):
                for k, v in item.items():
                    if v:
                        normalized.append(k)
            else:
                normalized.append(str(item))
        return normalized

    @classmethod
    def _create_fallback(cls, name: List[dict], interface: Type[T], package: str) -> T:
        """Creates a fallback instance from a list of config dicts."""
        instances = []
        for config_dict in name:
            if not isinstance(config_dict, dict):
                continue
            instances.append(cls._create_or_retrieve(config_dict, interface, package))
        return cast(T, InstanceFallback(instances))

    @classmethod
    def clear_instances(cls) -> None:
        """Clears all cached instances."""
        cls._registry.instances.clear()
        internal_logger.debug("Cleared instance cache.")
