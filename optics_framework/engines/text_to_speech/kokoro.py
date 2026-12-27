"""Words to speech with the Kokoro model inside this process, on any system."""
import hashlib
import os
import tempfile
import threading
from typing import Any, Optional

import numpy as np
import requests

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_home import optics_home
from optics_framework.common.speech_interface import TextToSpeechInterface

try:
    from kokoro_onnx import Kokoro as KokoroModel
    _import_error: Optional[ImportError] = None
except ImportError as error:  # pragma: no cover - the engine reports the missing extra when it is built
    KokoroModel = None
    _import_error = error

RELEASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
# The int8 model is a third of the size of the float model, and a recogniser hears the same words from both.
MODEL = ("kokoro-v1.0.int8.onnx", "6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb")
VOICES = ("voices-v1.0.bin", "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d")
# The first letter of a Kokoro voice names its language.
LANGUAGES = {"a": "en-us", "b": "en-gb", "e": "es", "f": "fr-fr", "h": "hi", "i": "it", "j": "ja", "p": "pt-br", "z": "cmn"}
DEFAULT_VOICE = "af_heart"
DOWNLOAD_TIMEOUT_S = 60
_models: dict[str, Any] = {}
_lock = threading.Lock()


def _download(name: str, sha256: str) -> str:
    """The model file in the optics folder; a file that is not there yet is downloaded once and checked."""
    folder = os.path.join(optics_home(), "kokoro")
    path = os.path.join(folder, name)
    if os.path.exists(path):
        return path
    os.makedirs(folder, exist_ok=True)
    internal_logger.info("kokoro: downloading %s to %s", name, folder)
    digest = hashlib.sha256()
    # A file of its own for each download, so two processes that start together do not write into one file.
    part = tempfile.NamedTemporaryFile(dir=folder, suffix=".part", delete=False)
    try:
        with part, requests.get(f"{RELEASE}/{name}", stream=True, timeout=DOWNLOAD_TIMEOUT_S) as reply:
            reply.raise_for_status()
            for block in reply.iter_content(1 << 20):
                digest.update(block)
                part.write(block)
        if digest.hexdigest() != sha256:
            raise ValueError(f"{name} does not have the expected SHA-256")
        os.replace(part.name, path)
    finally:
        if os.path.exists(part.name):
            os.remove(part.name)
    return path


def _model() -> Any:
    """One model for the process, which every session shares."""
    with _lock:
        if MODEL[0] not in _models:
            try:
                _models[MODEL[0]] = KokoroModel(_download(*MODEL), _download(*VOICES))
            except Exception as error:  # noqa: BLE001 - a download or a load fails for many causes that are one to the user
                raise OpticsError(Code.E0501, message="kokoro could not load its model", cause=error) from error
        return _models[MODEL[0]]


class Kokoro(TextToSpeechInterface):
    def __init__(self, config: Optional[dict] = None) -> None:
        if KokoroModel is None:
            raise OpticsError(
                Code.E0501,
                message="The kokoro speech engine needs the kokoro-onnx package; install it with: optics setup --install kokoro",
                cause=_import_error,
            )
        capabilities = (config or {}).get("capabilities") or {}
        if capabilities.get("language", LANGUAGES["a"]) not in LANGUAGES.values():
            raise OpticsError(Code.E0501, message=f"kokoro: language is one of {', '.join(LANGUAGES.values())}, and it is '{capabilities['language']}'")
        self._model: Any = _model()
        self._voice: str = capabilities.get("voice", DEFAULT_VOICE)
        if not isinstance(self._voice, str) or self._voice not in self._model.voices:
            raise OpticsError(Code.E0501, message=f"kokoro: voice is one of {', '.join(self._model.voices.files)}, and it is '{self._voice}'")
        self._language: str = capabilities.get("language", LANGUAGES[self._voice[0]])

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        try:
            samples, rate = self._model.create(text, voice=self._voice, lang=self._language)
        except Exception as error:  # noqa: BLE001 - the model's runtime raises errors of its own that share no base class
            raise OpticsError(Code.E0801, message="kokoro did not make the speech", cause=error) from error
        return samples, rate
