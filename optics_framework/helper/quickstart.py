"""``optics quickstart`` — the guided golden path for beginners.

One command walks a newcomer from "nothing installed" to a runnable project:
welcome → pick a domain → install the right engine → scaffold the project →
answer a short config Q&A → doctor verifies everything → next steps.

The wizard offers to run the new project once, but only after doctor reports
nothing blocking and only behind a yes/no — the first execution stays an
intentional, visible act, it just no longer has to be typed out by hand.
``dry_run`` is never invoked; it stays a printed next move.
"""
import argparse
import os
import re
import sys
import types
from dataclasses import dataclass
from pathlib import Path

import yaml
from rich.console import Console
from rich.prompt import Confirm, Prompt

from optics_framework.common import safe_fs
from optics_framework.common.config_handler import load_project_yaml
from optics_framework.engines.vision_models import ocr_models
from optics_framework.helper import (doctor, execute, initialize, onboarding,
                                     project_config)
from optics_framework.helper.setup import install_extras, resolve_engines

_console = Console()

_DEFAULT_NAME = "my-optics-project"
_BLANK_TEMPLATE = "blank"

# Playwright needs only a browser, so a web user reaches a passing test with no
# hardware at all.
_DOMAIN_SAMPLE = {"mobile": "android", "web": "browser", "desktop": "mac_local", "bluetooth": "ble_camera"}
_PLATFORM_SAMPLE = {**_DOMAIN_SAMPLE, "android": "android", "ios": "ios", "web-playwright": "browser", "web-selenium": "browser"}

# The engine a domain or platform installs, when it is not itself a `setup` bundle.
_INSTALL_TOKEN = {"desktop": "appium", "web-playwright": "playwright", "web-selenium": "selenium"}

# Each accepted --platform value maps to (domain, explicit_config_platform).
_PLATFORM_TARGETS: dict[str, tuple[str, str | None]] = {
    "mobile": ("mobile", None),
    "android": ("mobile", "android"),
    "ios": ("mobile", "ios"),
    "web": ("web", None),
    "web-playwright": ("web", "web-playwright"),
    "web-selenium": ("web", "web-selenium"),
    "desktop": ("desktop", "desktop"),
    "bluetooth": ("bluetooth", "bluetooth"),
}
PLATFORM_CHOICES = tuple(_PLATFORM_TARGETS)

_TEMPLATE_DOMAINS = {
    "android": "mobile",
    "ios": "mobile",
    "android_tv": "mobile",
    "lg_tv": "mobile",
    "samsung_tv": "mobile",
    "mobile_web": "mobile",
    "browser": "web",
    "browser_profile": "web",
    "electron": "web",
    "ble_camera": "bluetooth",
    "ble_usb": "bluetooth",
    "mac_local": "desktop",
    "mac_cloud": "desktop",
    "windows_cloud": "desktop",
}

_TEMPLATE_PLATFORMS = {
    "ios": "ios",
    "android": "android",
    "mobile_web": "android",
    "android_tv": "android",
    "lg_tv": "webos",
    "samsung_tv": "tizen",
    "browser": "web-playwright",
    "browser_profile": "web-playwright",
    "electron": "web-playwright",
    "ble_camera": "bluetooth",
    "ble_usb": "bluetooth",
    "mac_local": "desktop",
    "mac_cloud": "desktop",
    "windows_cloud": "desktop",
}

# The config editor cannot write TV or mobile-browser capabilities (webOS/Tizen, browserName: Chrome).
_CONFIGS_THE_EDITOR_CANNOT_WRITE = {"lg_tv", "samsung_tv", "mobile_web"}
# Only the generic browser sample can switch from its shipped Playwright config to Selenium.
_SELENIUM_COMPATIBLE_TEMPLATES = {"browser"}


@dataclass(frozen=True)
class QuickstartOptions:
    """CLI options for ``optics quickstart``; defaults preserve the interactive wizard."""

    yes: bool = False
    platform: str | None = None
    template: str | None = None
    name: str | None = None
    path: str | None = None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "QuickstartOptions":
        return cls(
            yes=bool(getattr(args, "yes", False)),
            platform=getattr(args, "platform", None),
            template=getattr(args, "template", None),
            name=getattr(args, "name", None),
            path=getattr(args, "path", None),
        )


def add_quickstart_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI flags for ``optics quickstart``."""
    templates = ", ".join([_BLANK_TEMPLATE, *initialize.available_templates()])
    parser.add_argument(
        "-y", "--yes", action="store_true",
        help="Accept defaults for every prompt and run without interactive input",
    )
    parser.add_argument(
        "--platform", choices=PLATFORM_CHOICES, default=None,
        help="Target domain or platform (skips the platform prompt)",
    )
    parser.add_argument(
        "--template", default=None,
        help=f"Starting project template ({templates})",
    )
    parser.add_argument(
        "--name", default=None,
        help=f"Project name (default with --yes: {_DEFAULT_NAME})",
    )
    parser.add_argument(
        "--path", default=None,
        help="Directory where the project will be created (default with --yes: current directory)",
    )


def _check_existing_project(options: QuickstartOptions) -> None:
    if not options.yes:
        return
    name = (options.name or _DEFAULT_NAME).strip()
    project_path = os.path.join(options.path or os.getcwd(), name)
    if os.path.exists(project_path):
        raise ValueError(
            f"Project '{project_path}' already exists. "
            "Choose a different --name or remove the existing folder."
        )


def _template_conflict(template: str | None, domain: str, specific_platform: str | None) -> str | None:
    """The template's target when it conflicts with ``domain`` or ``specific_platform``, else None."""
    if template is None:
        return None
    template_domain = _TEMPLATE_DOMAINS.get(template)
    if template_domain is not None and template_domain != domain:
        return template_domain
    template_platform = _TEMPLATE_PLATFORMS.get(template)
    if specific_platform and template_platform and template_platform != specific_platform:
        if specific_platform == "web-selenium" and template in _SELENIUM_COMPATIBLE_TEMPLATES:
            return None
        return template_platform
    return None


def _inferred_platform(template: str | None) -> str | None:
    candidate = _TEMPLATE_PLATFORMS.get(template) if template else None
    return candidate if candidate in _PLATFORM_TARGETS else None


def _align_template_domain(
    domain: str | None,
    specific_platform: str | None,
    resolved_template: str | None,
    options: QuickstartOptions,
) -> tuple[str | None, str | None]:
    template_domain = _TEMPLATE_DOMAINS.get(resolved_template) if resolved_template else None
    if template_domain is None:
        return domain, specific_platform
    if domain is None:
        return template_domain, _inferred_platform(resolved_template)
    conflict = _template_conflict(resolved_template, domain, specific_platform)
    if options.yes and conflict is not None:
        raise ValueError(
            f"Template '{resolved_template}' targets '{conflict}', "
            f"which does not match --platform '{options.platform}'."
        )
    if template_domain == domain and specific_platform is None:
        return domain, _inferred_platform(resolved_template)
    return domain, specific_platform


def _validate_options(options: QuickstartOptions) -> tuple[str | None, str | None, str | None]:
    """Validate explicit flags before installing anything or writing files.

    Returns ``(domain, specific_platform, resolved_template)`` where ``domain``
    and ``resolved_template`` may still be ``None`` when left to interactive prompts.
    """
    if options.name is not None and not options.name.strip():
        raise ValueError("Project name cannot be empty.")
    if options.platform is not None and options.platform not in _PLATFORM_TARGETS:
        choices = ", ".join(PLATFORM_CHOICES)
        raise ValueError(f"Unknown platform '{options.platform}'. Choose one of: {choices}.")

    resolved_template = _validate_template(options.template)
    domain, specific_platform = _PLATFORM_TARGETS[options.platform] if options.platform else (None, None)
    domain, specific_platform = _align_template_domain(domain, specific_platform, resolved_template, options)
    _check_existing_project(options)
    return domain, specific_platform, resolved_template


def _validate_template(template: str | None) -> str | None:
    if template is None:
        return None
    if template == _BLANK_TEMPLATE:
        return None
    available = initialize.available_templates()
    if template not in available:
        choices = ", ".join([_BLANK_TEMPLATE, *available])
        raise ValueError(f"Template '{template}' not found. Available templates: {choices}.")
    return template


def run_quickstart(options: QuickstartOptions | None = None) -> None:
    """Run the full guided journey end to end, or non-interactively with ``options``."""
    opts = options or QuickstartOptions()
    domain, specific_platform, resolved_template = _validate_options(opts)

    onboarding.welcome(first_run=onboarding.is_first_run())
    if domain is None:
        domain = "mobile" if opts.yes else _ask_domain()

    if opts.template is not None and not opts.yes:
        resolved_template = _confirm_template_conflict(resolved_template, domain, specific_platform)

    _offer_engine_install(_install_token(domain, specific_platform), yes=opts.yes)
    template = _resolve_template_choice(domain, specific_platform, resolved_template, opts)
    name, base_path, project_path = _resolve_project_location(opts)

    # The wizard resolved its template question above and prints its own next
    # steps below (configured=True — it just wrote the user's answers into
    # config.yaml), so suppress create_project's picker and guidance block:
    # pick_template=False makes template=None deterministically mean "blank"
    # instead of re-prompting on a TTY, and show_next_steps=False avoids a
    # duplicate — for blank projects contradictory — advice block.
    initialize.create_project(types.SimpleNamespace(
        name=name, path=base_path, force=False, template=template, git_init=False),
        show_next_steps=False, pick_template=False)

    _build_config(project_path, template, domain, platform=specific_platform, yes=opts.yes)
    diagnosis = doctor.diagnose(project_path)
    doctor.print_diagnosis(diagnosis)
    if diagnosis.ready and _offer_first_run(project_path, yes=opts.yes):
        onboarding.print_what_next(project_path)
    else:
        onboarding.print_next_steps(project_path, configured=True)


def _install_token(domain: str, platform: str | None) -> str:
    if platform in _INSTALL_TOKEN:
        return _INSTALL_TOKEN[platform]
    return _INSTALL_TOKEN.get(domain, domain)


def _confirm_template_conflict(
    template: str | None,
    domain: str,
    platform: str | None,
) -> str | None:
    chosen = platform or domain
    while (conflict := _template_conflict(template, domain, platform)) is not None:
        onboarding.blank_line()
        if Confirm.ask(
            f"The '{template}' sample targets {conflict}, but you chose "
            f"{chosen}. Use it anyway?", default=False):
            break
        template = _choose_template()
    return template


def _default_sample(domain: str, platform: str | None) -> str | None:
    """Default sample for ``platform``/``domain`` when it is runnable on this host."""
    sample = _PLATFORM_SAMPLE.get(platform or domain)
    if sample == "mac_local" and sys.platform != "darwin":
        return None
    return sample


def _resolve_template_choice(
    domain: str,
    platform: str | None,
    validated_template: str | None,
    options: QuickstartOptions,
) -> str | None:
    if options.template is not None:
        return validated_template
    if options.yes:
        sample = _default_sample(domain, platform)
        return sample if sample and sample in initialize.available_templates() else None
    return _confirm_template_conflict(_choose_start(domain, platform=platform), domain, platform)


def _resolve_project_location(options: QuickstartOptions) -> tuple[str, str, str]:
    if options.name is not None:
        name = options.name.strip()
    elif options.yes:
        name = _DEFAULT_NAME
    else:
        onboarding.blank_line()
        name = Prompt.ask("Project name", default=_DEFAULT_NAME).strip() or _DEFAULT_NAME

    if options.path is not None:
        base_path = options.path
    elif options.yes:
        base_path = os.getcwd()
    else:
        onboarding.blank_line()
        base_path = Prompt.ask("Where should the project live?", default=os.getcwd())

    project_path = os.path.join(base_path, name)
    if options.yes:
        return name, base_path, project_path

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
    return name, base_path, project_path


def _offer_first_run(project_path: str, *, yes: bool = False) -> bool:
    """Offer to run the new project once; True when the run passed.

    Only reached when doctor found nothing blocking, so the wizard never
    invites a run it already knows will fail."""
    if not yes:
        onboarding.blank_line()
        if not Confirm.ask("Run your first test now?", default=True):
            return False
    return _run_project(project_path)


def _run_project(project_path: str) -> bool:
    """Run the project, surviving a run that goes wrong.

    A device dropping mid-test raises out of the runner, which would take the
    wizard's closing guidance down with it — and a failed first run is when a
    newcomer most needs to be told what to do next."""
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
        "What do you want to automate?", choices=["mobile", "web", "desktop", "bluetooth"],
        default="mobile")


def _offer_engine_install(token: str, *, yes: bool = False) -> None:
    """Offer to pip-install the engines the chosen domain (or one engine name) needs.

    The domain doubles as a ``setup`` bundle token ("mobile"/"web"), so engine
    resolution keeps a single source of truth in setup.py's bundles — this
    module never re-lists engines. A desktop needs only the Appium engine.

    A failed install never aborts the wizard. ``install_extras`` already
    explains an environment that refuses the install and names the command that
    would work there, so this only adds that the wizard is carrying on."""
    resolved_token = _INSTALL_TOKEN.get(token, token)
    requests, invalid = resolve_engines([resolved_token])
    if invalid or not requests:  # defensive: the domain is a fixed bundle token
        return
    names = ", ".join(sorted({req.engine.name for req in requests}))
    if not yes:
        onboarding.blank_line()
        if not Confirm.ask(f"Install {names} now?", default=True):
            _console.print(f"No problem — install later with:  "
                           f"optics setup --install {resolved_token}")
            return
    success, message = install_extras(requests)
    _console.print(message)
    if not success:
        _console.print(
            "\nCarrying on — your answers so far are kept, and the project is "
            "still created.")


def _choose_start(domain: str, *, platform: str | None = None) -> str | None:
    """Sample to start from, or None for a blank project.

    Offering the domain's own sample as a yes/no keeps the common path to one
    keystroke; the full list is shown only to whoever declines it."""
    sample = _default_sample(domain, platform)
    if sample and sample in initialize.available_templates():
        onboarding.blank_line()
        if Confirm.ask(f"Start from the '{sample}' example, so you have a test "
                       "that runs straight away?", default=True):
            return sample
    return _choose_template()


def _choose_template() -> str | None:
    """Offer every packaged sample plus a blank start. Returns None for blank."""
    templates = initialize.available_templates()
    options = [_BLANK_TEMPLATE, *templates]
    onboarding.blank_line()
    _console.print("Pick a starting point:")
    for number, option in enumerate(options, start=1):
        label = ("An empty project" if option == _BLANK_TEMPLATE
                 else f"The '{option}' sample project")
        _console.print(f"  {number}. {label}")
    choice = Prompt.ask(
        "Template number",
        choices=[str(i) for i in range(1, len(options) + 1)], default="1")
    index = int(choice) - 1
    return None if index == 0 else options[index]


def _should_keep_template_config(
    template: str | None,
    config_path: str,
    domain: str,
    *,
    platform: str | None = None,
    yes: bool = False,
) -> bool:
    if template is None or not os.path.isfile(config_path):
        return False
    if template in _CONFIGS_THE_EDITOR_CANNOT_WRITE:
        return True
    # Under --yes no custom answers are typed, so keep the sample's working config
    # unless the user explicitly asked for Selenium over the Playwright browser sample.
    if yes:
        return not (platform == "web-selenium" and template in _SELENIUM_COMPATIBLE_TEMPLATES)
    # Interactively, a device or desktop sample pins one machine's app and server, so
    # default to overwriting with the user's own answers; the browser sample runs as shipped.
    overwrite_default = domain != "web" or (platform == "web-selenium" and template in _SELENIUM_COMPATIBLE_TEMPLATES)
    onboarding.blank_line()
    return not Confirm.ask(
        f"'{template}' ships its own working config.yaml. Overwrite it "
        "with your own answers?", default=overwrite_default)


def _enabled_text_engines(config: dict) -> list[str]:
    entries = config.get("text_detection")
    if not isinstance(entries, list):
        return []
    return [
        name
        for entry in entries
        if isinstance(entry, dict)
        for name, cfg in entry.items()
        if isinstance(cfg, dict) and cfg.get("enabled") is True
    ]


def _engine_runs_here(engine_name: str) -> bool:
    requests, invalid = resolve_engines([engine_name])
    if invalid or not requests:
        return True
    return all(req.engine.runs_here() for req in requests)


def _ensure_kept_config_ocr(config_path: str, *, yes: bool) -> None:
    """Ensure any enabled OCR engine in a kept template config works on this OS."""
    try:
        config = load_project_yaml(config_path)
    except (OSError, yaml.YAMLError):
        return
    if not isinstance(config, dict):
        return
    enabled = _enabled_text_engines(config)
    if not enabled:
        return

    installed = set(ocr_models.installed_local_engines())
    text = Path(config_path).read_text(encoding="utf-8")
    updated_text = text
    engines_to_ensure: list[str] = []
    for name in enabled:
        if _engine_runs_here(name):
            engines_to_ensure.append(name)
            continue
        replacement = ocr_models.preferred_local_engine()
        updated_text = re.sub(
            rf"^(\s*-\s*){re.escape(name)}(\s*:)",
            rf"\1{replacement}\2",
            updated_text,
            count=1,
            flags=re.MULTILINE,
        )
        engines_to_ensure.append(replacement)

    if updated_text != text:
        safe_fs.write_text(config_path, updated_text)

    for engine in dict.fromkeys(engines_to_ensure):
        if engine not in installed:
            _offer_engine_install(engine, yes=yes)


def _build_config(
    project_path: str,
    template: str | None,
    domain: str,
    *,
    platform: str | None = None,
    yes: bool = False,
) -> None:
    """Q&A-render-write the project's config.yaml.

    The wizard's already-chosen ``domain`` constrains the platform question —
    a mobile user must not be able to pick web-selenium and end up with an
    engine they never installed.

    write_project_config overwrites unconditionally, so the wizard owns the
    confirm-before-overwrite: a sample template ships a curated, runnable
    config and must not lose it to a silent regeneration."""
    config_path = os.path.join(project_path, "config.yaml")
    if _should_keep_template_config(template, config_path, domain, platform=platform, yes=yes):
        _console.print(f"Keeping the template's config at {config_path}.")
        _ensure_kept_config_ocr(config_path, yes=yes)
        return
    answers = (
        project_config.default_project_config(domain=domain, platform=platform)
        if yes
        else project_config.prompt_project_config(domain=domain, platform=platform)
    )
    text = project_config.render_project_config(answers)
    written = project_config.write_project_config(project_path, text)
    _console.print(f"Wrote [bold]{written}[/bold]")
    if answers.get("ocr") and answers["ocr_engine"] not in ocr_models.installed_local_engines():
        _offer_engine_install(answers["ocr_engine"], yes=yes)
