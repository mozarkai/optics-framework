"""A session's instructions and keyword calls as an ATIF trajectory, kept in memory until a person exports it."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Literal

from optics_framework.common.logging_config import mask_secret_values, mask_secrets
from optics_framework.helper.version import VERSION

SCHEMA_VERSION = "ATIF-v1.8"
AGENT_NAME = "optics"
TRAJECTORY_FILE = "trajectory.json"
IMAGES_DIR = "images"
RESULT_CHARS = 2000
# Screenshots stay in memory until an export, so only the most recent ones are kept.
MAX_IMAGES = 100

Origin = Literal["typed", "natural_language", "mcp", "self_heal"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def outcome_line(value: Any, strategy: str | None) -> str:
    """What a passed call returned and the strategy that found its element, as one line."""
    parts = [] if value is None or isinstance(value, bool) else [str(value)]
    return "; ".join([*parts, *([f"strategy {strategy}"] if strategy else [])])


@dataclass(frozen=True)
class Turn:
    """An instruction (``user``), or what the agent said or called (``agent``) with its result and the screen after."""
    origin: Origin
    source: Literal["user", "agent"] = "agent"
    message: str = ""
    keyword: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    result: str = ""
    reasoning: str = ""
    screen: str = ""
    image: bytes | None = None
    timestamp: str = field(default_factory=_now)


class Trajectory:
    """The turns of one session in order; nothing reaches a file until ``write``.

    ``images`` is on only where the trajectory can be written with its screenshots: ``optics live``, or a run with
    ``export_trajectory``. Once the session types a secret no later screenshot is kept, since an image cannot be masked.
    """

    def __init__(self, images: bool = False) -> None:
        self.turns: list[Turn] = []
        self.images = images
        self._secret_typed = False

    def __len__(self) -> int:
        return len(self.turns)

    def secret_typed(self) -> None:
        """Keep no screenshot from now on: the screen may show the secret just typed."""
        self._secret_typed = True

    def ask(self, instruction: str, origin: Origin) -> None:
        self.turns.append(Turn(origin, "user", instruction))

    def say(self, message: str, origin: Origin) -> None:
        """Add what the agent concluded without calling a keyword, such as why it stopped."""
        self.turns.append(Turn(origin, message=message))

    def call(
        self, origin: Origin, keyword: str, arguments: dict[str, Any], ok: bool, result: str, *,
        reasoning: str = "", screen: str = "", png: bytes | None = None,
    ) -> None:
        self.turns.append(Turn(
            origin, keyword=keyword, arguments=dict(arguments), ok=ok, result=result[:RESULT_CHARS],
            reasoning=reasoning, screen=screen,
        ))
        self.attach_screenshot(png)

    def attach_screenshot(self, png: bytes | None) -> None:
        """Give the last turn ``png``, the screen its call left, unless it has one or screenshots are not kept."""
        if not (png and self.images and self.turns) or self._secret_typed or self.turns[-1].image is not None:
            return
        self.turns[-1] = replace(self.turns[-1], image=png)
        shown = [i for i, turn in enumerate(self.turns) if turn.image is not None]
        for i in shown[:-MAX_IMAGES]:
            self.turns[i] = replace(self.turns[i], image=None)

    def document(self, secrets: Collection[str] = (), session_id: str = "", images: bool = True) -> dict[str, Any]:
        """The ATIF document, every known secret masked; a screenshot is referenced as ``images/step_<n>.png``."""
        steps = [_step(n, turn, images and turn.image is not None) for n, turn in enumerate(self.turns, 1)]
        doc: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            **({"session_id": session_id} if session_id else {}),
            "agent": {"name": AGENT_NAME, "version": VERSION},
            "steps": steps,
            "final_metrics": {"total_steps": len(steps)},
        }
        return _masked(doc, secrets)

    def write(self, folder: str | Path, secrets: Collection[str] = ()) -> Path:
        """Write ``trajectory.json`` and its screenshots under ``folder``; returns the JSON file's path."""
        root = Path(folder)
        for n, turn in enumerate(self.turns, 1):
            if turn.image is not None:
                (root / IMAGES_DIR).mkdir(parents=True, exist_ok=True)
                (root / IMAGES_DIR / _image_name(n)).write_bytes(turn.image)
        root.mkdir(parents=True, exist_ok=True)
        path = root / TRAJECTORY_FILE
        path.write_text(json.dumps(self.document(secrets), indent=2, ensure_ascii=False), encoding="utf-8")
        return path


def _image_name(n: int) -> str:
    return f"step_{n}.png"


def _step(n: int, turn: Turn, image: bool) -> dict[str, Any]:
    step: dict[str, Any] = {
        "step_id": n, "timestamp": turn.timestamp, "source": turn.source, "extra": {"origin": turn.origin},
    }
    if not turn.keyword:
        return {**step, "message": _parts(n, turn.message, image)}
    call_id = f"call_{n}"
    step["message"] = turn.message
    step["tool_calls"] = [{"tool_call_id": call_id, "function_name": turn.keyword, "arguments": turn.arguments}]
    step["observation"] = {"results": [{"source_call_id": call_id, "content": _parts(n, _content(turn), image)}]}
    step["extra"]["ok"] = turn.ok
    if turn.origin == "typed":
        # A person typed the keyword, so no model call chose it.
        step["llm_call_count"] = 0
    elif turn.reasoning:
        step["reasoning_content"] = turn.reasoning
    return step


def _content(turn: Turn) -> str:
    text = "PASS" if turn.ok else "FAIL"
    if turn.result:
        text += f": {turn.result}"
    if turn.screen:
        text += f"\n\nScreen after the call:\n{turn.screen}"
    return text


def _parts(n: int, text: str, image: bool) -> str | list[dict[str, Any]]:
    if not image:
        return text
    return [
        {"type": "text", "text": text},
        {"type": "image", "source": {"media_type": "image/png", "path": f"{IMAGES_DIR}/{_image_name(n)}"}},
    ]


def _masked(value: Any, secrets: Collection[str]) -> Any:
    """``value`` with every string masked: the secrets the process knows, plus ``secrets``."""
    if isinstance(value, str):
        return mask_secrets(mask_secret_values(value), secrets)
    if isinstance(value, dict):
        return {key: _masked(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked(item, secrets) for item in value]
    return value
