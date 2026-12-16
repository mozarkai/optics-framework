"""What the Android emulator journeys share: the Appium server they drive and adb on the emulator they name."""
import os
import subprocess  # nosec

APPIUM_URL = os.environ.get("OPTICS_E2E_APPIUM_URL", "http://127.0.0.1:4723")


def adb(serial, *args):
    """Run adb on one device and return what it prints."""
    return subprocess.run(["adb", "-s", serial, *args], capture_output=True, text=True, check=True).stdout  # nosec
