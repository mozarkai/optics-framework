"""Score OCR engines on labelled screens: the app's own element tree says which text sits where on a frame.

A screen is a frame plus its targets, the texts the element tree places in a box of that frame. An engine
scores a target as Optics would use it in a step: ``find_element(frame, text)`` gives the point a press
lands on, and the target counts as ``found`` only when that point is inside the target's box.
"""
import json
import re
import statistics
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import cv2
import numpy as np

from optics_framework.common import screen_snapshot
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.image_decode import decode_image
from optics_framework.common.safe_fs import write_text

Box = tuple[int, int, int, int]
Outcome = Literal["found", "elsewhere", "missed"]
OUTCOMES: tuple[Outcome, ...] = ("found", "elsewhere", "missed")
LABELS_SUFFIX = ".json"
FRAME_SUFFIX = ".png"
_NAME_RE = re.compile(r"[^\w.-]+")
# A picture's label is its alternative text, which is not drawn on the screen.
_PICTURES = frozenset({"img", "svg", "image", "imageview", "imagebutton"})
# Names Windows keeps for devices, which no file can take.
_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))})


@dataclass(frozen=True)
class Target:
    """A text the element tree draws inside ``box`` (x1, y1, x2, y2 in the frame's pixels)."""

    text: str
    box: Box


@dataclass(frozen=True)
class LabelledScreen:
    name: str
    frame: np.ndarray = field(repr=False, compare=False)
    targets: tuple[Target, ...]
    skipped: int = 0


@dataclass(frozen=True)
class Lookup:
    screen: str
    text: str
    outcome: Outcome
    at: tuple[int, int] | None = None


@dataclass(frozen=True)
class EngineScore:
    engine: str
    lookups: tuple[Lookup, ...] = ()
    read_ms: tuple[float, ...] = ()
    error: str = ""

    def count(self, outcome: Outcome) -> int:
        return sum(1 for lookup in self.lookups if lookup.outcome == outcome)

    def summary(self) -> dict[str, Any]:
        reads = sorted(self.read_ms)
        return {
            "engine": self.engine,
            "targets": len(self.lookups),
            **{outcome: self.count(outcome) for outcome in OUTCOMES},
            "read_ms_median": round(statistics.median(reads), 1) if reads else None,
            "read_ms_max": round(reads[-1], 1) if reads else None,
            "error": self.error,
        }


def _one_line(text: str) -> str:
    return " ".join(text.split()) if "\n" not in text.strip() else ""


def _inside(box: Box, shape: Sequence[int]) -> bool:
    x1, y1, x2, y2 = box
    height, width = shape[0], shape[1]
    return 0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height


def _candidate(fields: dict | None, shape: Sequence[int]) -> Target | None:
    """A row whose text is drawn in its own box: not a field's value or caption, not a secret, not off screen."""
    if not fields or fields["secret"] or fields["holds_value"] or fields["offscreen"] or fields["ocr"]:
        return None
    if fields["cls"].lower() in _PICTURES:
        return None
    text, box = _one_line(fields["label"]), fields["bounds"]
    if not text or box is None or not _inside(box, shape):
        return None
    return Target(text, box)


def targets_from_rows(rows: Iterable[dict] | None, shape: Sequence[int]) -> tuple[tuple[Target, ...], int]:
    """The targets among a screen's element rows, and how many rows with a label were left out.

    A text shown more than once is left out: a step names it by text, so the engine cannot tell which one is meant.
    """
    labelled, candidates, before = 0, [], None
    for row in rows or []:
        fields = screen_snapshot.normalize(row, before)
        if fields is None:
            continue
        before = fields
        labelled += bool(fields["label"])
        target = _candidate(fields, shape)
        if target is not None:
            candidates.append(target)
    seen = Counter(screen_snapshot.fold(target.text) for target in candidates)
    targets = tuple(target for target in candidates if seen[screen_snapshot.fold(target.text)] == 1)
    return targets, labelled - len(targets)


def _outcome(result: Any, box: Box) -> tuple[Outcome, tuple[int, int] | None]:
    if not result:
        return "missed", None
    x, y = (int(v) for v in result[1])
    x1, y1, x2, y2 = box
    return ("found" if x1 <= x <= x2 and y1 <= y <= y2 else "elsewhere"), (x, y)


def score(name: str, engine: Any, screens: Sequence[LabelledScreen], strict: bool = False) -> EngineScore:
    """Read each screen once with ``engine`` (timed), then look up each target as a step would.

    The read is the cost a step pays on a new frame; the lookups reuse it, as steps on the same frame do. An untimed
    read of the first frame comes first, so no timed read pays the engine's warm-up, and the engine forgets what it
    read before each timed read, so two screens with the same pixels are both read. ``strict`` is the project's
    ``strict_element_match``, which steps pass to the same lookup. An engine that fails on a frame is scored up to
    that frame and reports why it stopped.
    """
    lookups: list[Lookup] = []
    reads: list[float] = []
    for i, screen in enumerate(screens):
        try:
            if i == 0:
                engine.detect_text(screen.frame)
            engine.forget_reads()
            started = time.perf_counter()
            engine.detect_text(screen.frame)
            reads.append((time.perf_counter() - started) * 1000)
            for target in screen.targets:
                outcome, at = _outcome(engine.find_element(screen.frame, target.text, strict=strict), target.box)
                lookups.append(Lookup(screen.name, target.text, outcome, at))
        except Exception as exc:  # noqa: BLE001 - one engine's failure must not end the benchmark of the others
            return EngineScore(name, tuple(lookups), tuple(reads), f"{screen.name}: {type(exc).__name__}: {exc}")
    return EngineScore(name, tuple(lookups), tuple(reads))


def screen_name(text: str, taken: set[str]) -> str:
    """A file-safe name for a screen, unique among ``taken``."""
    base = _NAME_RE.sub("_", text).strip("._")[:60] or "screen"
    if base.split(".")[0].casefold() in _DEVICE_NAMES:
        base = f"screen_{base}"
    seen = {name.casefold() for name in taken}
    name, n = base, 2
    while name.casefold() in seen:
        name, n = f"{base}_{n}", n + 1
    taken.add(name)
    return name


def save_screen(screen: LabelledScreen, folder: Path) -> None:
    """Write ``<name>.png`` and ``<name>.json`` (its targets) into ``folder``."""
    folder.mkdir(parents=True, exist_ok=True)
    ok, png = cv2.imencode(FRAME_SUFFIX, screen.frame)
    if not ok:
        raise OpticsError(Code.E0304, message=f"Could not encode the frame of screen '{screen.name}'.")
    (folder / f"{screen.name}{FRAME_SUFFIX}").write_bytes(png.tobytes())
    labels = {"targets": [{"text": t.text, "box": list(t.box)} for t in screen.targets], "skipped": screen.skipped}
    write_text(folder / f"{screen.name}{LABELS_SUFFIX}", json.dumps(labels, indent=2, ensure_ascii=False))


def _load_targets(path: Path, shape: Sequence[int]) -> tuple[tuple[Target, ...], int]:
    try:
        labels = json.loads(path.read_text(encoding="utf-8"))
        targets = tuple(Target(str(t["text"]), tuple(int(v) for v in t["box"])) for t in labels["targets"])
        skipped = int(labels.get("skipped", 0))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise OpticsError(Code.E0503, message=f"'{path}' is not a screen's labels: {exc}") from exc
    if any(len(t.box) != 4 or not _inside(t.box, shape) for t in targets):
        raise OpticsError(Code.E0503, message=f"'{path}' has a box outside its frame.")
    return targets, skipped


def load_screens(folder: Path) -> list[LabelledScreen]:
    """Every ``<name>.png`` in ``folder`` that has a ``<name>.json`` beside it, by name."""
    screens = []
    for frame_path in sorted(folder.glob(f"*{FRAME_SUFFIX}")):
        labels_path = frame_path.with_suffix(LABELS_SUFFIX)
        if not labels_path.is_file():
            continue
        frame = decode_image(frame_path.read_bytes())
        targets, skipped = _load_targets(labels_path, frame.shape)
        screens.append(LabelledScreen(frame_path.stem, frame, targets, skipped))
    if not screens:
        raise OpticsError(Code.E0501, message=f"No labelled screens (<name>.png with <name>.json) in '{folder}'.")
    return screens
