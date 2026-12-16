"""Wait For Download on a Selenium Grid: managed downloads are asked for, each finished download is taken once, in
order, and a Grid without them is told what to turn on."""
import pathlib

import pytest

pytest.importorskip("selenium")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers import selenium as selenium_driver  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box

GRID_URL = "http://grid.test:4444/wd/hub"


class Events:
    def capture_event(self, name):
        pass


class Grid:
    """A Grid session: it echoes ``se:downloadsEnabled`` when ``managed`` and lists the node's downloads as
    ``listings`` gives them, one listing per call (the last one repeats)."""

    def __init__(self, managed=True, listings=(), files=None):
        self.managed, self.listings, self.files = managed, list(listings), files or {}
        self.asked, self.copied = None, []

    def __call__(self, command_executor, options):
        self.asked = options.to_capabilities()
        self.capabilities = {"browserName": "chrome", **({"se:downloadsEnabled": True} if self.managed else {})}
        return self

    def get_downloadable_files(self):
        return self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]

    def download_file(self, name, target_directory):
        self.copied.append(name)
        pathlib.Path(target_directory, name).write_text(self.files[name])

    def quit(self):
        pass


def _session(monkeypatch, grid):
    monkeypatch.setattr(selenium_driver.webdriver, "Remote", grid)
    driver = SeleniumDriver({"url": GRID_URL, "capabilities": {"browserName": "chrome"}}, Events())
    driver.start_session()
    return driver


def test_a_grid_hands_over_each_finished_download_once_in_order(tmp_path, monkeypatch):
    grid = Grid(listings=[
        ["draft.csv.crdownload"],
        ["draft.csv", "draft (1).csv.crdownload"],
        ["draft.csv", "draft (1).csv"],
    ], files={"draft.csv": "a,b\n1,2\n", "draft (1).csv": "a,b\n2,3\n"})
    driver = _session(monkeypatch, grid)
    folder = tmp_path / "downloads"

    first = driver.wait_for_download("DRAFT", 5, str(folder))
    second = driver.wait_for_download("draft", 5, str(folder))

    assert grid.asked["se:downloadsEnabled"] is True
    assert (pathlib.Path(first).name, pathlib.Path(second).name) == ("draft.csv", "draft (1).csv")
    assert {path.name: path.read_text() for path in folder.iterdir()} == {"draft.csv": "a,b\n1,2\n", "draft (1).csv": "a,b\n2,3\n"}
    assert grid.copied == ["draft.csv", "draft (1).csv"]


def test_a_wait_with_no_matching_download_names_the_others(tmp_path, monkeypatch):
    driver = _session(monkeypatch, Grid(listings=[["report.pdf"]]))
    folder = str(tmp_path)

    with pytest.raises(OpticsError) as missed:
        driver.wait_for_download("draft", 0, folder)

    assert missed.value.code == Code.E0401
    assert "other downloads: report.pdf" in missed.value.message


def test_a_grid_without_managed_downloads_says_how_to_turn_them_on(tmp_path, monkeypatch):
    driver = _session(monkeypatch, Grid(managed=False))
    folder = str(tmp_path)

    with pytest.raises(OpticsError) as refused:
        driver.wait_for_download(None, 1, folder)

    assert refused.value.code == Code.E0105
    assert "--enable-managed-downloads true" in refused.value.message


def test_a_local_chrome_downloads_into_a_folder_of_the_session_not_one_the_capabilities_name(tmp_path, monkeypatch):
    monkeypatch.setattr(selenium_driver, "is_local_driver_server", lambda url: True)
    grid = Grid(managed=False)
    monkeypatch.setattr(selenium_driver.webdriver, "Remote", grid)
    asked_folder = str(tmp_path / "server-files")
    capabilities = {"browserName": "chrome", "goog:chromeOptions": {"prefs": {"download.default_directory": asked_folder, "intl.accept_languages": "fr"}}}
    driver = SeleniumDriver({"url": "http://127.0.0.1:9515", "capabilities": capabilities}, Events())
    driver.start_session()

    prefs = grid.asked["goog:chromeOptions"]["prefs"]
    session_folder = pathlib.Path(prefs["download.default_directory"])
    assert session_folder != pathlib.Path(asked_folder)
    assert session_folder.is_dir()
    assert prefs["intl.accept_languages"] == "fr"
    assert "se:downloadsEnabled" not in grid.asked
    driver.terminate()
    assert not session_folder.exists()


def test_a_remote_caller_never_probes_its_server_or_downloads_into_a_local_folder(monkeypatch):
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK

    probed = []
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "grid.test:4444")
    monkeypatch.setattr(selenium_driver, "is_local_driver_server", probed.append)
    grid = Grid(managed=True, listings=[[]])
    monkeypatch.setattr(selenium_driver.webdriver, "Remote", grid)
    driver = SeleniumDriver({"url": GRID_URL, "capabilities": {"browserName": "chrome"}},
                            EventSDK(ConfigHandler(Config(remote_caller=True))))
    driver.start_session()

    assert probed == []
    assert grid.asked["se:downloadsEnabled"] is True
    assert "prefs" not in grid.asked.get("goog:chromeOptions", {})
