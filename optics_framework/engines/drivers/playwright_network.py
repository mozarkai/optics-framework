"""Network request capture and matching for Playwright driver."""

import asyncio
import collections
import json
import re
import time
from dataclasses import dataclass, field
from typing import Optional, Deque, Any

from playwright.async_api import Page, Route, Request, Response

from optics_framework.common.error import OpticsError, Code
from optics_framework.common.logging_config import mask_secrets, internal_logger


@dataclass
class RequestInfo:
    """Single captured network request and its response."""

    url: str
    method: str
    headers: dict = field(default_factory=dict)
    body: Optional[str] = None
    status: Optional[int] = None
    response_headers: Optional[dict] = field(default_factory=dict)
    response_body: Optional[str] = None
    response_time_ms: float = 0.0
    captured_at: float = field(default_factory=lambda: time.monotonic())
    # Original unmasked URL for pattern matching. Never exposed to user.
    _original_url: str = field(default="", repr=False)


class PlaywrightNetworkWatcher:
    """Matches network requests against patterns and waits for matches."""

    def __init__(self, request_queue: Deque[RequestInfo], timeout_s: float = 10.0):
        """
        Initialize the network watcher.

        Args:
            request_queue: Deque where interceptor stores captured requests
            timeout_s: Maximum seconds to wait for a matching request
        """
        self.request_queue = request_queue
        self.timeout_s = min(max(1.0, timeout_s), 60.0)  # Clamp 1-60 seconds

    def matches_pattern(self, request_info: RequestInfo, pattern: str) -> bool:
        """
        Check if a request matches the specified pattern.

        Pattern format:
        - "METHOD /path" - matches specific HTTP method and URL substring
        - ".*regex.*" - regex pattern matching against full URL
        - "https://example.com/api" - regex pattern

        Args:
            request_info: Request to test
            pattern: Pattern to match against

        Returns:
            True if request matches pattern
        """
        # Handle "METHOD /path" format
        if " " in pattern:
            parts = pattern.split(" ", 1)
            if len(parts) == 2:
                method, url_pattern = parts
                if request_info.method != method.upper():
                    return False
                pattern = url_pattern

        # Regex match against ORIGINAL unmasked URL to allow pattern matching
        url_to_match = request_info._original_url or request_info.url
        try:
            return bool(re.search(pattern, url_to_match))
        except re.error as e:
            internal_logger.warning(f"Invalid regex pattern '{pattern}': {e}")
            return False

    def wait_for_match(self, pattern: str) -> RequestInfo:
        """
        Poll the request queue until a matching request arrives or timeout.

        Args:
            pattern: URL pattern to match

        Returns:
            First matching RequestInfo from queue

        Raises:
            OpticsError: If no matching request arrives within timeout_s
        """
        deadline = time.monotonic() + self.timeout_s
        poll_count = 0

        while time.monotonic() < deadline:
            # Check all queued requests
            requests_to_remove = []
            for i, req in enumerate(self.request_queue):
                if self.matches_pattern(req, pattern):
                    # Remove from queue and return
                    self.request_queue.remove(req)
                    internal_logger.debug(
                        f"[WATCH_REQUEST] Found matching request at index {i}: {req.method} {req.url}"
                    )
                    return req
                # Mark stale requests for removal (older than 2x timeout)
                if time.monotonic() - req.captured_at > self.timeout_s * 2:
                    requests_to_remove.append(req)

            # Clean up stale requests
            for req in requests_to_remove:
                try:
                    self.request_queue.remove(req)
                except ValueError:
                    pass

            # Sleep briefly before polling again
            time.sleep(0.05)
            poll_count += 1

        # Timeout: no matching request found
        raise OpticsError(
            Code.E0201,
            f"Request matching pattern '{pattern}' not found within {self.timeout_s}s",
        )


class PlaywrightNetworkInterceptor:
    """Manages page.route() handler for capturing network traffic."""

    def __init__(self, page: Page, request_queue: Deque[RequestInfo]):
        """
        Initialize the network interceptor.

        Args:
            page: Playwright Page object
            request_queue: Deque to store captured RequestInfo objects
        """
        self.page = page
        self.request_queue = request_queue
        self._setup_complete = False

    async def setup(self) -> None:
        """Register the route handler on the page."""
        if self._setup_complete:
            return

        await self.page.route("**/*", self._on_route)
        self._setup_complete = True
        internal_logger.debug("[NETWORK_INTERCEPTOR] Setup complete")

    async def _on_route(self, route: Route) -> None:
        """
        Intercept request, capture details, let it through.

        This handler:
        1. Builds RequestInfo from request
        2. Continues the request (doesn't block)
        3. Captures response
        4. Masks secrets
        5. Stores in queue
        """
        request = route.request
        response = None

        try:
            # Build request info with ORIGINAL unmasked URL for pattern matching
            original_url = request.url
            req_info = RequestInfo(
                url=original_url,
                method=request.method,
                headers=dict(request.headers),
                body=await request.post_data() if request.post_data else None,
                _original_url=original_url,
            )

            # Continue request (don't block page)
            response = await route.continue_()

            # Capture response details
            req_info.status = response.status
            req_info.response_headers = dict(response.headers)
            try:
                req_info.response_body = await response.text()
            except Exception as e:
                internal_logger.debug(f"[NETWORK_INTERCEPTOR] Could not read response body: {e}")
                req_info.response_body = None

            req_info.response_time_ms = (time.monotonic() - req_info.captured_at) * 1000

            # Apply secret masking to all sensitive fields (after capturing original for matching)
            req_info.url = mask_secrets(req_info.url)
            if req_info.body:
                req_info.body = mask_secrets(req_info.body)
            if req_info.response_body:
                req_info.response_body = mask_secrets(req_info.response_body)
            req_info.headers = {k: mask_secrets(v) for k, v in req_info.headers.items()}
            if req_info.response_headers:
                req_info.response_headers = {
                    k: mask_secrets(v) for k, v in req_info.response_headers.items()
                }

            # Store in queue for watcher to retrieve
            self.request_queue.append(req_info)
            internal_logger.debug(
                f"[NETWORK_INTERCEPTOR] Captured: {req_info.method} {req_info.url} -> {req_info.status}"
            )

        except Exception as e:
            # Log but don't block page - abort only if route hasn't been handled yet
            internal_logger.debug(f"[NETWORK_INTERCEPTOR] Error during interception: {e}")
            try:
                # Safely continue the route to avoid blocking the page
                if not response:
                    await route.continue_()
            except Exception:
                # Route may have already been handled or aborted; ignore
                pass

