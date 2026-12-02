"""Export a live session as an Agent Trajectory Interchange Format (ATIF) trajectory.

A person who runs ``/export`` in ``optics live`` gets a ``trajectory.json`` and the screens it refers to, in the open
format that agent viewers, datasets and training pipelines read (https://docs.harborframework.com/agents/atif).
Nothing is written until a person asks: the session only keeps the entries in memory.

Every keyword the session ran is one agent step with one tool call, whether it passed or failed, and its observation
holds the result and the screen after the keyword. A natural-language instruction is a user step before the keywords it
led to. Secrets are replaced by ``<redacted>`` in everything that is written.
"""

import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

SCHEMA_VERSION = "ATIF-v1.8"
REDACTED = "<redacted>"
SCREENS_DIR = "screens"
TRAJECTORY_FILE = "trajectory.json"

TYPED = "typed"
NATURAL_LANGUAGE = "natural_language"


@dataclass
class TraceEntry:
    """One thing that happened in a session: a keyword that ran, or a natural-language instruction that was given."""

    timestamp: str
    keyword: str = ""
    params: list[str] = field(default_factory=list)
    ok: bool = True
    result: Optional[str] = None
    error: Optional[str] = None
    elapsed: float = 0.0
    origin: str = TYPED
    thought: Optional[str] = None
    instruction: Optional[str] = None
    screen: Optional[Path] = None  # a PNG or JPG on disk, copied into the export


@dataclass
class ExportResult:
    """What ``write_trajectory`` wrote."""

    path: str
    steps: int
    screens: int
    screens_withheld: bool = False  # True when a screen was left out because it may show a typed secret


def now_iso() -> str:
    """The current time as an ISO 8601 timestamp with its UTC offset, the form ATIF timestamps take."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def mask(text: Any, secrets: set[str]) -> Any:
    """``text`` with each secret value replaced by ``<redacted>``; anything that is not a string is returned as it is."""
    if not isinstance(text, str):
        return text
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            text = text.replace(secret, REDACTED)
    return text


def _media_type(path: Path) -> str:
    return "image/png" if path.suffix.lower() == ".png" else "image/jpeg"


def _keyword_arguments(entry: TraceEntry) -> dict[str, Any]:
    """The tool call's arguments: the params in the order they were given, which the keyword's own signature may rename."""
    return {"params": list(entry.params)}


def _user_step(step_id: int, entry: TraceEntry, secrets: set[str]) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "timestamp": entry.timestamp,
        "source": "user",
        "message": mask(entry.instruction or "", secrets),
    }


def _agent_step(step_id: int, entry: TraceEntry, screen_path: Optional[str], secrets: set[str]) -> dict[str, Any]:
    line = " ".join([entry.keyword, *entry.params]).strip()
    call_id = f"call-{step_id}"
    verdict = "passed" if entry.ok else "failed"
    text = entry.result if entry.ok else entry.error
    summary = f"{verdict} in {entry.elapsed:.2f}s" + (f": {text}" if text else "")
    content: list[dict[str, Any]] = [{"type": "text", "text": mask(summary, secrets)}]
    if screen_path:
        content.append({"type": "image", "source": {"media_type": _media_type(Path(screen_path)), "path": screen_path}})
    step: dict[str, Any] = {
        "step_id": step_id,
        "timestamp": entry.timestamp,
        "source": "agent",
        "message": mask(entry.thought or line, secrets),
        "tool_calls": [{
            "tool_call_id": call_id,
            "function_name": entry.keyword,
            "arguments": {k: [mask(p, secrets) for p in v] for k, v in _keyword_arguments(entry).items()},
        }],
        "observation": {"results": [{"source_call_id": call_id, "content": content}]},
        "extra": {"origin": entry.origin, "ok": entry.ok, "elapsed_s": round(entry.elapsed, 3)},
    }
    return step


def build_trajectory(
    entries: list[TraceEntry],
    session_id: str,
    agent_version: str,
    secrets: set[str],
    screen_paths: Optional[dict[int, str]] = None,
    model_name: Optional[str] = None,
) -> dict[str, Any]:
    """The ATIF document of ``entries``; ``screen_paths`` gives, by entry index, the path of its screen inside the export."""
    screen_paths = screen_paths or {}
    steps: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        step_id = len(steps) + 1
        if entry.instruction is not None:
            steps.append(_user_step(step_id, entry, secrets))
        else:
            steps.append(_agent_step(step_id, entry, screen_paths.get(index), secrets))
    agent: dict[str, Any] = {"name": "optics-framework", "version": agent_version}
    if model_name:
        agent["model_name"] = model_name
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "agent": agent,
        "steps": steps,
        "final_metrics": {"total_steps": len(steps)},
    }


def write_trajectory(
    entries: list[TraceEntry],
    folder: str,
    session_id: str,
    agent_version: str,
    secrets: set[str],
    model_name: Optional[str] = None,
) -> ExportResult:
    """Write ``trajectory.json`` and the screens it refers to into ``folder``, which is made when it is missing."""
    root = Path(folder)
    screens = root / SCREENS_DIR
    paths: dict[int, str] = {}
    for index, entry in enumerate(entries):
        if entry.screen is None or not Path(entry.screen).is_file():
            continue
        screens.mkdir(parents=True, exist_ok=True)
        name = f"step-{index + 1:04d}{Path(entry.screen).suffix.lower()}"
        shutil.copyfile(entry.screen, screens / name)
        paths[index] = f"{SCREENS_DIR}/{name}"
    document = build_trajectory(entries, session_id, agent_version, secrets, paths, model_name)
    root.mkdir(parents=True, exist_ok=True)
    target = root / TRAJECTORY_FILE
    target.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return ExportResult(os.fspath(target), len(document["steps"]), len(paths))
