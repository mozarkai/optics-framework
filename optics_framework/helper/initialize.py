import os
import json
import shutil
import subprocess # nosec
import pathlib
import posixpath
import sys

from optics_framework.helper.environment import shell_join
from optics_framework.helper.onboarding import blank_line, print_next_steps
from optics_framework.engines.vision_models.ocr_models import preferred_local_engine
from optics_framework.helper.project_config import ocr_entry, write_project_config


_SKIP_NAMES = {"__pycache__"}


def _is_junk(name: str) -> bool:
    """True for hidden files (e.g. .DS_Store) and build cruft."""
    return name.startswith(".") or name in _SKIP_NAMES


def _samples_dir() -> pathlib.Path:
    return pathlib.Path(__file__).parent.parent / "samples"


def available_templates() -> list[str]:
    """Sample project names in packaged ``samples/``, shared by ``--template`` help and shell completion."""
    samples = _samples_dir()
    if not samples.is_dir():
        return []
    return sorted(
        p.name for p in samples.iterdir()
        if p.is_dir() and not _is_junk(p.name)
    )


def _template_choices() -> list[tuple[str, str]]:
    """Ordered ``(display_name, folder_name)`` choices from ``samples/metadata.json`` (blank first, falling back to folder names)."""
    choices: list[tuple[str, str]] = [("(Blank project)", "")]
    metadata_path = _samples_dir() / "metadata.json"
    try:
        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata = json.load(f)
        for sample in metadata.get("samples", []):
            display = sample.get("displayName")
            folder = sample.get("folderName")
            if display and folder:
                choices.append((display, folder))
    except (OSError, json.JSONDecodeError):
        for folder in available_templates():
            choices.append((folder, folder))
    return choices


def _pick_template() -> str | None:
    """Prompt interactively for a template; returns folder name, ``""`` for blank, or ``None`` if cancelled."""
    choices = _template_choices()
    blank_line()
    print("Choose a starting template:")
    for idx, (display, _) in enumerate(choices, start=1):
        print(f"  {idx}. {display}")
    while True:
        raw = input(f"Select [1-{len(choices)}] (blank to cancel): ").strip()
        if not raw:
            return None
        try:
            idx = int(raw)
        except ValueError:
            blank_line()
            print("Please enter a number.")
            continue
        if 1 <= idx <= len(choices):
            return choices[idx - 1][1]
        blank_line()
        print(f"Enter a number between 1 and {len(choices)}.")


_STARTER_CONFIG = """\
# Optics Framework project configuration.
#
# Getting started:
#   1. Enable ONE driver under driver_sources (set enabled: true) and fill in its
#      capabilities/url.
#   2. Enable the matching elements_sources for that driver.
#   3. Install the driver's packages, e.g.  optics setup --install appium
#
# Full reference: https://optics-framework.org/docs/reference/config?ref=config

driver_sources:
  # Native Android/iOS via Appium. Needs a running Appium server and a connected
  # device/emulator.  Install:  optics setup --install appium
  - appium:
      enabled: false
      url: "http://localhost:4723"
      capabilities:
        appPackage: com.example.app
        appActivity: com.example.app.MainActivity
        automationName: UiAutomator2
        deviceName: emulator-5554
        platformName: Android
      # A desktop app (Mac, Linux, Windows) uses appium-xa11y-driver instead:
      #   capabilities:
      #     platformName: Mac
      #     automationName: Xa11y
      #     app: com.apple.TextEdit
      # or start from the desktop sample:  optics init <name> --template mac_local
  # Web via a Selenium/WebDriver server.  Install:  optics setup --install selenium
  - selenium:
      enabled: false
      url: "http://localhost:4444/wd/hub"
      capabilities: {{}}
  # Web via Playwright (no external server).  Install:  optics setup --install playwright
  - playwright:
      enabled: false
      capabilities:
        browser: chromium
        headless: false
  # Your own signed-in Chrome, Brave or Edge through the Optics Chrome Bridge.  Setup:  optics chrome setup
  - chrome:
      enabled: false
      capabilities: {{}}
  # IBM z/OS TN3270E mainframe terminal.  Install:  optics setup --install tn3270
  - tn3270:
      enabled: false
      url: "tn3270://127.0.0.1:3270"
      capabilities:
        model: IBM-3278-2-E
        codepage: cp037

elements_sources:
  # Appium locators / page source / web pages / screenshots:
  - appium_find_element:
      enabled: false
  - appium_page_source:
      enabled: false
  - appium_web:
      enabled: false
  - appium_screenshot:
      enabled: false
  # Selenium locators / page source / screenshots:
  - selenium_find_element:
      enabled: false
  - selenium_page_source:
      enabled: false
  - selenium_screenshot:
      enabled: false
  # Playwright locators / page source / screenshots:
  - playwright_find_element:
      enabled: false
  - playwright_page_source:
      enabled: false
  - playwright_screenshot:
      enabled: false
  # Your own browser through the Optics Chrome Bridge (locators, page source, screenshots):
  - chrome_screen:
      enabled: false
  # Mainframe 3270 terminal screen (XML, fields, PF keys, CRT capture):
  - tn3270_screen:
      enabled: false

# Optional vision fallbacks: locate elements by on-screen text (OCR) or image.
text_detection:
{ocr_entry}
      enabled: false
image_detection:
  - templatematch:
      enabled: false

log_level: INFO
json_log: true
file_log: true
"""


def resolve_parent_dotdot(project_path: str) -> str:
    """``project_path`` with its parent folder resolved as the OS does when it holds a ``..``, else unchanged.

    ``os.makedirs("a/../a")`` fails on its ``..`` once ``a`` is gone, so a ``--force`` removal would
    delete the folder and then crash. Only the parent is resolved: the folder itself keeps the name written.
    """
    if ".." not in pathlib.PurePath(project_path).parts:
        return project_path
    target = pathlib.Path(project_path)
    return str(target.parent.resolve() / target.name)


def _last_part(path: str) -> str:
    """The last part of ``path`` as written, so a trailing ``..`` or ``.`` is seen (``os.path.basename`` drops both
    on a path with a trailing separator, and ``Path.name`` drops a bare ``.`` everywhere). Normalises ``\\`` to
    ``/`` first, so a Windows-style path is read the same on every host OS, then reads the last part with
    ``os.path.basename`` under ``posixpath`` rules (stable across hosts, unlike ``os.path`` itself)."""
    return posixpath.basename(path.rstrip("/\\").replace("\\", "/"))


def _contains_cwd(project_path: str) -> bool:
    """True if ``project_path`` is cwd or an ancestor of it, failing closed on unreadable paths.

    Checks both lexical containment and ``os.path.samestat`` so case-insensitive filesystems cannot bypass ``--force``.
    """
    try:
        cwd = pathlib.Path.cwd().resolve()
        target = pathlib.Path(project_path).resolve()
        if cwd.is_relative_to(target):
            return True
        target_stat = target.stat()
        return any(os.path.samestat(target_stat, ancestor.stat()) for ancestor in (cwd, *cwd.parents))
    except OSError:
        return True


def _check_and_prepare_directory(project_path: str, force: bool) -> None:
    """Prepare ``project_path``; raises ``ValueError`` if it exists without ``force`` or ``force`` would delete cwd."""
    if os.path.exists(project_path):
        if force:
            if _contains_cwd(project_path):
                raise ValueError(
                    f"--force cannot delete '{project_path}': it is the current folder or contains it,"
                    " or Optics could not check that, so the files there could be lost. Run `optics init` from the folder that should"
                    " hold the project, and pass a new project name.")
            if _last_part(project_path) in (".", ".."):
                raise ValueError(
                    f"--force cannot remove '{project_path}': a project name must not end in '.' or '..',"
                    " because that names a folder above the project and removes what is in it.")
            shutil.rmtree(project_path)
            print(
                f"Existing project folder removed due to --force: {project_path}")
        else:
            raise ValueError(
                f"Project '{project_path}' already exists."
                " Use --force to delete it and recreate the project.")
    os.makedirs(project_path)
    print(f"Created project directory: {project_path}")


def _scaffold_project(project_path: str) -> None:
    """Create a blank project skeleton with a commented starter ``config.yaml``."""
    files = {
        os.path.join("test_cases", "test_cases.csv"): "test_case,test_step\n",
        os.path.join("modules", "modules.csv"): "module_name,module_step,param_1,param_2,param_3\n",
        os.path.join("test_data", "elements.csv"): "Element_Name,Element_ID\n",
    }
    for rel_path, content in files.items():
        file_path = os.path.join(project_path, rel_path)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)

    write_project_config(project_path, _STARTER_CONFIG.format(ocr_entry=ocr_entry(preferred_local_engine())))
    print("Created starter project (test_cases/, modules/, test_data/, config.yaml).")


def _copy_template(project_path: str, template: str) -> bool:
    template_path = _samples_dir() / template
    if not os.path.exists(template_path):
        available = available_templates()
        print(f"Template '{template}' not found. Available templates: {', '.join(available)}")
        return False

    for item in os.listdir(template_path):
        if _is_junk(item):
            continue
        if item == "config.yaml":
            write_project_config(project_path, (template_path / item).read_text(encoding="utf-8"))
            continue
        src_item = os.path.join(template_path, item)
        dest_item = os.path.join(project_path, item)
        if os.path.isdir(src_item):
            shutil.copytree(
                src_item, dest_item,
                ignore=shutil.ignore_patterns(*_SKIP_NAMES, ".*"),
            )
        else:
            shutil.copy2(src_item, dest_item)
    print(f"Copied template '{template}' into the project.")
    return True


def _resolve_template(args, pick_template: bool) -> tuple[str | None, bool]:
    """Resolve ``(template, cancelled)`` before touching disk; raises ``ValueError`` on unknown ``--template``."""
    template = args.template
    if not template and pick_template and sys.stdin.isatty():
        picked = _pick_template()
        if picked is None:
            return None, True
        template = picked or None
    if template and template not in available_templates():
        raise ValueError(
            f"Template '{template}' not found. "
            f"Available templates: {', '.join(available_templates())}")
    return template, False


def _init_git_repo(project_path: str, enabled: bool) -> None:
    if not enabled:
        return
    try:
        git_path = shutil.which("git")
        if git_path:
            subprocess.run([git_path, "init"], cwd=project_path,  # nosec B603
                           check=True, shell=False)
    except FileNotFoundError:
        print("Error: Git not found!")
    except subprocess.CalledProcessError as e:
        print(f"Error initializing git repository: {e}")


def create_project(args, *, show_next_steps: bool = True,
                   pick_template: bool = True):
    """Create a new Optics project from a template or blank scaffold, resolving template choice before touching disk.

    Pass ``pick_template=False`` / ``show_next_steps=False`` from embedded wizards (e.g. ``quickstart``) that handle those themselves.
    """
    project_name = args.name
    base_path = args.path if args.path else os.getcwd()
    project_path = resolve_parent_dotdot(os.path.join(base_path, project_name))

    template, cancelled = _resolve_template(args, pick_template)
    if cancelled:
        print("Cancelled; no project created.")
        return

    _check_and_prepare_directory(project_path, args.force)

    if template:
        if not _copy_template(project_path, template):
            return
    else:
        _scaffold_project(project_path)

    _init_git_repo(project_path, args.git_init)

    print(f"\nProject ready at: {project_path}")
    if show_next_steps:
        print_next_steps(project_path, configured=bool(template))
        if not template:
            print("Test steps go in test_cases/test_cases.csv — run `optics list` "
                  "to see every available step.")
            _print_samples(project_name, args.path)


def _print_samples(name: str, path: str | None) -> None:
    where = shell_join([name, "--path", path] if path else [name])
    print(f"\nOr replace it with a sample: optics init {where} --force --template <sample>")
    for display, folder in _template_choices()[1:]:
        print(f"  {folder:<16} {display}")
