"""Appium on Android and Selenium read responses only with ``capture_responses: true``, and a suite that waits for
one turns it on: for the devices whose steps wait, never where the config gives ``capture_responses`` itself."""
from typing import Any, Collection, Iterable, Mapping, Optional, Sequence

from optics_framework.common.config_handler import Config, DependencyConfig, Sources
from optics_framework.common.utils import promote_appium_options

CAPTURE_RESPONSES = "capture_responses"
_WAIT_FOR_RESPONSE = "wait_for_response"


def reads_responses_when_asked(driver: str, capabilities: Mapping[str, Any]) -> bool:
    """Whether ``capture_responses: true`` lets ``driver`` read responses: Selenium, and Appium on Android."""
    if driver == "selenium":
        return True
    if driver != "appium":
        return False
    caps = promote_appium_options(dict(capabilities))
    # platformName as the Appium driver reads it: the two standard keys first, then the key in any letter case.
    platform = caps.get("platformName") or caps.get("appium:platformName") or next(
        (value for key, value in caps.items() if key.lower() == "platformname"), None)
    return str(platform or "").strip().lower() == "android"


def waiting_devices(steps: Iterable[tuple[Optional[str], str]], modules: Mapping[str, Sequence[Sequence[Any]]]) -> frozenset[str]:
    """The devices of the ``(device, step)`` pairs whose step waits for a response, itself or in a module it runs at any
    depth; ``""`` stands for a step that names no device. ``modules`` maps a module's name to its ``(keyword, params)``."""
    waits: dict[str, bool] = {}

    def waited(name: str) -> bool:
        if "_".join(name.split()).lower() == _WAIT_FOR_RESPONSE:
            return True
        if name not in waits:
            waits[name] = False  # a module that runs itself waits only if one of its other steps does
            waits[name] = any(waited(str(step[0])) for step in modules.get(name) or ())
        return waits[name]

    return frozenset(device or "" for device, step in steps if waited(step))


def _captured(driver: str, capabilities: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """``capabilities`` with ``capture_responses: true``, or None where they stay as they are."""
    if CAPTURE_RESPONSES in capabilities or not reads_responses_when_asked(driver, capabilities):
        return None
    return {**capabilities, CAPTURE_RESPONSES: True}


def _sources(sources: Sources) -> Sources:
    return [{driver: _driver(driver, details) for driver, details in source.items()} for source in sources]


def _driver(driver: str, details: DependencyConfig) -> DependencyConfig:
    capabilities = _captured(driver, details.capabilities)
    return details if capabilities is None else details.model_copy(update={"capabilities": capabilities})


def with_response_capture(config: Config, devices: Collection[str]) -> Config:
    """``config`` with ``capture_responses: true`` for the drivers of ``devices`` that read responses only when asked;
    ``""`` is the top-level ``driver_sources``. ``config`` itself does not change."""
    update: dict[str, Any] = {}
    if "" in devices:
        update["driver_sources"] = _sources(config.driver_sources)
    if any(name in devices for name in config.devices):
        update["devices"] = {
            name: entry.model_copy(update={"driver_sources": _sources(entry.driver_sources)}) if name in devices else entry
            for name, entry in config.devices.items()
        }
    return config.model_copy(update=update) if update else config


def _plain_sources(sources: Any) -> Any:
    if not isinstance(sources, list):
        return sources
    return [
        {driver: _plain_driver(driver, details) for driver, details in source.items()} if isinstance(source, dict) else source
        for source in sources
    ]


def _plain_driver(driver: str, details: Any) -> Any:
    if not isinstance(details, dict) or not isinstance(details.get("capabilities") or {}, dict):
        return details
    captured = _captured(driver, details.get("capabilities") or {})
    return details if captured is None else {**details, "capabilities": captured}


def capture_responses_on(config: dict[str, Any], devices: Collection[str] = ("",)) -> dict[str, Any]:
    """``with_response_capture`` for a config as a dict, as a generated suite holds it once ``resolve_config_file``
    has read its ``$from`` and ``${VAR}`` values, so a ``capture_responses`` that one of them gives stays as it is."""
    config = dict(config)
    if "" in devices and "driver_sources" in config:
        config["driver_sources"] = _plain_sources(config["driver_sources"])
    if isinstance(config.get("devices"), dict):
        config["devices"] = {
            name: {**entry, "driver_sources": _plain_sources(entry.get("driver_sources"))}
            if name in devices and isinstance(entry, dict) else entry
            for name, entry in config["devices"].items()
        }
    return config
