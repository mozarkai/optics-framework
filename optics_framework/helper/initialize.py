import os
import json
import shutil
import subprocess # nosec
import pathlib
import sys

from optics_framework.helper.environment import shell_join
from optics_framework.helper.onboarding import blank_line, print_next_steps
from optics_framework.engines.vision_models.ocr_models import preferred_local_engine
from optics_framework.helper.project_config import ocr_entry, write_project_config


# Files/directories that must never be copied out of a sample template.
_SKIP_NAMES = {"__pycache__"}


def _is_junk(name: str) -> bool:
    """True for hidden files (e.g. .DS_Store) and build cruft."""
    return name.startswith(".") or name in _SKIP_NAMES


def _samples_dir() -> pathlib.Path:
    return pathlib.Path(__file__).parent.parent / "samples"


def available_templates() -> list[str]:
    """Sample project names shippable via ``optics init --template``, discovered
    from the packaged ``samples/`` directory. Single source of truth for the
    ``--template`` help text and the shell-completion candidate lists."""
    samples = _samples_dir()
    if not samples.is_dir():
        return []
    return sorted(
        p.name for p in samples.iterdir()
        if p.is_dir() and not _is_junk(p.name)
    )


def _template_choices() -> list[tuple[str, str]]:
    """Ordered ``(display_name, folder_name)`` choices for the interactive picker.

    Built from ``samples/metadata.json`` (the ``displayName`` field) so the
    picker shows friendly names ("Android TV") while still mapping back to the
    underlying sample folder ("android_tv"). A "Blank project" sentinel is prepended
    so a user can opt out of a template interactively. Falls back to folder names
    if the metadata file is missing or malformed."""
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
        # Metadata missing/corrupt: fall back to bare folder names.
        for folder in available_templates():
            choices.append((folder, folder))
    return choices


def _pick_template() -> str | None:
    """Prompt the user to choose a template interactively.

    Returns the chosen ``folderName`` (or ``""`` for Blank) on a clean pick,
    or ``None`` if the user backs out. Only called when stdin is a TTY."""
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


# A commented starter config for `optics init` without a template. It mirrors the
# framework defaults (every source present but disabled) and tells the user how to
# turn one on. Enable exactly one driver and at least one matching elements_source.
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


def resolve_dotdot(project_path: str) -> str:
    """``project_path`` with its parent folder resolved as the OS does when it holds a ``..``, else unchanged.

    ``os.makedirs("a/../a")`` fails on its ``..`` once ``a`` is gone, so a ``--force`` removal would
    delete the folder and then crash. Only the parent is resolved: the folder itself keeps the name written.
    """
    if ".." not in pathlib.PurePath(project_path).parts:
        return project_path
    target = pathlib.Path(project_path)
    return str(target.parent.resolve() / target.name)


def _last_part(path: str) -> str:
    """The last part of ``path`` as written, so a trailing ``..`` or ``.`` is seen (``Path.name`` drops ``.``)."""
    return path.rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1]


def _contains_cwd(project_path: str) -> bool:
    """Return True if ``project_path`` is the current directory or an ancestor of it, or if that cannot be checked.

    Checks both lexical containment and inode identity (``os.path.samestat``) so
    case-insensitive filesystems (macOS APFS, Windows NTFS) cannot bypass the guard
    with a differently cased path. When the current directory or a path cannot be read,
    it counts as containing the current directory, so ``--force`` never deletes a folder
    it could not check.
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
    """Check if project directory exists and prepare it based on force flag.

    Raises ``ValueError`` when the path exists and ``force`` is False, or when
    ``force`` would delete the current folder, so the CLI maps it to a non-zero
    exit instead of silently skipping creation."""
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
    """Create an empty-but-runnable project skeleton (subdir layout matching the
    samples) plus a commented starter config."""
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
    """Copy a sample template into the project. Returns True on success."""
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
    """Resolve the template name (or ``None`` for a blank project) before any
    directory is created.

    Returns ``(template, cancelled)``: ``cancelled`` is True when the user backed
    out of the interactive picker, so the caller creates nothing. Raises
    ``ValueError`` for an unknown ``--template`` — again before anything is
    written to disk.
    """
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
    """Best-effort ``git init`` inside the new project when requested."""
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
    """
    Creates a new project structure for the Optics Framework.

    When no ``template`` was passed, stdin is a TTY and ``pick_template`` is
    True, an interactive picker built from ``samples/metadata.json`` offers the
    available samples plus a blank start. The template is resolved before any
    directory is touched, so backing out of the picker leaves no empty project
    folder behind.

    Parameters
    ----------
    args : argparse.Namespace
        The command-line arguments containing:
        - name (str): The name of the project (required).
        - path (str, optional): The directory where the project should be created.
        - force (bool, optional): If True, overrides an existing project directory.
        - template (str, optional): Name of a template to copy from `optics_framework/samples/`.
        - git_init (bool, optional): If True, initializes a Git repository in the project.
    show_next_steps : bool, keyword-only
        Print the "Next steps" guidance block at the end. Callers that print
        their own next steps afterwards (e.g. ``quickstart``) pass False to
        avoid duplicate — and for blank projects contradictory — advice.
    pick_template : bool, keyword-only
        Allow the interactive template picker to run when no template was
        given. Embedded callers (e.g. ``quickstart``, which asks its own
        template question first) pass False so ``template=None`` deterministically
        means "blank project" instead of re-prompting whenever stdin happens
        to be a TTY.

    Returns
    -------
    None

    Raises
    ------
    ValueError
        If the project directory already exists without ``force``, or the
        requested template is unknown. Neither case creates anything.
    """
    project_name = args.name
    base_path = args.path if args.path else os.getcwd()
    project_path = resolve_dotdot(os.path.join(base_path, project_name))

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
    # `configured=True` when a template was copied (a ready-to-tune config.yaml
    # exists); the scaffolded blank project still has the commented starter so
    # the user has work to do before running.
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
