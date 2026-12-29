"""Wait For Download on Selenium: each finished download is taken once, oldest first; a Grid is asked for managed
downloads only when the capabilities say so; a local Chrome keeps the folder its capabilities name."""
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
    ``listings`` gives them, one listing per call (the last one repeats): names, or names with their times."""

    def __init__(self, managed=True, listings=(), files=None):
        self.managed, self.listings, self.files = managed, list(listings), files or {}
        self.asked, self.copied = None, []

    def __call__(self, command_executor, options):
        self.asked = options.to_capabilities()
        self.capabilities = {"browserName": "chrome", **({"se:downloadsEnabled": True} if self.managed else {})}
        return self

    def execute(self, command):
        assert command == "getDownloadableFiles"
        listing = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
        timed = [{"name": name, "lastModifiedTime": time} for name, time in listing.items()] if isinstance(listing, dict) else []
        return {"value": {"names": list(listing), **({"files": timed} if timed else {})}}

    def download_file(self, name, target_directory):
        self.copied.append(name)
        pathlib.Path(target_directory, name).write_text(self.files[name])

    def quit(self):
        pass


def _session(monkeypatch, grid):
    monkeypatch.setattr(selenium_driver.webdriver, "Remote", grid)
    asked = {"se:downloadsEnabled": True} if grid.managed else {}
    driver = SeleniumDriver({"url": GRID_URL, "capabilities": {"browserName": "chrome", **asked}}, Events())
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


def test_a_grid_that_lists_the_newer_file_first_still_hands_over_the_older_one(tmp_path, monkeypatch):
    grid = Grid(listings=[{"a-new.csv": 2000, "z-old.tmp": 1000, "0f8fad5b-d9cb-469f-a165-70867728950e.tmp": 500}], files={"a-new.csv": "new", "z-old.tmp": "old"})
    driver = _session(monkeypatch, grid)

    taken = [pathlib.Path(driver.wait_for_download(None, 5, str(tmp_path))).name for _ in range(2)]

    assert taken == ["z-old.tmp", "a-new.csv"]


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
    assert "se:downloadsEnabled: true" in refused.value.message
    # A Grid gives no node to a session that asks for managed downloads when none has them.
    assert "se:downloadsEnabled" not in driver.driver.asked


def _local_chrome(monkeypatch, prefs):
    monkeypatch.setattr(selenium_driver, "is_local_driver_server", lambda url: True)
    chrome = Grid(managed=False)
    monkeypatch.setattr(selenium_driver.webdriver, "Remote", chrome)
    capabilities = {"browserName": "chrome", "goog:chromeOptions": {"prefs": prefs}}
    driver = SeleniumDriver({"url": "http://127.0.0.1:9515", "capabilities": capabilities}, Events())
    driver.start_session()
    return driver, chrome.asked["goog:chromeOptions"]["prefs"]


def test_a_local_chrome_keeps_every_download_in_the_folder_its_capabilities_name(tmp_path, monkeypatch):
    exports, saved = tmp_path / "exports", tmp_path / "saved"
    exports.mkdir()
    (exports / "report-old.csv").write_text("from an earlier run")
    driver, prefs = _local_chrome(monkeypatch, {"download.default_directory": str(exports)})
    (exports / "report.csv").write_text("a,b")

    taken = driver.wait_for_download("report", 5, str(saved))
    driver.terminate()

    assert prefs["download.default_directory"] == str(exports)
    assert (pathlib.Path(taken).name, pathlib.Path(taken).read_text()) == ("report.csv", "a,b")
    assert sorted(path.name for path in exports.iterdir()) == ["report-old.csv", "report.csv"]


@pytest.mark.parametrize("unclaimed", [False, True], ids=["every download taken", "a download no wait took"])
def test_a_local_chromes_own_folder_goes_with_the_session_unless_a_download_is_left_in_it(tmp_path, monkeypatch, unclaimed):
    driver, prefs = _local_chrome(monkeypatch, {"intl.accept_languages": "fr"})
    folder = pathlib.Path(prefs["download.default_directory"])
    (folder / "report.csv").write_text("a,b")
    if not unclaimed:
        driver.wait_for_download("report", 5, str(tmp_path))
    driver.terminate()

    assert prefs["intl.accept_languages"] == "fr"
    assert folder.exists() is unclaimed
    if unclaimed:
        (folder / "report.csv").unlink()
        folder.rmdir()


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
    assert "prefs" not in grid.asked.get("goog:chromeOptions", {})
