"""Apple Vision reads the languages config.yaml names, or refuses the ones it cannot read."""
import numpy as np
import pytest

pytest.importorskip("Vision")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.vision_models.ocr_models.apple_vision import AppleVisionHelper  # noqa: E402


def _japanese_screen():
    from PIL import Image, ImageDraw, ImageFont

    try:
        font = ImageFont.truetype("/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc", 60)
    except OSError:
        pytest.skip("no Japanese system font")
    image = Image.new("RGB", (600, 160), "white")
    ImageDraw.Draw(image).text((20, 40), "ログインする", font=font, fill="black")
    return np.array(image)[:, :, ::-1].copy()


@pytest.mark.parametrize("languages", ["ja-JP", ["ja-JP"], ["ja_jp"]], ids=["string", "list", "underscore-lowercase"])
def test_reads_the_language_config_names(languages):
    ocr = AppleVisionHelper({"capabilities": {"languages": languages}})
    assert "ログイン" in ocr.detect_text(_japanese_screen())[0]


@pytest.mark.parametrize(
    "capabilities, refused",
    [
        ({"languages": ["jp"]}, "jp"),
        ({"languages": ["en-US", "klingon"]}, "klingon"),
        ({"languages": ["ja-JP"], "recognition_level": "fast"}, "ja-JP"),
    ],
    ids=["unknown", "one-of-two-unknown", "not-in-fast-level"],
)
def test_refuses_a_language_it_cannot_read(capabilities, refused):
    with pytest.raises(OpticsError) as caught:
        AppleVisionHelper({"capabilities": capabilities})
    assert caught.value.code == Code.E0501
    assert repr(refused) in caught.value.message
    assert "en-US" in caught.value.message
