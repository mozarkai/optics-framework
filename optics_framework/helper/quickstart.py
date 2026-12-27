"""``optics quickstart`` guided onboarding wizard (domain, install, scaffold, configure, doctor, optional first run)."""
import os
import types

from rich.console import Console
from rich.prompt import Confirm, Prompt

from optics_framework.common.config_handler import load_project_yaml
from optics_framework.engines.vision_models.ocr_models import installed_local_engines
from optics_framework.helper import (doctor, execute, initialize, onboarding,
                                     project_config)
from optics_framework.helper.setup import AUDIO_ENGINES, install_extras, resolve_engines

_console = Console()

_DEFAULT_NAME = "my-optics-project"

# Playwright needs only a browser, so a web user reaches a passing test with no
# hardware at all.
_DOMAIN_SAMPLE = {"mobile": "android", "web": "browser", "desktop": "mac_local", "bluetooth": "ble_camera", "mainframe": "mainframe"}

# The engine a domain installs, when the domain is not itself a `setup` bundle.
_INSTALL_TOKEN = {"desktop": "appium"}
# A web platform installs only its own engine; the chrome driver drives an installed browser and needs none.
_PLATFORM_ENGINE = {"web-playwright": "playwright", "web-selenium": "selenium", "web-chrome": None}
_PLATFORM_SAMPLE = {"web-chrome": "browser_profile"}

_TEMPLATE_DOMAINS = {
    "android": "mobile",
    "ios": "mobile",
    "android_tv": "mobile",
    "lg_tv": "mobile",
    "samsung_tv": "mobile",
    "mobile_web": "mobile",
    "browser": "web",
    "browser_profile": "web",
    "two_browsers": "web",
    "ble_camera": "bluetooth",
    "ble_usb": "bluetooth",
    "ble_assistant": "bluetooth",
    "ble_voice_menu": "bluetooth",
    "mac_local": "desktop",
    "mac_cloud": "desktop",
    "windows_cloud": "desktop",
    "mainframe": "mainframe",
}

# The config editor has no TV platform and no devices block, so its answers would replace these with one phone's or browser's settings.
_CONFIGS_THE_EDITOR_CANNOT_WRITE = {"lg_tv", "samsung_tv", "two_browsers"}


def run_quickstart() -> None:
    onboarding.welcome(first_run=onboarding.is_first_run())
    domain = _ask_domain()
    platform = project_config.ask_platform(domain)
    _offer_engine_install(_PLATFORM_ENGINE.get(platform, _INSTALL_TOKEN.get(domain, domain)))
    template = _choose_start(_PLATFORM_SAMPLE.get(platform, _DOMAIN_SAMPLE.get(domain)))
    while template is not None and _TEMPLATE_DOMAINS.get(template, domain) != domain:
        target_domain = _TEMPLATE_DOMAINS[template]
        onboarding.blank_line()
        if Confirm.ask(
            f"The '{template}' sample targets {target_domain}, but you chose "
            f"{domain}. Use it anyway?", default=False):
            break
        template = _choose_template()
    onboarding.blank_line()
    name = Prompt.ask(
        "Project name", default=_DEFAULT_NAME).strip() or _DEFAULT_NAME
    onboarding.blank_line()
    base_path = Prompt.ask("Where should the project live?", default=os.getcwd())
    project_path = os.path.join(base_path, name)
    while os.path.exists(project_path):
        onboarding.blank_line()
        # Every re-prompt offers a free name as its default, so hitting Enter
        # always advances towards an available path instead of re-submitting
        # the colliding one.
        suggestion = _suggest_free_name(base_path, name)
        _console.print(
            f"Project '{project_path}' already exists. Choose a different name.")
        try:
            name = Prompt.ask(
                "Project name", default=suggestion).strip() or suggestion
        except EOFError:
            _console.print("Aborted; the existing project was left untouched.")
            raise SystemExit(1)
        project_path = os.path.join(base_path, name)

    # Suppress create_project's picker and next-steps block; quickstart owns both.
    initialize.create_project(types.SimpleNamespace(
        name=name, path=base_path, force=False, template=template, git_init=False),
        show_next_steps=False, pick_template=False)

    _build_config(project_path, template, domain, platform)
    diagnosis = doctor.diagnose(project_path)
    doctor.print_diagnosis(diagnosis)
    if diagnosis.ready and _offer_first_run(project_path):
        onboarding.print_what_next(project_path)
    else:
        onboarding.print_next_steps(project_path, configured=True)


def _offer_first_run(project_path: str) -> bool:
    """Offer to run the new project once (only called when doctor found no blockers); returns True if passed."""
    onboarding.blank_line()
    if not Confirm.ask("Run your first test now?", default=True):
        return False
    return _run_project(project_path)


def _run_project(project_path: str) -> bool:
    """Run the project, catching runner errors so closing guidance still prints on a failed first run."""
    try:
        return execute.run_project(project_path)
    except Exception as error:
        _console.print(f"The run stopped early: {error}")
        return False


def _suggest_free_name(base_path: str, name: str) -> str:
    """First ``name-N`` under ``base_path`` that nothing occupies yet."""
    suffix = 2
    while os.path.exists(os.path.join(base_path, f"{name}-{suffix}")):
        suffix += 1
    return f"{name}-{suffix}"


def _ask_domain() -> str:
    onboarding.blank_line()
    return Prompt.ask(
        "What do you want to automate?", choices=["mobile", "web", "desktop", "bluetooth", "mainframe"],
        default="mobile")


def _offer_engine_install(*tokens: str | None) -> None:
    """Offer to install engines for ``setup`` bundle or engine tokens; failures warn and continue."""
    wanted = [token for token in tokens if token]
    requests, invalid = resolve_engines(wanted)
    if invalid or not requests:
        return
    names = ", ".join(sorted({req.engine.name for req in requests}))
    onboarding.blank_line()
    if not Confirm.ask(f"Install {names} now?", default=True):
        _console.print(f"No problem — install later with:  "
                       f"optics setup --install {' '.join(wanted)}")
        return
    success, message = install_extras(requests)
    _console.print(message)
    if not success:
        _console.print(
            "\nCarrying on — your answers so far are kept, and the project is "
            "still created.")


def _choose_start(sample: str | None) -> str | None:
    """Confirm the platform's default sample in one prompt, falling back to the full list if declined."""
    if sample and sample in initialize.available_templates():
        onboarding.blank_line()
        if Confirm.ask(f"Start from the '{sample}' example, so you have a test "
                       "that runs straight away?", default=True):
            return sample
    return _choose_template()


def _choose_template() -> str | None:
    """Offer every packaged sample plus a blank start. Returns None for blank."""
    templates = initialize.available_templates()
    options = ["blank", *templates]
    onboarding.blank_line()
    _console.print("Pick a starting point:")
    for number, option in enumerate(options, start=1):
        label = ("An empty project" if option == "blank"
                 else f"The '{option}' sample project")
        _console.print(f"  {number}. {label}")
    choice = Prompt.ask(
        "Template number",
        choices=[str(i) for i in range(1, len(options) + 1)], default="1")
    index = int(choice) - 1
    return None if index == 0 else options[index]


def _phone_platform(config_path: str) -> str:
    """The ``platformName`` of the config's Appium driver, in lower case, else empty."""
    drivers = doctor._enabled_entries((load_project_yaml(config_path) or {}).get("driver_sources"))
    return str(doctor._caps(drivers.get("appium")).get("platformName", "")).lower()


def _hears(config_path: str) -> bool:
    """Whether the config has audio_sources: a sample with sound keeps its config unless the user says otherwise."""
    return "audio_sources" in (load_project_yaml(config_path) or {})


def _config_audio_extras(config_path: str) -> list[str]:
    """Audio setup extras required by a kept sample config.yaml."""
    data = load_project_yaml(config_path) or {}
    sources = doctor._enabled_entries(data.get("audio_sources"))
    host_caps = doctor._caps(sources.get("host_sound"))
    engines = [name for name in sources if name == "host_sound"]
    for way, section, default in (("input", "speech_to_text", "faster_whisper"), ("output", "text_to_speech", project_config._voice())):
        if "airhand" in sources or host_caps.get(way):
            engines += list(doctor._enabled_entries(data.get(section))) or [default]
    known = {engine.extra for engine in AUDIO_ENGINES.engines.values()}
    return list(dict.fromkeys(name for name in engines if name in known))


def _offer_missing_audio(extras: list[str]) -> None:
    missing = [req.engine.extra for req in resolve_engines(extras)[0] if not req.engine.installed()]
    if missing:
        _offer_engine_install(*missing)


def _build_config(project_path: str, template: str | None, domain: str, platform: str) -> None:
    """Run config Q&A constrained to ``domain``, confirming before overwriting a template's working ``config.yaml``."""
    config_path = os.path.join(project_path, "config.yaml")
    if template is not None and os.path.isfile(config_path):
        onboarding.blank_line()
        # A config of another driver than the platform chosen above would need an engine this run did not install.
        fits = project_config.enables_platform(config_path, platform)
        on_phone = domain == "mobile" and _phone_platform(config_path) == platform
        # A device or desktop sample pins one machine's app and server, so its
        # config almost always needs replacing; the browser sample runs as shipped,
        # and so does a phone's own, which opens the Settings app every phone has.
        if template in _CONFIGS_THE_EDITOR_CANNOT_WRITE or (fits and not Confirm.ask(
            f"'{template}' ships its own working config.yaml. Overwrite it "
            "with your own answers?", default=domain not in ("web", "mainframe") and not _hears(config_path) and not on_phone)):
            own_app = " To test your own app, change the app in it." if on_phone else ""
            _console.print(f"Keeping the template's config at {config_path}.{own_app}")
            _offer_missing_audio(_config_audio_extras(config_path))
            return
    answers = project_config.prompt_project_config(domain=domain, platform=platform)
    text = project_config.render_project_config(answers)
    written = project_config.write_project_config(project_path, text)
    _console.print(f"Wrote [bold]{written}[/bold]")
    if answers.get("ocr") and answers["ocr_engine"] not in installed_local_engines():
        _offer_engine_install(answers["ocr_engine"])
    _offer_missing_audio(project_config.audio_extras(answers))
