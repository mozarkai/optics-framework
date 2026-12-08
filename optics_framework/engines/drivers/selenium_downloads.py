"""Where a Selenium session's downloads go, and how Wait For Download takes them, as Playwright's do: the next
finished download whose file name holds the name asked for, saved under the last part of that name, numbered like
a browser's when the folder has the name already."""
import json
import pathlib
import shutil
import tempfile
import time
import urllib.request
from typing import Any, Optional
from urllib.parse import urlsplit

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError

DOWNLOAD_POLL_S = 0.2
# A file the browser still writes: Chrome's .crdownload and hidden temp file, Firefox's .part.
_PARTIAL_SUFFIXES = (".crdownload", ".part", ".tmp", ".download")
_STATUS_TIMEOUT_S = 3


def _finished(name: str) -> bool:
    return not name.startswith(".") and not name.lower().endswith(_PARTIAL_SUFFIXES)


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
    """Chrome through a chromedriver on this machine downloads into a folder of the session's own; a download is
    moved out of it when taken, so the folder holds only what no wait took yet. The folder is never one the
    capabilities name, so a caller of optics serve cannot make Wait For Download read a folder of the server's."""

    def __init__(self):
        self.folder = pathlib.Path(tempfile.mkdtemp(prefix="optics-downloads-"))

    def prefs(self) -> dict[str, Any]:
        return {"download.default_directory": str(self.folder), "download.prompt_for_download": False}

    def names(self) -> list[str]:
        files = [path for path in self.folder.iterdir() if path.is_file() and _finished(path.name)]
        return [path.name for path in sorted(files, key=lambda path: path.stat().st_mtime)]

    def _save(self, name: str, target: pathlib.Path) -> None:
        shutil.move(str(self.folder / name), str(target))

    def close(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


class GridDownloads(Downloads):
    """A Selenium Grid's managed downloads (``se:downloadsEnabled``): the browser downloads on its node, and a taken
    download is copied from there. The Grid keeps every download of the session, so the taken ones are remembered."""

    def __init__(self, driver: Any):
        self._driver = driver
        self._taken: set[str] = set()

    def names(self) -> list[str]:
        return [name for name in self._driver.get_downloadable_files() if _finished(name) and name not in self._taken]

    def _save(self, name: str, target: pathlib.Path) -> None:
        with tempfile.TemporaryDirectory(prefix="optics-download-") as unpacked:
            self._driver.download_file(name, unpacked)
            shutil.move(str(pathlib.Path(unpacked, pathlib.PureWindowsPath(name).name)), str(target))
        self._taken.add(name)
