"""Recorded sessions as ATIF agent trajectories, for a person to export and study or train on.

One place turns what each surface already records into an ATIF-v1.8 document
(https://docs.harborframework.com/agents/atif): the steps of an ``AgentSession`` (the MCP server and
``optics live`` natural-language runs), the keywords a person typed in ``optics live``, and every AI
self-heal that ran inside any of them, embedded as a subagent trajectory under the step that healed.

Nothing here writes on its own. A surface builds a document when a person asks for it, every text in
it is passed through the log masking (``mask_secrets``) with the session's secret values, and screens
are the text rows the agent read, never screenshots: a screenshot cannot be redacted.
"""

from __future__ import annotations

import base64
import io
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Collection, Iterator, Mapping, Sequence

from optics_framework.common import safe_fs
from optics_framework.common.logging_config import SENSITIVE_PREFIX, mask_secrets
from optics_framework.common.screen_snapshot import REDACTED, Snapshot, is_secret, render_rows
from optics_framework.helper.version import VERSION

if TYPE_CHECKING:
    from optics_framework.common.agent_core import Step

SCHEMA_VERSION = "ATIF-v1.8"
AGENT_NAME = "optics"
HEAL_AGENT_NAME = "optics-self-heal"
FILE_NAME = "trajectory.json"
MASK = REDACTED
# Private-use characters no text holds: each secret is first written as _HOLD, and a MASK the text already holds
# as _KEEP, so no secret can cut into a MASK, and one that holds MASK is still found.
_HOLD = "\ue000"
_KEEP = "\ue001"
# Root metadata a reader needs to trust the file: what was left out, and how secrets look.
CONTENT_NOTE = {
    "screens": "Each observation ends with the screen as text rows; screenshots are never kept.",
    "secrets": f"Secret values are written as {MASK}.",
}
CONTENT_NOTE_WITH_SCREENSHOTS = {
    "screens": (
        "Each observation ends with the screen as text rows; opt-in redacted screenshots are "
        "attached with every secret field blacked out (omitted if a secret field has no bounds)."
    ),
    "secrets": f"Secret values are written as {MASK}.",
}

# How an image a keyword returns starts: base64 of the PNG or JPEG signature, or a data URL.
_IMAGE_STARTS = ("iVBORw0KGgo", "/9j/", "data:image/")
_SCREENSHOT_LEFT_OUT = "<screenshot left out>"

_heals: ContextVar[list[dict[str, Any]] | None] = ContextVar("trajectory_heals", default=None)


@contextmanager
def collecting_heals() -> Iterator[list[dict[str, Any]]]:
    """Collect the self-heal trajectories of the keywords run inside; ``asyncio.to_thread`` carries the sink."""
    sink: list[dict[str, Any]] = []
    token = _heals.set(sink)
    try:
        yield sink
    finally:
        _heals.reset(token)


def collecting() -> bool:
    """Whether a surface collects heals here, so a heal builds its trajectory only when one will be kept."""
    return _heals.get() is not None


def report_heal(document: dict[str, Any]) -> None:
    """Hand one self-heal trajectory to the surface that collects them; without one it is dropped."""
    sink = _heals.get()
    if sink is not None:
        sink.append(document)


def timestamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


@dataclass(frozen=True)
class HealTurn:
    """One turn of a self-heal: what the model decided, the keyword it ran and what that did."""

    reason: str
    at: float
    keyword: str = ""
    params: tuple[str, ...] = ()
    ok: bool | None = None
    note: str = ""
    screen: str = ""
    left: str = ""


def _secret_boxes(snap: Snapshot) -> list[tuple[int, int, int, int]] | None:
    """Return validated pixel boxes for every secret row, or ``None`` if any lacks valid bounds."""
    boxes: list[tuple[int, int, int, int]] = []
    for row in getattr(snap, "all_rows", ()):
        if not (row.secret or ("input" in row.act and is_secret(row, snap))):
            continue
        bounds = row.bounds
        if not bounds or len(bounds) != 4:
            return None
        x1, y1, x2, y2 = (int(v) for v in bounds)
        if x2 <= x1 or y2 <= y1:
            return None
        boxes.append((x1, y1, x2, y2))
    return boxes


def _black_out_boxes(png: bytes, boxes: Sequence[tuple[int, int, int, int]]) -> bytes | None:
    """Black out ``boxes`` inside ``png`` using Pillow, returning ``None`` if decoding fails."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(png)) as img:
            mode = "RGBA" if img.mode == "RGBA" else "RGB"
            canvas = img.convert(mode)
            width, height = canvas.size
            draw = ImageDraw.Draw(canvas)
            fill = (0, 0, 0, 255) if mode == "RGBA" else (0, 0, 0)
            for x1, y1, x2, y2 in boxes:
                cx1, cy1 = max(0, x1), max(0, y1)
                cx2, cy2 = min(width, x2), min(height, y2)
                if cx2 > cx1 and cy2 > cy1:
                    draw.rectangle((cx1, cy1, cx2, cy2), fill=fill)
            buf = io.BytesIO()
            canvas.save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        return None


def redact_screenshot(png: bytes, snap: Snapshot | None) -> bytes | None:
    """Return ``png`` with every secret row's bounds blacked out, or ``None`` if redaction cannot be guaranteed.

    Returns ``None`` when ``png`` or ``snap`` is missing, when any secret row lacks valid pixel bounds,
    or when the image cannot be decoded with Pillow.
    """
    if not png or snap is None:
        return None
    boxes = _secret_boxes(snap)
    if boxes is None:
        return None
    return _black_out_boxes(png, boxes)


@dataclass
class Builder:
    """The steps of one trajectory, the heals embedded under them and the secret values its steps typed."""

    steps: list[dict[str, Any]] = field(default_factory=list)
    subagents: list[dict[str, Any]] = field(default_factory=list)
    typed_secrets: set[str] = field(default_factory=set)

    def _add(self, step: dict[str, Any]) -> None:
        self.steps.append({"step_id": len(self.steps) + 1, **step})

    def user(self, message: str, at: float) -> None:
        self._add({"timestamp": timestamp(at), "source": "user", "message": message})

    def agent(
        self, message: str, calls: Sequence[tuple[str, Mapping[str, Any]]], outcome: str, at: float, *,
        reasoning: str = "", deterministic: bool = False, heals: Sequence[dict[str, Any]] = (),
        screenshot_png: bytes | None = None, screenshot_snap: Snapshot | None = None,
    ) -> None:
        """An agent step whose ``calls`` ran; ``outcome`` is what they did, the observation of the last one.

        ``deterministic`` marks Optics running what a person typed: no model chose it (ATIF ``llm_call_count`` 0).
        Screenshots are always redacted against ``screenshot_snap`` and omitted if redaction fails.
        """
        n = len(self.steps) + 1
        tool_calls = [
            {"tool_call_id": f"call-{n}-{i}", "function_name": name, "arguments": _jsonable(dict(arguments))}
            for i, (name, arguments) in enumerate(calls, 1)
        ]
        result: dict[str, Any] = {"content": outcome}
        redacted = redact_screenshot(screenshot_png, screenshot_snap) if screenshot_png is not None else None
        if redacted is not None:
            result["extra"] = {"screenshot": f"data:image/png;base64,{base64.b64encode(redacted).decode('ascii')}"}
        if tool_calls:
            result["source_call_id"] = tool_calls[-1]["tool_call_id"]
        refs = [{"trajectory_id": self._embed(heal)} for heal in heals]
        if refs:
            result["subagent_trajectory_ref"] = refs
        step: dict[str, Any] = {"timestamp": timestamp(at), "source": "agent", "message": message}
        if reasoning and not deterministic:
            step["reasoning_content"] = reasoning
        if tool_calls:
            step["tool_calls"] = tool_calls
        step["observation"] = {"results": [result]}
        if deterministic:
            step["llm_call_count"] = 0
        self._add(step)

    def _embed(self, heal: dict[str, Any]) -> str:
        trajectory_id = f"heal-{len(self.subagents) + 1}"
        self.subagents.append({**heal, "trajectory_id": trajectory_id})
        return trajectory_id

    def document(
        self, session_id: str, surface: str, *, model_name: str | None = None, secrets: Collection[str] = (),
        include_screenshots: bool = False,
    ) -> dict[str, Any]:
        """The ATIF document, every text masked with the log masking, ``secrets`` and the values its steps typed as secret.

        A secret given with its ``@:`` mark is masked as the value it marks, since a screen or a result shows it bare.
        """
        agent: dict[str, Any] = {"name": AGENT_NAME, "version": VERSION, "extra": {"surface": surface}}
        if model_name:
            agent["model_name"] = model_name
        document: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "session_id": session_id,
            "agent": agent,
            "steps": self.steps,
            "final_metrics": {"total_steps": len(self.steps)},
            "extra": CONTENT_NOTE_WITH_SCREENSHOTS if include_screenshots else CONTENT_NOTE,
        }
        if self.subagents:
            document["subagent_trajectories"] = self.subagents
        return masked(document, {secret.removeprefix(SENSITIVE_PREFIX) for secret in (*secrets, *self.typed_secrets)})


def masked(value: Any, secrets: Collection[str] = ()) -> Any:
    """``value`` with every text in it masked as a log line is, plus ``secrets``; ``@:`` values are masked whole.

    ATIF's own fields and redacted PNG data URLs are left as they are: a secret that reads ``agent`` or ``a`` must
    not turn a step's source into MASK or corrupt base64 image data."""
    if isinstance(value, str):
        return _masked_text(value, secrets)
    if isinstance(value, dict):
        return {
            key: item
            if key in _PROTOCOL or (key == "screenshot" and isinstance(item, str) and item.startswith("data:image/png;base64,"))
            else masked(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [masked(item, secrets) for item in value]
    return value


def _masked_text(text: str, secrets: Collection[str]) -> str:
    """``text`` with each secret written as MASK, keeping a MASK it already holds whole, even from a secret like ``act``."""
    if text.startswith(SENSITIVE_PREFIX):
        return f"{SENSITIVE_PREFIX}{MASK}"
    kept = mask_secrets(text.replace(MASK, _KEEP), [secret.replace(MASK, _KEEP) for secret in secrets], mask=_HOLD)
    return kept.replace(_KEEP, MASK).replace(_HOLD, MASK)


_PROTOCOL = frozenset({
    "schema_version", "session_id", "step_id", "timestamp", "source", "tool_call_id", "source_call_id",
    "function_name", "trajectory_id", "llm_call_count",
})


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value if isinstance(value, (str, int, float, bool)) or value is None else str(value)


def describe(step: Step) -> str:
    """The agent's action in a few words: its verb, the target it named and the text it typed."""
    action = step.action
    parts = [action.verb, action.keyword, action.direction, action.target]
    if action.text:
        parts.append(MASK if step.secret else f'"{action.text}"')
    if action.verb == "check":
        parts += [f"present {list(action.present)}" if action.present else "", f"absent {list(action.absent)}" if action.absent else ""]
    return " ".join(part for part in parts if part)


def step_calls(step: Step) -> list[tuple[str, Mapping[str, Any]]]:
    """The keyword calls a step ran; a check has none, so it is one ``check`` call with what it looked for."""
    if step.prepared is not None:
        return [(call.keyword, call.params) for call in step.prepared.calls[: step.calls_run]]
    return [("check", {"present": list(step.action.present), "absent": list(step.action.absent)})]


def result_line(value: Any) -> str:
    """A keyword's result for an observation, each image in it left out, as Capture Screenshot returns one."""
    return f"result: {_without_images(value)}"


def _without_images(value: Any) -> Any:
    if isinstance(value, str):
        return _SCREENSHOT_LEFT_OUT if value.startswith(_IMAGE_STARTS) else value
    if isinstance(value, Mapping):
        return {key: _without_images(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_without_images(item) for item in value)
    return value


def step_outcome(step: Step) -> str:
    """What a step did: pass or fail, its verdict, its error and result, then the screen it left."""
    lines = [f"{'ok' if step.ok else 'FAIL'} · verified: {step.verdict.verified}"]
    lines += [f'check {c.expect} "{c.text}": {"met" if c.met else "not met"}' for c in step.verdict.checks]
    if step.error is not None:
        lines.append(f"error: {step.error.code + ' ' if step.error.code else ''}{step.error.message}")
    if step.result is not None and step.ok:
        lines.append(result_line(step.result))
    lines.append(render_rows(step.after) if step.after is not None else "screen: unreadable")
    return "\n".join(lines)


def add_step(
    builder: Builder, step: Step, reasoning: str = "", *,
    include_screenshots: bool = False, screenshot_png: bytes | None = None,
    screenshot_snap: Snapshot | None = None,
) -> None:
    """One ``AgentSession`` step, with the heals that ran inside it.

    A value it typed into a secret field is masked everywhere in the document, the person's instruction included,
    whether the step passed or failed and however short the value is.
    """
    if step.secret and step.typed:
        builder.typed_secrets.add(step.typed)
    snap = screenshot_snap if screenshot_snap is not None else step.after
    builder.agent(
        describe(step), step_calls(step), step_outcome(step), step.at,
        reasoning=reasoning, heals=step.heals,
        screenshot_png=screenshot_png if include_screenshots else None,
        screenshot_snap=snap if include_screenshots else None,
    )


def session_document(
    steps: Sequence[Step], session_id: str, surface: str, secrets: Collection[str] = (), *,
    include_screenshots: bool = False, screenshots: Mapping[int, bytes] | None = None,
) -> dict[str, Any]:
    """An ``AgentSession``'s steps as one trajectory: each acting call or check is an agent step."""
    builder = Builder()
    for idx, step in enumerate(steps):
        png = screenshots.get(idx) if screenshots is not None else None
        add_step(builder, step, include_screenshots=include_screenshots, screenshot_png=png)
    return builder.document(session_id, surface, secrets=secrets, include_screenshots=include_screenshots)


def heal_document(intent: str, ok: bool, message: str, turns: Sequence[HealTurn], at: float) -> dict[str, Any]:
    """One self-heal as a trajectory: the keyword it was asked to recover, then each turn of the model.

    A turn holds the screen the model decided on, so a turn's observation is the next turn's screen, and the last
    turn's is the screen its keyword ``left``.
    """
    builder = Builder()
    first = turns[0].screen if turns else ""
    builder.user("\n".join(part for part in (f"Recover the keyword that failed: {intent}", first) if part), at)
    for turn, after in zip(turns, [*(t.screen for t in turns[1:]), turns[-1].left if turns else ""]):
        _add_turn(builder, turn, after)
    builder.agent("healed" if ok else "not healed", [], message or ("Healed." if ok else "Not healed."), turn_at(turns, at))
    return {
        "schema_version": SCHEMA_VERSION,
        "agent": {"name": HEAL_AGENT_NAME, "version": VERSION},
        "steps": builder.steps,
        "final_metrics": {"total_steps": len(builder.steps)},
        "extra": {"intent": intent, "healed": ok},
    }


def _add_turn(builder: Builder, turn: HealTurn, after: str) -> None:
    """One turn of a heal: the keyword it ran, or why it stopped, and the screen that followed."""
    calls = [(turn.keyword, {"params": list(turn.params)})] if turn.keyword else []
    result = " ".join(part for part in (_status(turn.ok), turn.note) if part)
    outcome = "\n".join(part for part in (result, after) if part) or "no result"
    said = keyword_text(turn.keyword, turn.params) if turn.keyword else turn.note or "stopped"
    builder.agent(said, calls, outcome, turn.at, reasoning=turn.reason)


def _status(ok: bool | None) -> str:
    if ok is None:
        return ""
    return "PASS" if ok else "FAIL"


def turn_at(turns: Sequence[HealTurn], at: float) -> float:
    return turns[-1].at if turns else at


def keyword_text(keyword: str, params: Sequence[str]) -> str:
    return " ".join([keyword, *params])


def write(document: dict[str, Any], folder: str | os.PathLike, root: str | os.PathLike) -> Path:
    """Write ``document`` as ``trajectory.json`` in ``folder``, never through a symlink out of ``root``."""
    target = safe_fs.make_dirs(folder, root) / FILE_NAME
    return safe_fs.write_text(target, json.dumps(document, indent=2, ensure_ascii=False) + "\n", root)
