"""Capture opt-in Android screen recordings for the run artifact lifecycle."""
import base64
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from appium.webdriver.webdriver import WebDriver

from optics_framework.common.logging_config import internal_logger


@contextmanager
def _recording_timeout(driver: WebDriver):
    """Bound the optional recorder separately from the normal Appium command timeout."""
    config = driver.command_executor.client_config
    previous = config.timeout
    config.timeout = 10 if previous is None else min(previous, 10)
    try:
        yield
    finally:
        config.timeout = previous


class AndroidFailureRecording:
    def __init__(self, output_dir: str) -> None:
        self.output_dir = Path(output_dir).expanduser()
        self._directory: Path | None = None
        self._driver: WebDriver | None = None
        self._staged: list[Path] = []

    def start(self, driver: WebDriver) -> None:
        try:
            with _recording_timeout(driver):
                driver.start_recording_screen(timeLimit=180, bitRate=1_000_000)
        except Exception as exc:
            internal_logger.warning("[Appium] Could not start the failure recording: %s", exc)
        else:
            self._driver = driver

    def stop(self, *, keep: bool = True) -> None:
        driver, self._driver = self._driver, None
        if driver is None:
            return
        try:
            with _recording_timeout(driver):
                payload = driver.stop_recording_screen()
        except Exception as exc:
            internal_logger.warning("[Appium] Could not stop or export the failure recording: %s", exc)
            return
        if not keep or not payload:
            return
        if not isinstance(payload, str):
            internal_logger.warning("[Appium] Screen recording response was not encoded video")
            return
        try:
            video = base64.b64decode("".join(payload.split()), validate=True)
            if self._directory is None:
                self.output_dir.mkdir(parents=True, exist_ok=True)
                self._directory = Path(tempfile.mkdtemp(prefix="appium-recordings-", dir=self.output_dir))
            path = self._directory / f"recording-{len(self._staged) + 1}.partial"
            path.write_bytes(video)
            self._staged.append(path)
            internal_logger.info("[Appium] Staged failure recording %s", path)
        except (OSError, ValueError):
            internal_logger.warning("[Appium] Could not stage the failure recording")

    def finish(self, failed: bool) -> list[Path]:
        self.stop(keep=failed)
        paths = []
        if self._directory is None:
            return paths
        if failed:
            for staged in self._staged:
                try:
                    paths.append(staged.replace(staged.with_suffix(".mp4")))
                except OSError:
                    internal_logger.warning("[Appium] Could not publish the failure recording")
            for staged in self._directory.glob("*.partial"):
                try:
                    staged.unlink()
                except OSError:
                    internal_logger.warning("[Appium] Could not remove an incomplete failure recording")
        if not paths:
            try:
                shutil.rmtree(self._directory)
            except OSError:
                internal_logger.warning("[Appium] Could not delete the staged recording directory")
        return paths
