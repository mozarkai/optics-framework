"""The RapidOCR engine's ``capabilities.language``: the model it reads with, and a language it has no model for."""
import pytest

pytest.importorskip("rapidocr")
from rapidocr import LangRec, ModelType, OCRVersion  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.vision_models.ocr_models import rapidocr as engine  # noqa: E402

QUIET = {"Global.log_level": "error"}


class Hub:
    """Stands in for RapidOCR: records the settings of each engine built, and has no model for ``missing``."""

    def __init__(self, missing=()):
        self.built, self.missing = [], set(missing)

    def __call__(self, params):
        self.built.append(params)
        if (params.get("Rec.ocr_version"), params.get("Rec.model_type")) in self.missing:
            raise ValueError("Invalid OCR configuration.")
        return object()


@pytest.fixture
def hub(monkeypatch):
    def install(missing=()):
        built = Hub(missing)
        monkeypatch.setattr(engine, "RapidOCR", lambda params: built(params))
        return built

    return install


def test_no_language_reads_with_the_models_the_wheel_ships(hub):
    built = hub()
    engine.RapidOCRHelper({"enabled": True})
    assert built.built == [QUIET]


@pytest.mark.parametrize("language", ["en", " EN "])
def test_a_language_names_its_newest_recognition_model(hub, language):
    built = hub()
    engine.RapidOCRHelper({"capabilities": {"language": language}})
    assert built.built == [
        {**QUIET, "Rec.lang_type": LangRec.EN, "Rec.ocr_version": OCRVersion.PPOCRV5, "Rec.model_type": ModelType.MOBILE}
    ]


def test_a_language_without_a_newest_model_reads_with_an_older_one(hub):
    built = hub(missing={(OCRVersion.PPOCRV5, ModelType.MOBILE)})
    engine.RapidOCRHelper({"capabilities": {"language": "japan"}})
    assert [(p["Rec.ocr_version"], p["Rec.model_type"]) for p in built.built] == [
        (OCRVersion.PPOCRV5, ModelType.MOBILE), (OCRVersion.PPOCRV4, ModelType.MOBILE)]
    assert built.built[-1]["Rec.lang_type"] == LangRec.JAPAN


def test_a_language_rapidocr_does_not_know_is_refused_with_the_choices(hub):
    built = hub()
    with pytest.raises(OpticsError) as refused:
        engine.RapidOCRHelper({"capabilities": {"language": "klingon"}})
    assert refused.value.code == Code.E0503
    assert "'klingon'" in str(refused.value)
    assert "en, eslav" in str(refused.value)
    assert built.built == []


def test_a_language_with_no_model_at_all_is_refused(hub):
    hub(missing=set(engine._MODELS))
    with pytest.raises(OpticsError) as refused:
        engine.RapidOCRHelper({"capabilities": {"language": "en"}})
    assert refused.value.code == Code.E0503
