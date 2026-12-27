import importlib.util
import sys

# Engines that read a frame on this machine, fastest first, with the modules each one imports.
LOCAL_ENGINES = (
    ("apple_vision", ("Vision",)),
    ("windows_ocr", ("winrt.windows.media.ocr", "winrt.windows.globalization", "winrt.windows.graphics.imaging")),
    ("rapidocr", ("rapidocr", "onnxruntime")),
    ("easyocr", ("easyocr",)),
    ("pytesseract", ("pytesseract",)),
)


def _installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:  # find_spec imports a dotted name's parents, and raises when one is missing
        return False


def installed_local_engines() -> list[str]:
    return [name for name, modules in LOCAL_ENGINES if all(_installed(m) for m in modules)]


def preferred_local_engine() -> str:
    """The fastest installed engine, else the fastest one this OS can install."""
    installed = installed_local_engines()
    if installed:
        return installed[0]
    return {"darwin": "apple_vision", "win32": "windows_ocr"}.get(sys.platform, "rapidocr")
