"""Assert speech played by Android's MediaPlayer, with no sound input on the host."""
import os
import shutil
import sys
import wave

import pytest

from optics_framework.common.error import OpticsError
from optics_framework.common.factories import TextToSpeechFactory
from optics_framework.optics import Optics
from tests.integration.android_emulator import APPIUM_URL, adb


@pytest.mark.black_box
@pytest.mark.skipif(not os.getenv("OPTICS_E2E_EMULATOR_AUDIO"), reason="requires the checkout APK and emulator gRPC token")
def test_android_receipt(tmp_path, emulator):
    engine = "system_voice" if sys.platform == "darwin" and shutil.which("say") else "kokoro"
    voice = TextToSpeechFactory.get_driver([{engine: {}}]).instances[0]
    samples, rate = voice.synthesize("Thank you. Your payment was successful.")
    receipt = tmp_path / "receipt.wav"
    with wave.open(str(receipt), "wb") as audio:
        audio.setparams((1, 2, rate, 0, "NONE", ""))
        audio.writeframes((samples.clip(-1, 1) * 32767).astype("<i2").tobytes())

    folder = "/sdcard/Android/data/org.optics.checkout/files"
    adb(emulator, "shell", "mkdir", "-p", folder)
    adb(emulator, "push", str(receipt), folder + "/receipt.wav")
    optics = Optics()
    try:
        optics.setup(config={
            "driver_sources": [{"appium": {"enabled": True, "url": APPIUM_URL, "capabilities": {
                "platformName": "Android", "automationName": "UiAutomator2", "udid": emulator,
                "appPackage": "org.optics.checkout", "appActivity": ".CheckoutActivity", "noReset": True,
                "forceAppLaunch": True,
            }}}],
            "elements_sources": [{"appium_find_element": {"enabled": True}}],
            "audio_sources": [{"android_playback": {"enabled": True}}],
            "speech_to_text": [{"faster_whisper": {"enabled": True, "capabilities": {"language": "en"}}}],
            "execution_output_path": str(tmp_path / "out"),
        })
        optics.launch_app()
        # Start playback after the session is listening, independently of emulator touch delivery.
        adb(emulator, "shell", "am", "start", "-W", "-n", "org.optics.checkout/.CheckoutActivity", "--ez", "playReceipt", "true")
        optics.assert_speech("payment")
        with pytest.raises(OpticsError, match="E0207"):
            optics.assert_speech("declined", timeout="1", last="10")
    finally:
        try:
            adb(emulator, "shell", "rm", "-f", folder + "/receipt.wav")
        finally:
            optics.quit()
