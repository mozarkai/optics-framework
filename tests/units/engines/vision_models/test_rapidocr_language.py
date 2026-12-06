"""The RapidOCR engine's ``capabilities.language``: the model it reads with, and a language it has no model for."""
import pytest

pytest.importorskip("rapidocr")
from rapidocr import LangRec, ModelType, OCRVersion  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.vision_models.ocr_models import rapidocr as engine  # noqa: E402

QUIET = {"Global.log_level": "error"}


class Hub:
    """Stands in for RapidOCR: records the settings of each engine built, and has no model for ``missing``. As
    RapidOCR 3.10 does, an engine looks its recognition model up on its first load; an ``eager`` hub, as an earlier
    release, looks it up when it builds the engine."""

    def __init__(self, missing=(), eager=False):
        self.built, self.loaded, self.missing, self.eager = [], [], set(missing), eager

    def __call__(self, params):
        self.built.append(params)
        lacking = (params.get("Rec.ocr_version"), params.get("Rec.model_type")) in self.missing
        if self.eager:
            if lacking:
                raise ValueError("Invalid OCR configuration.")
            return object()
        return Lazy(self, params, lacking)


class Lazy:
    def __init__(self, hub, params, lacking):
        self.hub, self.params, self.lacking = hub, params, lacking

    def _load_rec_model(self):
        self.hub.loaded.append(self.params)
        if self.lacking:
            raise ValueError("Invalid OCR configuration.")


@pytest.fixture
def hub(monkeypatch):
    def install(missing=(), eager=False):
        built = Hub(missing, eager)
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


@pytest.mark.parametrize("eager", [False, True], ids=["model loaded on first read", "model loaded when built"])
def test_a_language_without_a_newest_model_reads_with_an_older_one(hub, eager):
    built = hub(missing={(OCRVersion.PPOCRV5, ModelType.MOBILE)}, eager=eager)
    engine.RapidOCRHelper({"capabilities": {"language": "japan"}})
    assert [(p["Rec.ocr_version"], p["Rec.model_type"]) for p in built.built] == [
        (OCRVersion.PPOCRV5, ModelType.MOBILE), (OCRVersion.PPOCRV4, ModelType.MOBILE)]
    assert built.built[-1]["Rec.lang_type"] == LangRec.JAPAN


def test_the_chosen_model_is_loaded_before_the_first_read(hub):
    built = hub()
    engine.RapidOCRHelper({"capabilities": {"language": "en"}})
    assert built.loaded == built.built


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
