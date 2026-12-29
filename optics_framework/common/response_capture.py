"""Appium on Android and Selenium read responses only with ``capture_responses: true``, and a suite that waits for
one turns it on: for the devices whose steps wait, never where the config gives ``capture_responses`` itself, nor where
an Appium config sets the ChromeDriver performance log to a level that capture would change."""
from typing import Any, Collection, Iterable, Mapping, Optional, Sequence

from optics_framework.common.config_handler import Config, DependencyConfig, Sources
from optics_framework.common.runner.step_params import is_keyword_param
from optics_framework.common.utils import promote_appium_options

CAPTURE_RESPONSES = "capture_responses"
_WAIT_FOR_RESPONSE = "wait_for_response"
# The param that names the module a flow-control keyword always runs, as runs_module marks it on the keyword.
_MODULE_PARAMS = {"execute_module": "module_name", "run_loop": "target"}


def appium_platform_name(capabilities: Mapping[str, Any]) -> str:
    """platformName as the Appium driver reads it: the two standard keys first, then the key in any letter case."""
    caps = promote_appium_options(dict(capabilities))
    platform = caps.get("platformName") or caps.get("appium:platformName") or next(
        (value for key, value in caps.items() if key.lower() == "platformname"), None)
    return str(platform or "").strip()


def reads_responses_when_asked(driver: str, capabilities: Mapping[str, Any]) -> bool:
    """Whether ``capture_responses: true`` lets ``driver`` read responses: Selenium, and Appium on Android."""
    if driver == "selenium":
        return True
    return driver == "appium" and appium_platform_name(capabilities).lower() == "android"


def _keyword(name: str) -> str:
    return "_".join(name.split()).lower()


def _modules_a_step_runs(keyword: str, params: Sequence[Any]) -> list[str]:
    """The names of the modules a flow-control step may run: an Execute Module or Run Loop module, a Condition's
    targets and else target, and a condition that names a module, which a ``!`` before it inverts."""
    texts = [str(param) for param in params]
    if keyword in _MODULE_PARAMS:
        named = [text.split("=", 1) for text in texts if is_keyword_param(text)]
        given = [value for name, value in named if name.strip() == _MODULE_PARAMS[keyword]]
        # As the runner binds them: the last value the step names for the param, else its first value.
        return [text.strip(" ") for text in (given[-1:] or texts[:1])]
    if keyword != "condition":
        return []
    texts = [text.strip(" ") for text in texts]
    paired = len(texts) - len(texts) % 2
    # The runner strips a condition of all whitespace, tabs too, before it reads the `!`; a target only of spaces.
    conditions = [text.strip() for text in texts[0:paired:2]]
    conditions = [text[1:].strip() if text.startswith("!") else text for text in conditions]
    return conditions + texts[1:paired:2] + texts[paired:]


def _waits(name: str, runs: Mapping[str, Collection[str]]) -> bool:
    """Whether the step ``name`` waits for a response, itself or in a module it runs at any depth."""
    seen: set[str] = set()
    todo = [name]
    while todo:
        current = todo.pop()
        if _keyword(current) == _WAIT_FOR_RESPONSE:
            return True
        if current not in seen:
            seen.add(current)
            todo.extend(runs.get(current, ()))
    return False


def _runs(rows: Sequence[Sequence[Any]]) -> set[str]:
    """What the steps of a module run: each step's keyword, a module when it names one, and the modules a flow-control
    step runs."""
    return {
        run
        for row in rows
        for run in (str(row[0]), *_modules_a_step_runs(_keyword(str(row[0])), row[1] if len(row) > 1 else ()))
    }


def waiting_devices(steps: Iterable[tuple[Optional[str], str]], modules: Mapping[str, Sequence[Sequence[Any]]]) -> frozenset[str]:
    """The devices of the ``(device, step)`` pairs whose step waits for a response, itself or in a module it runs at any
    depth, as a step or through a flow-control step; ``""`` stands for a step that names no device.
    ``modules`` maps a module's name to its ``(keyword, params)``."""
    runs = {name: _runs(rows or ()) for name, rows in modules.items()}
    known: dict[str, bool] = {}

    def waits(step: str) -> bool:
        if step not in known:
            known[step] = _waits(step, runs)
        return known[step]

    return frozenset(device or "" for device, step in steps if waits(step))


def _sets_performance_log(capabilities: Mapping[str, Any]) -> bool:
    """Whether Appium ``capabilities`` give the ChromeDriver performance log a level other than the ALL capture sets."""
    caps = promote_appium_options(dict(capabilities))
    return any(
        isinstance(prefs, dict) and "performance" in prefs and str(prefs["performance"]).strip().upper() != "ALL"
        for prefs in (caps.get("chromeLoggingPrefs"), caps.get("appium:chromeLoggingPrefs"))
    )


def _captured(driver: str, capabilities: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """``capabilities`` with ``capture_responses: true``, or None where they stay as they are."""
    if CAPTURE_RESPONSES in capabilities or not reads_responses_when_asked(driver, capabilities):
        return None
    if driver == "appium" and _sets_performance_log(capabilities):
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
