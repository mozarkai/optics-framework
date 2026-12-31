"""Where a Selenium session's downloads go, and how Wait For Download takes them, as Playwright's do: the next
finished download whose file name holds the name asked for, saved under the last part of that name, numbered like
a browser's when the folder has the name already."""
import json
import pathlib
import re
import shutil
import tempfile
import time
import urllib.request
from contextlib import suppress
from typing import Any, Optional
from urllib.parse import urlsplit

from selenium.webdriver.remote.command import Command

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import execution_logger

DOWNLOAD_POLL_S = 0.2
# A file the browser still writes: Chrome's .crdownload, hidden temp file and (on Windows) <GUID>.tmp, Firefox's .part.
_PARTIAL_SUFFIXES = (".crdownload", ".part", ".download")
_CHROME_TEMP = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\.tmp", re.IGNORECASE)
_STATUS_TIMEOUT_S = 3


def _finished(name: str) -> bool:
    return not name.startswith(".") and not name.lower().endswith(_PARTIAL_SUFFIXES) and not _CHROME_TEMP.fullmatch(name)


def is_local_driver_server(server_url: str) -> bool:
    """Whether ``server_url`` is a lone driver server (chromedriver) on this machine, not a Grid: a download then
    lands in a folder Optics can read. A Grid on this machine, as the selenium/standalone image runs, has its
    browser in a container, so its ``/status`` names nodes."""
    if urlsplit(utils.server_address(server_url)).hostname != "localhost":
        return False
    url = server_url.rstrip("/") + "/status"
    if urlsplit(url).scheme not in ("http", "https"):
        return False
    try:
        with urllib.request.urlopen(url, timeout=_STATUS_TIMEOUT_S) as response:  # nosec B310 - scheme checked above
            value = json.load(response).get("value", {})
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and "nodes" not in value


class Downloads:
    """The downloads of one session. ``names`` lists the finished ones not taken yet, oldest first."""

    def names(self) -> list[str]:
        raise NotImplementedError

    def _save(self, name: str, target: pathlib.Path) -> None:
        raise NotImplementedError

    def close(self) -> None:
        """Nothing to clean up by default."""

    def wait(self, name: Optional[str], timeout_s: float, folder: str) -> str:
        deadline = time.monotonic() + timeout_s
        wanted = (name or "").casefold()
        while (found := next((n for n in self.names() if wanted in n.casefold()), None)) is None:
            if time.monotonic() >= deadline:
                seen = ", ".join(self.names()) or "none"
                raise OpticsError(Code.E0401, message=f"No download of '{name or 'any file'}' came within {timeout_s:g}s; other downloads: {seen}")
            time.sleep(DOWNLOAD_POLL_S)
        # The page names the file, so only its last part is kept, inside the folder.
        file_name = pathlib.PureWindowsPath(found).name
        if file_name in ("", ".", ".."):
            raise OpticsError(Code.E0401, message=f"The download has no usable file name: '{found}'")
        target = utils.unused_path(pathlib.Path(folder, file_name))
        target.parent.mkdir(parents=True, exist_ok=True)
        self._save(found, target)
        return str(target)


class FolderDownloads(Downloads):
    """Chrome through a chromedriver on this machine. In a folder the capabilities name, only what comes after the start
    counts, and a taken download is copied, so the folder keeps every file as without Optics. Otherwise Chrome gets a
    folder of the session's own, which a taken download is moved out of and which goes with the session, unless it
    still holds a download that no wait took."""

    def __init__(self, configured: Optional[str] = None):
        self._own = not configured
        self.folder = pathlib.Path(configured or tempfile.mkdtemp(prefix="optics-downloads-"))
        self._seen = {(path.name, changed) for changed, path in self._files()}

    def prefs(self) -> dict[str, Any]:
        return {"download.default_directory": str(self.folder), "download.prompt_for_download": False}

    def _files(self) -> list[tuple[int, pathlib.Path]]:
        if not self.folder.is_dir():
            return []
        found = []
        for path in self.folder.iterdir():
            # The browser renames and removes its temp files while the folder is read.
            with suppress(FileNotFoundError):
                if _finished(path.name) and path.is_file():
                    found.append((path.stat().st_mtime_ns, path))
        return sorted(found)

    def names(self) -> list[str]:
        return [path.name for changed, path in self._files() if (path.name, changed) not in self._seen]

    def _save(self, name: str, target: pathlib.Path) -> None:
        source = self.folder / name
        if self._own:
            shutil.move(str(source), str(target))
            return
        changed = source.stat().st_mtime_ns
        shutil.copy2(source, target)
        self._seen.add((name, changed))

    def close(self) -> None:
        if not self._own:
            return
        left = self.names()
        if left:
            execution_logger.warning("Downloads that no Wait For Download took are kept in %s: %s", self.folder, ", ".join(left))
            return
        shutil.rmtree(self.folder, ignore_errors=True)


class GridDownloads(Downloads):
    """A Selenium Grid's managed downloads (``se:downloadsEnabled``): the browser downloads on its node, and a taken
    download is copied from there. The Grid keeps every download of the session, so the taken ones are remembered."""

    def __init__(self, driver: Any):
        self._driver = driver
        self._taken: set[str] = set()

    def names(self) -> list[str]:
        return [name for name in self._listed() if _finished(name) and name not in self._taken]

    def _listed(self) -> list[str]:
        """The node's files, oldest first: it lists the names in no order, and a Grid that gives times gives them beside."""
        listing = self._driver.execute(Command.GET_DOWNLOADABLE_FILES)["value"]
        times = {file["name"]: file["lastModifiedTime"] for file in listing.get("files", ())}
        return sorted(listing["names"], key=lambda name: times.get(name, float("inf")))

    def _save(self, name: str, target: pathlib.Path) -> None:
        with tempfile.TemporaryDirectory(prefix="optics-download-") as unpacked:
            self._driver.download_file(name, unpacked)
            shutil.move(str(pathlib.Path(unpacked, pathlib.PureWindowsPath(name).name)), str(target))
        self._taken.add(name)
