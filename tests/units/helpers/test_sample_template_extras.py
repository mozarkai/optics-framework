from pathlib import Path

from optics_framework.common.config_handler import load_project_yaml
from optics_framework.helper.setup import ALL_ENGINES, _BUNDLES, _norm

_DEPENDENCY_SECTIONS = (
    "driver_sources",
    "elements_sources",
    "text_detection",
    "image_detection",
    "llm_models",
)

# Built-in sources shipped in core without their own extra in helper/setup.py.
_BUILTIN_SOURCES = {
    "appium_find_element",
    "appium_page_source",
    "appium_screenshot",
    "appium_web",
    "camera_screenshot",
    "usb_screenshot",
    "playwright_find_element",
    "playwright_page_source",
    "playwright_screenshot",
    "templatematch",
    "remote_ocr",
    "remote_oir",
}


def _known_installable_keys() -> set[str]:
    known: set[str] = set()
    for engine in ALL_ENGINES.values():
        known.add(_norm(engine.extra))
        known.add(_norm(engine.name))
        for alias in engine.aliases:
            known.add(_norm(alias))
    for bundle_name, engines in _BUNDLES.items():
        known.add(_norm(bundle_name))
        for engine in engines:
            known.add(_norm(engine.extra))
    return known


def _enabled_entries(config_data: dict) -> list[tuple[str, str]]:
    enabled: list[tuple[str, str]] = []
    for section in _DEPENDENCY_SECTIONS:
        items = config_data.get(section) or []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            for key, details in entry.items():
                if isinstance(details, dict) and details.get("enabled") is True:
                    enabled.append((section, str(key)))
    return enabled


def test_sample_templates_use_known_or_installable_engines() -> None:
    samples_dir = Path("optics_framework/samples")
    sample_dirs = sorted(path for path in samples_dir.iterdir() if path.is_dir())
    assert sample_dirs

    allowed = _known_installable_keys() | {_norm(name) for name in _BUILTIN_SOURCES}
    missing: list[str] = []

    for sample_dir in sample_dirs:
        config_path = sample_dir / "config.yaml"
        assert config_path.is_file()
        data = load_project_yaml(str(config_path))
        assert isinstance(data, dict)
        for section, key in _enabled_entries(data):
            if _norm(key) not in allowed:
                missing.append(f"{sample_dir.name}/{section}.{key}")

    assert not missing, f"Unmapped enabled sample engines: {', '.join(missing)}"
