"""EasyOCR reads with the languages a config.yaml entry gives it in ``capabilities.language``."""
import importlib
import sys
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import DependencyConfig

ENGINE = "optics_framework.engines.vision_models.ocr_models.easyocr"


@pytest.fixture
def readers(monkeypatch):
    """The engine module over a stand-in for the easyocr package, which records the languages of each reader made."""
    made = []
    fake = SimpleNamespace(Reader=lambda languages, **_kwargs: made.append(languages))
    monkeypatch.setitem(sys.modules, "easyocr", fake)
    monkeypatch.delitem(sys.modules, ENGINE, raising=False)
    module = importlib.import_module(ENGINE)
    yield module.EasyOCRHelper, made
    sys.modules.pop(ENGINE, None)


def _entry(capabilities):
    """The config an engine gets from a config.yaml ``text_detection`` entry, as the session builds it."""
    return DependencyConfig(enabled=True, capabilities=capabilities).model_dump()


@pytest.mark.parametrize(
    ("capabilities", "languages"),
    [({}, ["en"]), ({"language": "hi"}, ["hi"]), ({"language": ["ch_sim", "en"]}, ["ch_sim", "en"])],
)
def test_reader_uses_the_configured_language(readers, capabilities, languages):
    engine, made = readers
    engine(_entry(capabilities))
    assert made == [languages]
