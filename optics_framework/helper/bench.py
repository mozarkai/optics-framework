"""``optics bench``: score a project's OCR engines on its own screens, labelled by the app's element tree."""
import json
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from rich.table import Table

from optics_framework.api.keywords import build_keywords
from optics_framework.common import screen_snapshot
from optics_framework.common.config_handler import Config, config_from, load_project_yaml, resolve_config_file
from optics_framework.common.error import Code, OpticsError, explain, plain
from optics_framework.common.factories import TextFactory
from optics_framework.common.logging_config import console_logs_to_stderr
from optics_framework.common.image_decode import decode_image
from optics_framework.common.models import ApiData, ElementData, ModuleData
from optics_framework.common.safe_fs import write_text
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.vision_bench import (
    OUTCOMES,
    EngineScore,
    LabelledScreen,
    load_screens,
    save_screen,
    score,
    screen_name,
    targets_from_rows,
)
from optics_framework.helper.abort import abort_with_panel
from optics_framework.helper.console import safe_console

Output = Literal["table", "json"]
SETTLE_POLL_S = 0.5
SETTLE_WAIT_S = 5.0
REPORT_FILE = "report.json"


def _project_config(folder: Path) -> Config:
    path = next((folder / name for name in ("config.yaml", "config.yml") if (folder / name).is_file()), None)
    if path is None:
        raise OpticsError(Code.E0501, message=f"No config.yaml in '{folder}'.")
    data = load_project_yaml(str(path)) or {}
    config = config_from(resolve_config_file(data, str(folder)))
    config.project_path = str(folder)
    return config


def _build(name: str, details: Any) -> tuple[Any, str]:
    """An engine and no error, or no engine and why it could not start."""
    try:
        return TextFactory.get_driver([{name: details.model_dump()}]).instances[0], ""
    except Exception as exc:  # noqa: BLE001 - an engine that cannot start must not stop the others from being scored
        return None, f"could not start: {plain(exc)}"


def _engines(config: Config) -> list[tuple[str, Any, str]]:
    """Each enabled text_detection entry of the project, built on its own so each is scored or fails apart."""
    entries = [(name, details) for item in config.text_detection for name, details in item.items() if details.enabled]
    if not entries:
        raise OpticsError(
            Code.E0501,
            message="No enabled text_detection engine in config.yaml, so there is nothing to score.",
            hint="Enable one or more OCR engines under text_detection, e.g. rapidocr (optics setup --install rapidocr).",
        )
    labels = [name if [n for n, _ in entries].count(name) == 1 else f"{name} ({i})" for i, (name, _) in enumerate(entries, 1)]
    return [(label, *_build(name, details)) for label, (name, details) in zip(labels, entries)]


def _score_all(engines: list[tuple[str, Any, str]], screens: list[LabelledScreen], strict: bool) -> list[EngineScore]:
    return [
        score(label, engine, screens, strict) if engine is not None else EngineScore(label, error=error)
        for label, engine, error in engines
    ]


def _settled_png(strategy_manager: Any) -> bytes:
    """A screenshot once two reads in a row agree, or the last read after ``SETTLE_WAIT_S``."""
    deadline = time.monotonic() + SETTLE_WAIT_S
    png = strategy_manager.capture_screenshot_bytes()
    while time.monotonic() < deadline:
        time.sleep(SETTLE_POLL_S)
        again = strategy_manager.capture_screenshot_bytes()
        if again == png:
            break
        png = again
    return png


def _target_name(target: str | None) -> str:
    """A screen's name from what was opened: a URL's host and last path part, never its query; an app id as is."""
    if not target:
        return "screen"
    parts = urlsplit(target)
    if not parts.scheme or len(parts.scheme) == 1:
        return target
    return Path(parts.path.rstrip("/")).name or parts.netloc or "screen"


def capture_screens(config: Config, opens: list[str]) -> list[LabelledScreen]:
    """Open each of ``opens`` (an app id or URL; with none, the app config.yaml names) and label what it shows.

    The session has no vision engines, so every label comes from the element tree, never from an engine under test.
    """
    session_config = config.model_copy(update={"text_detection": [], "image_detection": [], "llm_models": []})
    manager = SessionManager()
    session_id = manager.create_session(session_config, None, ModuleData(), ElementData(), ApiData())
    try:
        keywords = build_keywords(manager.sessions[session_id])
        if keywords.action_keyword is None or keywords.app_management is None:
            raise OpticsError(Code.E0501, message="No enabled driver in config.yaml's driver_sources.")
        screens, taken = [], {Path(REPORT_FILE).stem}
        for target in opens or [None]:
            keywords.app_management.launch_app(target)
            png = _settled_png(keywords.action_keyword.strategy_manager)
            frame = decode_image(png)
            rows = screen_snapshot.read_screen(keywords.action_keyword, png)
            if rows is None:
                raise OpticsError(
                    Code.E0202,
                    message=f"The element sources cannot list the elements of '{target or 'the app'}', so there are no labels.",
                    hint="Enable a page source in elements_sources, such as playwright_page_source or appium_page_source.",
                )
            targets, skipped = targets_from_rows(rows, frame.shape)
            name = screen_name(_target_name(target), taken)
            screens.append(LabelledScreen(name, frame, targets, skipped))
        return screens
    finally:
        manager.terminate_session(session_id)


def report(screens: list[LabelledScreen], scores: list[EngineScore]) -> dict[str, Any]:
    return {
        "screens": [{"name": s.name, "targets": len(s.targets), "skipped": s.skipped} for s in screens],
        "engines": [
            {**result.summary(), "lookups": [asdict(lookup) for lookup in result.lookups]} for result in scores
        ],
    }


def _problems(engine: dict[str, Any]) -> list[str]:
    """Why an engine stopped, and each text it missed or found in the wrong place."""
    lines = [f"{engine['engine']} stopped: {engine['error']}"] if engine["error"] else []
    for lookup in engine["lookups"]:
        if lookup["outcome"] != "found":
            where = f" at {tuple(lookup['at'])}" if lookup["at"] else ""
            lines.append(f"{engine['engine']}: {lookup['outcome']}{where}: \"{lookup['text']}\" on {lookup['screen']}")
    return lines


def _print_table(data: dict[str, Any], saved: Path | None) -> None:
    console = safe_console()
    targets = sum(screen["targets"] for screen in data["screens"])
    skipped = sum(screen["skipped"] for screen in data["screens"])
    console.print(f"{len(data['screens'])} screens, {targets} texts to find ({skipped} rows left out).")
    table = Table("Engine", *(o.capitalize() for o in OUTCOMES), "Read ms (median)", "Read ms (max)")
    for engine in data["engines"]:
        table.add_row(
            engine["engine"], *(str(engine[o]) for o in OUTCOMES),
            str(engine["read_ms_median"] or "-"), str(engine["read_ms_max"] or "-"),
        )
    console.print(table)
    for engine in data["engines"]:
        for line in _problems(engine):
            console.print(line, markup=False)
    if saved is not None:
        console.print(f"Screens and report saved in {saved}. Score them again with --screens {saved}", markup=False)


def _new_folder(root: Path) -> Path:
    """A folder for this run's screens under ``root``, named by the time, that no earlier run has."""
    stem = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder, n = root / stem, 2
    while folder.exists():
        folder, n = root / f"{stem}_{n}", n + 1
    folder.mkdir(parents=True)
    return folder


def _save(config: Config, project: Path, screens: list[LabelledScreen]) -> Path | None:
    """Save the screens for ``--screens``, unless config.yaml turns captures off."""
    if not config.save_captures:
        return None
    folder = _new_folder(Path(config.execution_output_path or project / "execution_output") / "bench")
    for screen in screens:
        save_screen(screen, folder)
    return folder


def _require_targets(screens: list[LabelledScreen]) -> None:
    if not any(screen.targets for screen in screens):
        raise OpticsError(
            Code.E0202,
            message="No screen has a text that its element tree places in a box of its own, so there is nothing to score.",
        )


def run_bench(folder: str | None, opens: list[str], screens_dir: str | None, output: Output) -> int:
    project = Path(folder or ".").resolve()
    console_logs_to_stderr()
    try:
        config = _project_config(project)
        engines = _engines(config)
        saved = None
        if screens_dir:
            screens = load_screens(Path(screens_dir))
        else:
            screens = capture_screens(config, opens)
            saved = _save(config, project, screens)
        _require_targets(screens)
        data = report(screens, _score_all(engines, screens, config.strict_element_match))
        if saved is not None:
            write_text(saved / REPORT_FILE, json.dumps(data, indent=2, ensure_ascii=False))
    except OpticsError as exc:
        why = explain(exc)
        abort_with_panel([why.summary, *([why.hint] if why.hint else [])], why.code)
    if output == "json":
        # ASCII escapes keep the line printable on any stdout, such as a cp1252 pipe on Windows.
        print(json.dumps(data))
    else:
        _print_table(data, saved)
    return 0
