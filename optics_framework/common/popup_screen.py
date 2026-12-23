from dataclasses import dataclass
from typing import Iterable, List, Optional, Protocol, Sequence, Tuple

from optics_framework.common import utils
from optics_framework.common.models import PopupAction, PopupDetect

_MAX_LABEL = 40


@dataclass(frozen=True)
class WayOut:
    """What could close a popup: how it reads, and the action on that one control, which another with its label must not get."""
    label: str
    action: PopupAction


def way(kind: str, target: Optional[str] = None) -> WayOut:
    """A way out whose target is also what it reads as."""
    return WayOut(f"{kind} {target or ''}".strip(), PopupAction.model_validate({"type": kind, "target": target}))


def taps(controls: Iterable[Tuple[str, str]]) -> List[WayOut]:
    """A tap on the first control of each text that can be a label, from each one's text and locator: a longer text is a sentence."""
    targets: dict[str, str] = {}
    for text, target in controls:
        targets.setdefault(text, target)
    return [
        WayOut(f"tap {text}", PopupAction(type="tap", target=target)) for text, target in targets.items()
        if len(text) <= _MAX_LABEL and (target != text or utils.determine_element_type(text) == "Text")
    ]


class PopupScreen(Protocol):
    """One read of the screen, as the popup guard needs it. A driver parses its own page source into this."""

    @property
    def raw(self) -> str: ...

    @property
    def missed(self) -> str: ...

    @property
    def readable(self) -> bool: ...

    @property
    def platform(self) -> Optional[str]: ...

    @property
    def app_id(self) -> Optional[str]: ...

    @property
    def alerts_outside_source(self) -> bool:
        """True when system alerts are left out of the page source, so the driver has to be asked for them."""
        ...

    def add_alert(self, text: str, buttons: Sequence[str]) -> None: ...

    def matches(self, detect: PopupDetect) -> Optional[List[str]]: ...

    def has_dialog(self) -> bool: ...

    def kind(self) -> str: ...

    def popup_text(self) -> str: ...

    def popup_title(self) -> str: ...

    def point_of(self, target: str) -> Optional[Tuple[int, int]]: ...

    def chained_page_id(self) -> Optional[str]:
        """Full screen signature for paged/full-screen terminals where chained prompts overwrite the screen; None otherwise."""

    def texts(self) -> List[str]:
        """Each text shown, in reading order."""
        ...

    def ways_out(self) -> List[WayOut]:
        """What could close a popup here: a tap on each short text, only the dialog's when the platform declares one, then the platform's keys."""
        ...


class BlankScreen:
    """The screen of a driver that cannot read popups: nothing matches and no dialog is seen."""

    raw = ""
    missed = ""
    readable = False
    platform = None
    app_id = None
    alerts_outside_source = False

    def add_alert(self, text: str, buttons: Sequence[str]) -> None:  # NOSONAR a screen with nothing to read ignores the alert
        return None

    def matches(self, detect: PopupDetect) -> Optional[List[str]]:  # NOSONAR a blank screen matches no rule
        return None

    def has_dialog(self) -> bool:
        return False

    def kind(self) -> str:
        return "in_app"

    def popup_text(self) -> str:
        return ""

    def popup_title(self) -> str:
        return ""

    def point_of(self, target: str) -> Optional[Tuple[int, int]]:  # NOSONAR a blank screen has no point to tap
        return None

    def chained_page_id(self) -> Optional[str]:  # NOSONAR a blank screen cannot identify chained pages
        return None

    def texts(self) -> List[str]:
        return []

    def ways_out(self) -> List[WayOut]:
        return []
