"""The keys the web drivers press, by the DOM ``KeyboardEvent.key`` name a browser knows them by."""
from optics_framework.common.utils import SpecialKey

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
# An Android KEYCODE_ name keeps Android's meaning: KEYCODE_DEL is the backspace key, not ``del``.
_ANDROID_NAMES = {"del": "backspace", "forwarddel": "delete"}


def written_key(written: str) -> str | SpecialKey | None:
    """One character as written, or the ``SpecialKey`` a name gives in any case, with or without ``<...>``, ``_``,
    an Android ``KEYCODE_`` prefix or a common synonym; None for any other name."""
    if len(written) == 1:
        return written
    name = written.strip().strip("<>")
    if len(name) == 1:
        return name
    lowered = name.lower()
    folded = lowered.removeprefix("keycode_").replace("_", "")
    synonyms = _ANDROID_NAMES if lowered.startswith("keycode_") else _SYNONYMS
    try:
        return SpecialKey(synonyms.get(folded, _SYNONYMS.get(folded, folded)))
    except ValueError:
        return None


def key_names() -> str:
    """The key names a step can write, for a refusal to list."""
    return ", ".join(dict.fromkeys(WEB_KEYS.values()))
