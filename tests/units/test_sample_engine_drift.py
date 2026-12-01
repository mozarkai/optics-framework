from __future__ import annotations

from pathlib import Path
import tomllib

import pytest
import yaml

from optics_framework.helper.setup import ACTION_DRIVERS, LLM_ENGINES, TEXT_ENGINES


ROOT = Path(__file__).resolve().parents[2]
SAMPLES_DIR = ROOT / "optics_framework" / "samples"
SECTIONS = (
    "driver_sources",
    "elements_sources",
    "text_detection",
    "image_detection",
    "llm_models",
)

# These implementations ship in the core package and do not require an extra.
CORE_ENGINES = {
    "elements_sources": {
        "camera_screenshot",
        "usb_screenshot",
    },
    "image_detection": {"templatematch", "remote_oir"},
    "text_detection": {"remote_ocr"},
}


def _extra_mapping(category) -> dict[str, str]:
    return {
        engine.extra.replace("-", "_"): engine.extra
        for engine in category.engines.values()
    }


SECTION_EXTRAS = {
    "driver_sources": _extra_mapping(ACTION_DRIVERS),
    "elements_sources": {
        "appium_find_element": "appium",
        "appium_page_source": "appium",
        "appium_screenshot": "appium",
        "appium_web": "appium",
        "playwright_find_element": "playwright",
        "playwright_page_source": "playwright",
        "playwright_screenshot": "playwright",
        "selenium_find_element": "selenium",
        "selenium_page_source": "selenium",
        "selenium_screenshot": "selenium",
    },
    "text_detection": _extra_mapping(TEXT_ENGINES),
    "llm_models": _extra_mapping(LLM_ENGINES),
}


def _sample_directories() -> list[Path]:
    return sorted(path for path in SAMPLES_DIR.iterdir() if path.is_dir())


def _declared_extras() -> set[str]:
    with (ROOT / "pyproject.toml").open("rb") as config:
        return set(tomllib.load(config)["tool"]["poetry"]["extras"])


def _validated_engine_entry(sample: Path, section: str, entry: object) -> tuple[str, dict]:
    if not isinstance(entry, dict) or len(entry) != 1:
        pytest.fail(f"{sample.name}: {section} entries must be one-item mappings")
    engine, settings = next(iter(entry.items()))
    if (
        not isinstance(engine, str)
        or not isinstance(settings, dict)
        or "enabled" not in settings
    ):
        pytest.fail(f"{sample.name}: {section} has malformed engine entry {entry!r}")
    if not isinstance(settings["enabled"], bool):
        pytest.fail(f"{sample.name}: {section}.{engine}.enabled must be a boolean")
    return engine, settings


def _enabled_engines(sample: Path, config: dict) -> list[tuple[str, str]]:
    enabled = []
    for section in SECTIONS:
        entries = config.get(section, [])
        if not isinstance(entries, list):
            pytest.fail(f"{sample.name}: {section} must be a list")
        for entry in entries:
            engine, settings = _validated_engine_entry(sample, section, entry)
            if settings["enabled"]:
                enabled.append((section, engine))
    return enabled


def _validate_sample(sample: Path, *, extras: set[str] | None = None) -> None:
    config_path = sample / "config.yaml"
    if not config_path.is_file():
        pytest.fail(f"{sample.name}: missing config.yaml")
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        pytest.fail(f"{sample.name}: invalid config.yaml: {error}")
    if not isinstance(config, dict):
        pytest.fail(f"{sample.name}: config.yaml must contain a mapping")

    declared_extras = _declared_extras() if extras is None else extras
    enabled = _enabled_engines(sample, config)
    for section, engine in enabled:
        if engine in CORE_ENGINES.get(section, set()):
            continue
        extra = SECTION_EXTRAS.get(section, {}).get(engine)
        if extra is None:
            pytest.fail(
                f"{sample.name}: {section} enables unsupported engine '{engine}'"
            )
        if extra not in declared_extras:
            pytest.fail(
                f"{sample.name}: {section}.{engine} maps to missing extra '{extra}'"
            )


def _write_sample(tmp_path, config: dict, name: str = "sample") -> Path:
    sample = tmp_path / name
    sample.mkdir()
    (sample / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return sample


@pytest.mark.parametrize(
    "sample", _sample_directories(), ids=lambda sample: sample.name
)
def test_bundled_sample_engines_map_to_installable_extras(sample):
    assert _validate_sample(sample) is None


@pytest.mark.parametrize(
    ("engine", "enabled", "fails"),
    [
        ("not_an_engine", True, True),
        ("not_an_engine", False, False),
    ],
)
def test_enabled_state_controls_engine_validation(tmp_path, engine, enabled, fails):
    sample = _write_sample(
        tmp_path, {"driver_sources": [{engine: {"enabled": enabled}}]}
    )

    if fails:
        with pytest.raises(pytest.fail.Exception, match=rf"driver_sources.*'{engine}'"):
            _validate_sample(sample)
    else:
        assert _validate_sample(sample) is None


def test_core_and_optional_engines_are_accepted(tmp_path):
    sample = _write_sample(
        tmp_path,
        {
            "driver_sources": [{"playwright": {"enabled": True}}],
            "image_detection": [{"templatematch": {"enabled": True}}],
        },
    )

    assert _validate_sample(sample) is None


def test_engine_mapping_must_name_a_declared_extra(tmp_path, monkeypatch):
    sample = _write_sample(
        tmp_path, {"driver_sources": [{"playwright": {"enabled": True}}]}
    )

    monkeypatch.setitem(SECTION_EXTRAS["driver_sources"], "playwright", "missing")
    with pytest.raises(
        pytest.fail.Exception,
        match="driver_sources.playwright maps to missing extra 'missing'",
    ):
        _validate_sample(sample)


@pytest.mark.parametrize("contents", [None, "not: [valid"])
def test_missing_or_malformed_sample_config_fails_clearly(tmp_path, contents):
    sample = tmp_path / "sample"
    sample.mkdir()
    if contents is not None:
        (sample / "config.yaml").write_text(contents, encoding="utf-8")

    with pytest.raises(
        pytest.fail.Exception, match="(missing config.yaml|invalid config.yaml)"
    ):
        _validate_sample(sample)


def test_engine_in_an_unsupported_section_fails(tmp_path):
    sample = _write_sample(
        tmp_path, {"text_detection": [{"playwright": {"enabled": True}}]}
    )

    with pytest.raises(
        pytest.fail.Exception,
        match="sample: text_detection enables unsupported engine 'playwright'",
    ):
        _validate_sample(sample)


def test_empty_config_uses_framework_defaults(tmp_path):
    sample = _write_sample(tmp_path, {})

    assert _validate_sample(sample) is None
