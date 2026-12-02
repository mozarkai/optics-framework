"""The responses a capture keeps, and what a failed wait says, for every driver that can read a browser's network."""

from dataclasses import dataclass
from typing import Any, Optional

from optics_framework.common.error import Code, OpticsError


@dataclass
class CapturedResponse:
    url: str
    status: int
    handle: Any
    finished: bool = False


class ResponseStore:
    """The latest captured response for each URL pattern. A pattern matches a URL that contains it."""

    def __init__(self) -> None:
        self._latest: dict[str, Optional[CapturedResponse]] = {}

    def start(self, url_pattern: str) -> None:
        self._latest[url_pattern] = None

    def clear(self) -> None:
        self._latest.clear()

    def require(self, url_pattern: str) -> None:
        if url_pattern not in self._latest:
            raise OpticsError(
                Code.E0401,
                message=f"No capture is running for '{url_pattern}'; capture the responses before waiting for them.",
            )

    def latest(self, url_pattern: str) -> Optional[CapturedResponse]:
        return self._latest[url_pattern]

    def offer(self, response: CapturedResponse) -> None:
        for pattern in self._latest:
            if pattern in response.url:
                self._latest[pattern] = response

    def finish(self, handle: Any) -> None:
        for response in self._latest.values():
            if response is not None and response.handle == handle:
                response.finished = True


def no_response(url_pattern: str, timeout_s: float) -> OpticsError:
    return OpticsError(Code.E0401, message=f"No response from a URL with '{url_pattern}' came within {timeout_s:g}s.")


def body_unfinished(url: str, timeout_s: float) -> OpticsError:
    return OpticsError(Code.E0401, message=f"The body of the response from '{url}' did not finish within {timeout_s:g}s.")


def body_unreadable(url: str, reason: object) -> OpticsError:
    return OpticsError(Code.E0401, message=f"The body of the response from '{url}' could not be read: {reason}")
