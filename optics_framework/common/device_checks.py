"""A rule that the values of several devices must keep, such as ``Booked: exactly 1`` for a seat only one may get."""
import operator
import re

from optics_framework.common.error import Code, OpticsError

_COUNTED = re.compile(r"(?P<text>.+?):\s*(?P<how>exactly|at most|at least)\s+(?P<count>\d+)", re.IGNORECASE | re.DOTALL)
_SAME = "same"
_COMPARE = {"exactly": operator.eq, "at most": operator.le, "at least": operator.ge}


def judge(rule: str, values: dict[str, str]) -> tuple[bool, str]:
    """Whether ``values``, each device's value by its name, keep ``rule``, and what each device had, as one line.

    ``rule`` is ``<text>: exactly <n>``, ``<text>: at most <n>``, ``<text>: at least <n>``, which count the devices
    whose value is ``<text>``, or ``same``, which every device's value must be."""
    said = _said(values)
    # A value often comes from the screen with a trailing newline or tab; the rule's own text is read stripped.
    plain = [(value or "").strip() for value in values.values()]
    if rule.strip().casefold() == _SAME:
        return len(set(plain)) <= 1, said
    counted = _COUNTED.fullmatch(rule.strip())
    if counted is None:
        raise OpticsError(Code.E0403, message=(
            f"'{rule}' is not a rule across devices. Write '<value>: exactly <n>', '<value>: at most <n>', "
            "'<value>: at least <n>' or 'same'."))
    have = plain.count(counted["text"].strip())
    return _COMPARE[counted["how"].casefold()](have, int(counted["count"])), said


def _said(values: dict[str, str]) -> str:
    """``Booked on PHONE; Taken on MAC1, MAC2``: each value with the devices that had it, in the order they came."""
    by_value: dict[str, list[str]] = {}
    for device, value in values.items():
        by_value.setdefault(value, []).append(device)
    return "; ".join(f"{value or '(nothing)'} on {', '.join(devices)}" for value, devices in by_value.items())
