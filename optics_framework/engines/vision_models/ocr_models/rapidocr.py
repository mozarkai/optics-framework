import numpy as np
from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TextInterface

_QUIET = {"Global.log_level": "error"}
# The recognition models RapidOCR's hub has for one language, newest first: not every language has each.
_MODELS = ((OCRVersion.PPOCRV5, ModelType.MOBILE), (OCRVersion.PPOCRV4, ModelType.MOBILE), (OCRVersion.PPOCRV4, ModelType.SERVER))


class RapidOCRHelper(TextInterface):
    """OCR with RapidOCR on onnxruntime. With no ``capabilities.language`` it reads with the multilingual models its
    wheel ships; a ``language``, such as ``en``, reads with that language's newest recognition model, which RapidOCR
    downloads once, on first use."""

    def __init__(self, config=None):
        language = ((config or {}).get("capabilities") or {}).get("language")
        self._engine = _engine_for(str(language)) if language else RapidOCR(params=_QUIET)

    def detect_text(self, input_data: np.ndarray):
        output = self._engine(input_data)
        if output.boxes is None:
            return "", []
        results = [
            ([(int(x), int(y)) for x, y in box], str(text), float(score))
            for box, text, score in zip(output.boxes, output.txts, output.scores)
        ]
        return " ".join(text for _, text, _ in results), results


def _engine_for(language: str) -> RapidOCR:
    """RapidOCR with ``language``'s recognition model. Its language alone would keep the default model, so the version
    and size of the model are named too: the newest that RapidOCR has for that language."""
    try:
        lang = LangRec(language.strip().lower())
    except ValueError:
        choices = ", ".join(sorted(each.value for each in LangRec))
        raise OpticsError(Code.E0503, message=f"rapidocr has no '{language}' language. Choose one of: {choices}.") from None
    for version, size in _MODELS:
        try:
            engine = RapidOCR(params={**_QUIET, "Rec.lang_type": lang, "Rec.ocr_version": version, "Rec.model_type": size})
            # RapidOCR loads the recognition model on the first read that finds text; load (and fetch) it now, so a
            # model the hub lacks moves on to the next one instead of failing that read. A release that loads it in
            # the constructor has no such method.
            load = getattr(engine, "_load_rec_model", None)
            if load is not None:
                load()
        except ValueError:  # RapidOCR has no such model for this language
            continue
        return engine
    raise OpticsError(Code.E0503, message=f"rapidocr has no recognition model for '{language}'.")
