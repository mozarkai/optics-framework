"""A locator check run from outside ``optics serve``: no HTTP client, no FastAPI, no browser."""
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from optics_framework.common import locator_service

pytestmark = pytest.mark.white_box

BUTTON = {
    "bounds": [10, 20, 110, 60],
    "cls": "button",
    "label": "Checkout",
    "extra": {"tag": "button", "data-test": "checkout"},
}
CENTRE = (60.0, 40.0)
NO_COUNT = "the element sources cannot count this locator"


class FakeManager:
    """A strategy manager with one row on screen, which every locator finds at that row's centre."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.locator_strategies: list[Any] = []

    def get_interactive_elements(self) -> list[dict[str, Any]]:
        return list(self.rows)

    def locate(self, locator: str):
        yield SimpleNamespace(value=CENTRE, strategy=None)


def _session(rows: list[dict[str, Any]]) -> SimpleNamespace:
    manager = FakeManager(rows)
    return SimpleNamespace(
        elements=SimpleNamespace(secrets=set(), get_element=lambda name: None),
        optics=SimpleNamespace(build=lambda cls: SimpleNamespace(strategy_manager=manager)),
        driver=None,
    )


def test_a_caller_outside_the_http_layer_gets_the_whole_report():
    session = _session([BUTTON])

    report = locator_service.check(session, locator_service.LocatorCheck(at=CENTRE, looks=[]), [session])

    assert report["target"] == {"label": "Checkout", "cls": "button", "bounds": [10, 20, 110, 60], "secret": False}
    assert report["looks"] == [{"name": "now", "ran": True}]
    assert [(c["locator"], c["kind"], c["saved"]) for c in report["candidates"]] == [
        ('xpath=//button[@data-test="checkout"]', "data-attr", False),
        ("Checkout", "text", False),
        ('xpath=//button[normalize-space()="Checkout"]', "text", False),
    ]
    assert [(c["results"], c["survived"], c["checked"], c["broke_on"]) for c in report["candidates"]] == [
        ([{"look": "now", "count": None, "found": "same", "why": NO_COUNT}], 1, 1, []),
    ] * 3
    assert report["order"] == [0, 1, 2]


def test_importing_the_service_pulls_in_no_http_framework():
    probe = (
        "import sys, optics_framework.common.locator_service;"
        "print(sorted({m.split('.')[0] for m in sys.modules} & {'fastapi', 'starlette'}))"
    )
    loaded = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True, timeout=300)

    assert loaded.stdout.strip() == "[]"
