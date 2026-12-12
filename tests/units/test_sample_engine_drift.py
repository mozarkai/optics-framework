from __future__ import annotations

from pathlib import Path
import tomllib

import pytest
import yaml
from pydantic import TypeAdapter, ValidationError

from optics_framework.common.config_handler import (
    ProjectYamlError,
    load_project_yaml,
    resolve_config_file,
)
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
    "text_detection": {
        **_extra_mapping(TEXT_ENGINES),
        "googlevision": "google-vision",
    },
    "llm_models": _extra_mapping(LLM_ENGINES),
}


def _sample_directories(samples_dir: Path = SAMPLES_DIR) -> list[Path]:
    return sorted(
        path for path in samples_dir.iterdir()
        if path.is_dir() and not path.name.startswith(".") and path.name != "__pycache__"
    )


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
    try:
        enabled = TypeAdapter(bool).validate_python(settings["enabled"])
    except ValidationError:
        pytest.fail(f"{sample.name}: {section}.{engine}.enabled must be a boolean")
    return engine, {**settings, "enabled": enabled}


def _enabled_engines(sample: Path, config: dict) -> list[tuple[str, str]]:
    enabled = []
    for section in SECTIONS:
        entries = config.get(
            section,
            config.get("element_sources", []) if section == "elements_sources" else [],
        )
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
    config = load_project_yaml(str(config_path))
    if not isinstance(config, dict):
        pytest.fail(f"{sample.name}: config.yaml must contain a mapping")
    config = resolve_config_file(config, str(sample))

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


def test_sample_discovery_matches_template_rules_without_hiding_bad_samples(tmp_path):
    valid = _write_sample(tmp_path, {}, "valid")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / "ordinary.txt").write_text("not a sample", encoding="utf-8")
    missing_config = tmp_path / "missing-config"
    missing_config.mkdir()

    samples = _sample_directories(tmp_path)

    assert samples == [missing_config, valid]
    assert _validate_sample(valid) is None
    with pytest.raises(pytest.fail.Exception, match="missing-config: missing config.yaml"):
        _validate_sample(missing_config)


@pytest.mark.parametrize(
    ("entry", "fails"),
    [
        ({"playwright_find_element": {"enabled": True}}, False),
        ({"not_an_engine": {"enabled": True}}, True),
        ({"not_an_engine": {"enabled": False}}, False),
    ],
)
def test_element_sources_alias_validates_enabled_engines(tmp_path, entry, fails):
    sample = _write_sample(tmp_path, {"element_sources": [entry]})

    if fails:
        with pytest.raises(
            pytest.fail.Exception,
            match="elements_sources enables unsupported engine 'not_an_engine'",
        ):
            _validate_sample(sample)
    else:
        assert _validate_sample(sample) is None


def test_elements_sources_wins_over_the_element_sources_alias(tmp_path):
    sample = _write_sample(
        tmp_path,
        {
            "element_sources": [{"not_an_engine": {"enabled": True}}],
            "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        },
    )

    assert _validate_sample(sample) is None


@pytest.mark.parametrize("alias_value", [None, {"not_an_engine": {"enabled": True}}])
def test_malformed_element_sources_alias_fails_as_elements_sources(tmp_path, alias_value):
    sample = _write_sample(tmp_path, {"element_sources": alias_value})

    with pytest.raises(pytest.fail.Exception, match="elements_sources must be a list"):
        _validate_sample(sample)


def test_empty_element_sources_alias_has_no_enabled_engines(tmp_path):
    sample = _write_sample(tmp_path, {"element_sources": []})

    assert _validate_sample(sample) is None


def test_googlevision_alias_maps_to_its_installable_extra(tmp_path):
    sample = _write_sample(
        tmp_path, {"text_detection": [{"googlevision": {"enabled": True}}]}
    )

    assert _validate_sample(sample) is None
    missing_extras = set()
    with pytest.raises(
        pytest.fail.Exception,
        match="text_detection.googlevision maps to missing extra 'google-vision'",
    ):
        _validate_sample(sample, extras=missing_extras)

    wrong_section = _write_sample(
        tmp_path,
        {"driver_sources": [{"googlevision": {"enabled": True}}]},
        name="wrong-section",
    )
    with pytest.raises(
        pytest.fail.Exception,
        match="driver_sources enables unsupported engine 'googlevision'",
    ):
        _validate_sample(wrong_section)


@pytest.mark.parametrize(
    ("value", "fails"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        (1, True),
        (0, False),
        ("not-a-bool", True),
    ],
)
def test_enabled_values_follow_runtime_boolean_rules(tmp_path, value, fails):
    sample = _write_sample(
        tmp_path, {"driver_sources": [{"not_an_engine": {"enabled": value}}]}
    )

    if value == "not-a-bool":
        with pytest.raises(pytest.fail.Exception, match="enabled must be a boolean"):
            _validate_sample(sample)
    elif fails:
        with pytest.raises(
            pytest.fail.Exception,
            match="driver_sources enables unsupported engine 'not_an_engine'",
        ):
            _validate_sample(sample)
    else:
        assert _validate_sample(sample) is None


@pytest.mark.parametrize(("value", "fails"), [("true", True), ("false", False)])
def test_enabled_environment_values_follow_runtime_boolean_rules(tmp_path, monkeypatch, value, fails):
    monkeypatch.setenv("ENABLED", value)
    sample = _write_sample(
        tmp_path, {"driver_sources": [{"not_an_engine": {"enabled": "$ENABLED"}}]}
    )

    if fails:
        with pytest.raises(
            pytest.fail.Exception,
            match="driver_sources enables unsupported engine 'not_an_engine'",
        ):
            _validate_sample(sample)
    else:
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


def test_missing_sample_config_fails_clearly(tmp_path):
    sample = tmp_path / "sample"
    sample.mkdir()

    with pytest.raises(pytest.fail.Exception, match="missing config.yaml"):
        _validate_sample(sample)


@pytest.mark.parametrize(
    ("contents", "error", "match"),
    [
        ("not: [valid", yaml.YAMLError, "while parsing"),
        ("loop: &loop [*loop]", ProjectYamlError, "refers to itself"),
    ],
)
def test_runtime_yaml_parser_rejects_invalid_sample_configs(tmp_path, contents, error, match):
    sample = tmp_path / "sample"
    sample.mkdir()
    (sample / "config.yaml").write_text(contents, encoding="utf-8")

    with pytest.raises(error, match=match):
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
