"""Behavioral tests for factory registry isolation and single-pass implementation resolution."""
from __future__ import annotations

import importlib
from pathlib import Path
import sys
from typing import Any, Callable, Optional

import pytest

from optics_framework.common.base_factory import GenericFactory
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import (
    DeviceFactory,
    ElementSourceFactory,
    ImageFactory,
    LLMFactory,
    TextFactory,
)
from optics_framework.common.image_interface import ImageInterface
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.text_interface import TextInterface

_FACTORIES = (
    GenericFactory,
    DeviceFactory,
    ElementSourceFactory,
    ImageFactory,
    TextFactory,
    LLMFactory,
)


class _TempPackageFactory:
    """Writes temporary importable packages and tracks their roots for cleanup."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.created_roots: set[str] = set()

    def write(self, pkg_name: str, modules: dict[str, str]) -> str:
        root_name = pkg_name.split(".", 1)[0]
        self.created_roots.add(root_name)
        pkg_dir = self.root.joinpath(*pkg_name.split("."))
        pkg_dir.mkdir(parents=True, exist_ok=True)
        cursor = self.root
        for part in pkg_name.split("."):
            cursor = cursor / part
            init_file = cursor / "__init__.py"
            if not init_file.exists():
                init_file.write_text("", encoding="utf-8")
        for mod_name, body in modules.items():
            (pkg_dir / f"{mod_name}.py").write_text(body, encoding="utf-8")
        importlib.invalidate_caches()
        return pkg_name


@pytest.fixture
def temp_packages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create temporary packages while restoring sys.modules and factory registries cleanly."""
    monkeypatch.syspath_prepend(str(tmp_path))
    snapshots: dict[int, tuple[Any, dict[str, str], dict[str, Any]]] = {}
    for factory in _FACTORIES:
        registry = factory._registry
        if id(registry) not in snapshots:
            snapshots[id(registry)] = (
                registry,
                dict(registry.module_paths),
                dict(registry.instances),
            )
    builder = _TempPackageFactory(tmp_path)
    try:
        yield builder
    finally:
        for registry, orig_paths, orig_instances in snapshots.values():
            registry.module_paths.clear()
            registry.module_paths.update(orig_paths)
            registry.instances.clear()
            registry.instances.update(orig_instances)
        for mod_name in list(sys.modules):
            if any(mod_name == root or mod_name.startswith(f"{root}.") for root in builder.created_roots):
                del sys.modules[mod_name]
        importlib.invalidate_caches()


def _driver_code(cls_name: str, driver_name: str) -> str:
    return (
        "from tests.units.fakes import Phone, PhoneDriver\n\n"
        f"class {cls_name}(PhoneDriver):\n"
        f"    NAME = {driver_name!r}\n"
        "    def __init__(self, config=None, event_sdk=None):\n"
        "        super().__init__(Phone([]))\n"
        "        self.config = config\n"
        "        self.event_sdk = event_sdk\n"
    )


def _image_code(cls_name: str, marker: str) -> str:
    return (
        "from optics_framework.common.image_interface import ImageInterface\n\n"
        f"class {cls_name}(ImageInterface):\n"
        f"    MARKER = {marker!r}\n"
        "    def __init__(self, config=None):\n"
        "        self.config = config\n"
        "    def find_element(self, *a, **kw): return None\n"
        "    def element_exist(self, *a, **kw): return None\n"
        "    def assert_elements(self, *a, **kw): return (True, None)\n"
    )


def _source_code(cls_name: str, required_driver: Optional[str] = None, any_driver: bool = False) -> str:
    lines = [
        "from optics_framework.common.elementsource_interface import ElementSourceInterface",
        "",
        f"class {cls_name}(ElementSourceInterface):",
    ]
    if required_driver is not None:
        lines.append(f"    REQUIRED_DRIVER_TYPE = {required_driver!r}")
    if any_driver:
        lines.append("    ACCEPTS_ANY_DRIVER = True")
    lines.extend([
        "    def __init__(self, driver=None, config=None):",
        "        self.driver = driver",
        "        self.config = config",
        "    def capture(self): return None",
        "    def get_page_source(self): return ''",
        "    def get_interactive_elements(self, *a, **kw): return []",
        "    def locate(self, *a, **kw): return None",
        "    def assert_elements(self, *a, **kw): return True",
        "    def locate_using_index(self): return None",
    ])
    return "\n".join(lines) + "\n"


def test_concrete_factories_isolate_identically_named_modules(
    temp_packages: _TempPackageFactory, monkeypatch: pytest.MonkeyPatch
):
    drv_pkg = temp_packages.write("test_drv_pkg", {"shared_engine": _driver_code("FakeDrv", "fake")})
    img_pkg = temp_packages.write("test_img_pkg", {"shared_engine": _image_code("FakeImg", "img-ok")})
    monkeypatch.setattr(DeviceFactory, "DEFAULT_PACKAGE", drv_pkg)
    monkeypatch.setattr(ImageFactory, "DEFAULT_PACKAGE", img_pkg)

    drivers = DeviceFactory.get_driver([{"shared_engine": {"enabled": True}}])
    images = ImageFactory.get_driver([{"shared_engine": {"enabled": True}}])

    assert isinstance(drivers.instances[0], DriverInterface)
    assert isinstance(images.instances[0], ImageInterface)
    assert images.instances[0].MARKER == "img-ok"


def test_clear_instances_only_clears_target_factory_cache(temp_packages: _TempPackageFactory):
    iface_pkg = temp_packages.write(
        "test_ifaces_pkg",
        {
            "contracts": (
                "from abc import ABC, abstractmethod\n"
                "class DummyIface(ABC):\n"
                "    @abstractmethod\n"
                "    def tag(self) -> str: pass\n"
                "class OtherIface(ABC):\n"
                "    @abstractmethod\n"
                "    def kind(self) -> str: pass\n"
                "class BaseIface(ABC):\n"
                "    @abstractmethod\n"
                "    def role(self) -> str: pass\n"
            )
        },
    )
    contracts = importlib.import_module(f"{iface_pkg}.contracts")

    pkg_a = temp_packages.write(
        "test_cache_pkg_a",
        {
            "widget_a": (
                f"from {iface_pkg}.contracts import DummyIface\n"
                "class WidgetA(DummyIface):\n"
                "    def __init__(self, config=None): self.config = config\n"
                "    def tag(self): return 'a'\n"
            )
        },
    )
    pkg_b = temp_packages.write(
        "test_cache_pkg_b",
        {
            "widget_b": (
                f"from {iface_pkg}.contracts import OtherIface\n"
                "class WidgetB(OtherIface):\n"
                "    def __init__(self, config=None): self.config = config\n"
                "    def kind(self): return 'b'\n"
            )
        },
    )
    pkg_base = temp_packages.write(
        "test_cache_pkg_base",
        {
            "widget_base": (
                f"from {iface_pkg}.contracts import BaseIface\n"
                "class WidgetBase(BaseIface):\n"
                "    def __init__(self, config=None): self.config = config\n"
                "    def role(self): return 'base'\n"
            )
        },
    )

    class FactoryA(GenericFactory):
        pass

    class FactoryB(GenericFactory):
        pass

    inst_a1 = FactoryA.create_instance([{"widget_a": {"v": 1}}], contracts.DummyIface, pkg_a).instances[0]
    inst_b1 = FactoryB.create_instance([{"widget_b": {"v": 1}}], contracts.OtherIface, pkg_b).instances[0]
    inst_base1 = GenericFactory.create_instance([{"widget_base": {"v": 1}}], contracts.BaseIface, pkg_base).instances[0]

    assert FactoryA.create_instance([{"widget_a": {"v": 1}}], contracts.DummyIface, pkg_a).instances[0] is inst_a1
    assert FactoryB.create_instance([{"widget_b": {"v": 1}}], contracts.OtherIface, pkg_b).instances[0] is inst_b1
    assert GenericFactory.create_instance([{"widget_base": {"v": 1}}], contracts.BaseIface, pkg_base).instances[0] is inst_base1

    FactoryA.clear_instances()
    inst_a2 = FactoryA.create_instance([{"widget_a": {"v": 1}}], contracts.DummyIface, pkg_a).instances[0]
    assert inst_a2 is not inst_a1
    assert FactoryB.create_instance([{"widget_b": {"v": 1}}], contracts.OtherIface, pkg_b).instances[0] is inst_b1
    assert GenericFactory.create_instance([{"widget_base": {"v": 1}}], contracts.BaseIface, pkg_base).instances[0] is inst_base1

    GenericFactory.clear_instances()
    inst_base2 = GenericFactory.create_instance([{"widget_base": {"v": 1}}], contracts.BaseIface, pkg_base).instances[0]
    assert inst_base2 is not inst_base1
    assert FactoryA.create_instance([{"widget_a": {"v": 1}}], contracts.DummyIface, pkg_a).instances[0] is inst_a2
    assert FactoryB.create_instance([{"widget_b": {"v": 1}}], contracts.OtherIface, pkg_b).instances[0] is inst_b1


def test_same_factory_isolates_same_module_name_across_packages(temp_packages: _TempPackageFactory):
    iface_pkg = temp_packages.write(
        "test_multi_ifaces_pkg",
        {
            "contracts": (
                "from abc import ABC, abstractmethod\n"
                "class AdapterIface(ABC):\n"
                "    @abstractmethod\n"
                "    def tag(self) -> str: pass\n"
            )
        },
    )
    contracts = importlib.import_module(f"{iface_pkg}.contracts")

    pkg_one = temp_packages.write(
        "test_multi_pkg_one",
        {
            "adapter": (
                f"from {iface_pkg}.contracts import AdapterIface\n"
                "class OneAdapter(AdapterIface):\n"
                "    def tag(self): return 'one'\n"
            )
        },
    )
    pkg_two = temp_packages.write(
        "test_multi_pkg_two",
        {
            "adapter": (
                f"from {iface_pkg}.contracts import AdapterIface\n"
                "class TwoAdapter(AdapterIface):\n"
                "    def tag(self): return 'two'\n"
            )
        },
    )

    class MultiPkgFactory(GenericFactory):
        pass

    first = MultiPkgFactory.create_instance_dynamic({"adapter": {}}, contracts.AdapterIface, pkg_one)
    second = MultiPkgFactory.create_instance_dynamic({"adapter": {}}, contracts.AdapterIface, pkg_two)

    assert first.tag() == "one"
    assert second.tag() == "two"


def test_recursive_package_registration_subpackages_and_cache_identity(temp_packages: _TempPackageFactory):
    iface_pkg = temp_packages.write(
        "test_rec_ifaces_pkg",
        {
            "contracts": (
                "from abc import ABC, abstractmethod\n"
                "class WorkerIface(ABC):\n"
                "    @abstractmethod\n"
                "    def label(self) -> str: pass\n"
            )
        },
    )
    contracts = importlib.import_module(f"{iface_pkg}.contracts")

    root_pkg = temp_packages.write("test_rec_root", {})
    temp_packages.write(
        "test_rec_root.sub_a",
        {
            "worker": (
                f"from {iface_pkg}.contracts import WorkerIface\n"
                "class WorkerA(WorkerIface):\n"
                "    def label(self): return 'sub_a.worker'\n"
            ),
            "unique_mod": (
                f"from {iface_pkg}.contracts import WorkerIface\n"
                "class UniqueImpl(WorkerIface):\n"
                "    def label(self): return 'sub_a.unique'\n"
            ),
        },
    )
    temp_packages.write(
        "test_rec_root.sub_a.nested",
        {
            "leaf": (
                f"from {iface_pkg}.contracts import WorkerIface\n"
                "class LeafImpl(WorkerIface):\n"
                "    def label(self): return 'sub_a.nested.leaf'\n"
            ),
        },
    )
    temp_packages.write(
        "test_rec_root.sub_b",
        {
            "worker": (
                f"from {iface_pkg}.contracts import WorkerIface\n"
                "class WorkerB(WorkerIface):\n"
                "    def label(self): return 'sub_b.worker'\n"
            ),
        },
    )

    class RecursiveFactory(GenericFactory):
        pass

    RecursiveFactory.register_package(root_pkg)

    # Ambiguous unqualified lookup deterministically returns the first match in sorted order.
    worker_a = RecursiveFactory.create_instance_dynamic({"sub_a.worker": {}}, contracts.WorkerIface, root_pkg)
    worker_b = RecursiveFactory.create_instance_dynamic({"sub_b.worker": {}}, contracts.WorkerIface, root_pkg)
    worker_unqualified = RecursiveFactory.create_instance_dynamic({"worker": {}}, contracts.WorkerIface, root_pkg)
    assert worker_a.label() == "sub_a.worker"
    assert worker_b.label() == "sub_b.worker"
    assert worker_unqualified.label() == "sub_a.worker"

    by_unqualified = RecursiveFactory.create_instance([{"unique_mod": {}}], contracts.WorkerIface, root_pkg).instances[0]
    by_sub_qualified = RecursiveFactory.create_instance(
        [{"sub_a.unique_mod": {}}], contracts.WorkerIface, root_pkg
    ).instances[0]
    by_full_qualified = RecursiveFactory.create_instance(
        [{f"{root_pkg}.sub_a.unique_mod": {}}], contracts.WorkerIface, root_pkg
    ).instances[0]

    assert by_unqualified.label() == "sub_a.unique"
    assert by_sub_qualified is by_unqualified
    assert by_full_qualified is by_unqualified

    leaf_dynamic = RecursiveFactory.create_instance_dynamic({"leaf": {}}, contracts.WorkerIface, root_pkg)
    leaf_cached = RecursiveFactory.create_instance(
        [{"sub_a.nested.leaf": {}}], contracts.WorkerIface, root_pkg
    ).instances[0]
    assert leaf_dynamic.label() == "sub_a.nested.leaf"
    assert leaf_cached is leaf_dynamic

    leaf_dynamic_2 = RecursiveFactory.create_instance_dynamic({"sub_a.nested.leaf": {}}, contracts.WorkerIface, root_pkg)
    assert leaf_dynamic_2 is not leaf_dynamic
    latest_cached = RecursiveFactory.create_instance([{"leaf": {}}], contracts.WorkerIface, root_pkg).instances[0]
    assert latest_cached is leaf_dynamic_2


def test_element_source_alias_uses_canonical_cache_key(
    temp_packages: _TempPackageFactory, monkeypatch: pytest.MonkeyPatch
):
    drv_pkg = temp_packages.write("test_es_alias_drv", {"alpha_drv": _driver_code("AlphaDriver", "alpha")})
    src_root = temp_packages.write("test_es_alias_root", {})
    temp_packages.write(
        "test_es_alias_root.sub",
        {"alias_src": _source_code("AliasSource", required_driver="alpha")},
    )
    monkeypatch.setattr(DeviceFactory, "DEFAULT_PACKAGE", drv_pkg)
    monkeypatch.setattr(ElementSourceFactory, "DEFAULT_PACKAGE", src_root)

    ElementSourceFactory.register_package(src_root)
    drivers = DeviceFactory.get_driver([{"alpha_drv": {}}])
    aliased = ElementSourceFactory.get_driver([{"alias_src": {"mode": "fast"}}], drivers).instances[0]
    canonical_cached = ElementSourceFactory.create_instance(
        [{"sub.alias_src": {"mode": "fast"}}], ElementSourceInterface, src_root
    ).instances[0]

    assert aliased.driver is drivers.instances[0]
    assert aliased.config == {"mode": "fast"}
    assert canonical_cached is aliased


def test_element_source_factory_driver_matching_and_single_pass_resolution(
    temp_packages: _TempPackageFactory, monkeypatch: pytest.MonkeyPatch
):
    drv_pkg = temp_packages.write(
        "test_match_drv_pkg",
        {
            "alpha_drv": _driver_code("AlphaDriver", "alpha"),
            "beta_drv": _driver_code("BetaDriver", "beta"),
        },
    )
    src_pkg = temp_packages.write(
        "test_match_src_pkg",
        {
            "beta_src": _source_code("BetaSource", required_driver="beta"),
            "any_src": _source_code("AnySource", any_driver=True),
            "unmatched_src": _source_code("UnmatchedSource", required_driver="gamma"),
        },
    )
    monkeypatch.setattr(DeviceFactory, "DEFAULT_PACKAGE", drv_pkg)
    monkeypatch.setattr(ElementSourceFactory, "DEFAULT_PACKAGE", src_pkg)

    locate_calls: list[str] = []
    import_calls: list[str] = []
    original_locate = ElementSourceFactory._locate_implementation
    original_import: Callable[..., Any] = importlib.import_module

    def tracked_locate(module, interface):
        locate_calls.append(module.__name__)
        return original_locate(module, interface)

    def tracked_import(name, package=None):
        if name.startswith(f"{src_pkg}."):
            import_calls.append(name)
        return original_import(name, package)

    monkeypatch.setattr(ElementSourceFactory, "_locate_implementation", staticmethod(tracked_locate))
    monkeypatch.setattr(importlib, "import_module", tracked_import)

    drivers = DeviceFactory.get_driver([{"alpha_drv": {}}, {"beta_drv": {}}])
    sources = ElementSourceFactory.get_driver(
        [
            {"beta_src": {"timeout": 5}},
            {"any_src": {"fps": 30}},
            {"unmatched_src": {}},
        ],
        drivers,
    )

    beta_source, any_source, unmatched_source = sources.instances
    assert beta_source.driver is drivers.instances[1]
    assert beta_source.config == {"timeout": 5}
    assert any_source.driver is drivers.instances[0]
    assert any_source.config == {"fps": 30}
    assert unmatched_source.driver is None
    assert locate_calls == [
        f"{src_pkg}.beta_src",
        f"{src_pkg}.any_src",
        f"{src_pkg}.unmatched_src",
    ]
    assert import_calls == [
        f"{src_pkg}.beta_src",
        f"{src_pkg}.any_src",
        f"{src_pkg}.unmatched_src",
    ]


def test_factory_error_handling_for_missing_module_invalid_impl_and_bad_config(
    temp_packages: _TempPackageFactory, monkeypatch: pytest.MonkeyPatch
):
    bad_pkg = temp_packages.write(
        "test_bad_pkg",
        {"no_impl": "class Unrelated:\n    pass\n"},
    )
    monkeypatch.setattr(ImageFactory, "DEFAULT_PACKAGE", bad_pkg)

    with pytest.raises(OpticsError) as missing_err:
        ImageFactory.get_driver([{"does_not_exist": {}}])
    assert missing_err.value.code == Code.E0601

    with pytest.raises(OpticsError) as impl_err:
        ImageFactory.get_driver([{"no_impl": {}}])
    assert impl_err.value.code == Code.E0603

    with pytest.raises(OpticsError) as cfg_err:
        ImageFactory.create_instance_dynamic({}, ImageInterface, bad_pkg)
    assert cfg_err.value.code == Code.E0503

    with pytest.raises(OpticsError) as type_err:
        ImageFactory.create_instance_dynamic("not-a-dict", ImageInterface, bad_pkg)  # type: ignore[arg-type]
    assert type_err.value.code == Code.E0503

    bad_key_entry: Any = {123: {}}
    bad_key_calls: tuple[Callable[[], Any], ...] = (
        lambda: GenericFactory.create_instance_dynamic(bad_key_entry, ImageInterface, bad_pkg),
        lambda: GenericFactory.create_instance([bad_key_entry], ImageInterface, bad_pkg),
        lambda: DeviceFactory.get_driver([bad_key_entry]),
        lambda: ElementSourceFactory.get_driver([bad_key_entry], InstanceFallback([])),
        lambda: ImageFactory.get_driver([bad_key_entry]),
        lambda: TextFactory.get_driver([bad_key_entry]),
        lambda: LLMFactory.get_driver([bad_key_entry]),
    )
    for call in bad_key_calls:
        with pytest.raises(OpticsError) as key_err:
            call()
        assert key_err.value.code == Code.E0503


def test_public_factory_apis_and_register_package_compatibility(temp_packages: _TempPackageFactory):
    pkg = temp_packages.write(
        "test_reg_pkg",
        {
            "sample_text": (
                "from optics_framework.common.text_interface import TextInterface\n"
                "class SampleText(TextInterface):\n"
                "    def __init__(self, config=None): self.config = config\n"
                "    def detect_text(self, *a, **kw): return []\n"
            ),
            "sample_llm": (
                "from optics_framework.common.llm_interface import LLMInterface\n"
                "class SampleLLM(LLMInterface):\n"
                "    def __init__(self, config=None): self.config = config\n"
                "    def generate(self, *a, **kw): return ''\n"
            ),
        },
    )

    class CustomTextFactory(GenericFactory[TextInterface]):
        pass

    CustomTextFactory.register_package(pkg)
    text_inst = CustomTextFactory.create_instance_dynamic({"sample_text": {"lang": "en"}}, TextInterface, pkg)
    assert isinstance(text_inst, TextInterface)
    assert text_inst.config == {"lang": "en"}

    llm_fallback = LLMFactory.get_driver([])
    assert isinstance(llm_fallback, InstanceFallback)
    assert llm_fallback.instances == []

    text_fallback = TextFactory.get_driver([])
    assert isinstance(text_fallback, InstanceFallback)
    assert text_fallback.instances == []

    assert "appium_find_element" in ElementSourceFactory.available_sources("appium")

    class CustomLLMFactory(GenericFactory[LLMInterface]):
        pass

    llm_inst = CustomLLMFactory.create_instance_dynamic({"sample_llm": {}}, LLMInterface, pkg)
    assert isinstance(llm_inst, LLMInterface)
