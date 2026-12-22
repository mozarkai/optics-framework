"""The keys the web drivers press, by the DOM ``KeyboardEvent.key`` name a browser knows them by."""
from optics_framework.common.utils import SpecialKey

WEB_MODIFIERS = {
    "ctrl": "Control",
    "control": "Control",
    "shift": "Shift",
    "alt": "Alt",
    "option": "Alt",
    "meta": "Meta",
    "cmd": "Meta",
    "command": "Meta",
}

WEB_KEYS: dict[SpecialKey, str] = {
    SpecialKey.ENTER: "Enter",
    SpecialKey.TAB: "Tab",
    SpecialKey.BACKSPACE: "Backspace",
    SpecialKey.SPACE: "Space",
    SpecialKey.ESCAPE: "Escape",
    SpecialKey.LEFT: "ArrowLeft",
    SpecialKey.RIGHT: "ArrowRight",
    SpecialKey.UP: "ArrowUp",
    SpecialKey.DOWN: "ArrowDown",
    SpecialKey.INSERT: "Insert",
    SpecialKey.DELETE: "Delete",
    SpecialKey.HOME: "Home",
    SpecialKey.END: "End",
    SpecialKey.PAGE_UP: "PageUp",
    SpecialKey.PAGE_DOWN: "PageDown",
    **{SpecialKey(f"f{n}"): f"F{n}" for n in range(1, 13)},
}

_SYNONYMS = {
    "esc": "escape", "return": "enter", "del": "delete", "spacebar": "space",
    "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
    "dpadleft": "left", "dpadright": "right", "dpadup": "up", "dpaddown": "down", "moveend": "end", "movehome": "home",
}


def split_chord(raw: str) -> tuple[list[str], str]:
    """Split a shortcut into modifiers and a key, keeping a literal plus intact."""
    parts = [part.strip() for part in raw.split("+")]
    if len(parts) < 2 or not all(parts):
        return [], raw
    return parts[:-1], parts[-1]


def written_key(written: str) -> str | SpecialKey | None:
    """One character as written, or the ``SpecialKey`` a name gives in any case, with or without ``<...>``, ``_``,
    an Android ``KEYCODE_`` prefix or a common synonym; None for any other name."""
    if len(written) == 1:
        return written
    name = written.strip().strip("<>")
    if len(name) == 1:
        return name
    folded = name.lower().removeprefix("keycode_").replace("_", "")
    try:
        return SpecialKey(_SYNONYMS.get(folded, folded))
    except ValueError:
        return None


def key_names() -> str:
    """The key names a step can write, for a refusal to list."""
    return ", ".join(dict.fromkeys(WEB_KEYS.values()))
