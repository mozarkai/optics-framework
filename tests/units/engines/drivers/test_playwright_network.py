"""Unit tests for Playwright network request capture."""

import time
import pytest
import re
import collections
from optics_framework.engines.drivers.playwright_network import (
    RequestInfo,
    PlaywrightNetworkWatcher,
    PlaywrightNetworkInterceptor,
)
from optics_framework.common.error import OpticsError, Code


class TestRequestInfo:
    """Test RequestInfo dataclass."""

    def test_request_info_creation(self):
        """RequestInfo can be created with required fields."""
        req = RequestInfo(
            url="https://example.com/api/users",
            method="GET",
            headers={"User-Agent": "test"},
        )
        assert req.url == "https://example.com/api/users"
        assert req.method == "GET"
        assert req.status is None
        assert req.response_body is None

    def test_request_info_defaults(self):
        """RequestInfo defaults are set correctly."""
        req = RequestInfo(url="http://test", method="POST")
        assert req.headers == {}
        assert req.body is None
        assert req.status is None
        assert req.response_time_ms == 0.0
        assert req.captured_at > 0


class TestPlaywrightNetworkWatcher:
    """Test PlaywrightNetworkWatcher pattern matching and polling."""

    def test_watcher_creation(self):
        """Watcher can be created with queue and timeout."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=15.0)
        # Clamp to 60s max
        assert watcher.timeout_s == 15.0

    def test_timeout_clamped_to_max(self):
        """Timeout is clamped to 60 seconds maximum."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=120.0)
        assert watcher.timeout_s == 60.0

    def test_timeout_clamped_to_min(self):
        """Timeout is clamped to 1 second minimum."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=0.1)
        assert watcher.timeout_s == 1.0

    def test_matches_pattern_exact_url(self):
        """matches_pattern matches exact URL substring."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue)
        
        req = RequestInfo(url="https://example.com/api/users", method="GET")
        assert watcher.matches_pattern(req, "example.com/api")
        assert watcher.matches_pattern(req, "users")
        assert not watcher.matches_pattern(req, "notfound")

    def test_matches_pattern_regex(self):
        """matches_pattern matches regex patterns."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue)
        
        req = RequestInfo(url="https://example.com/api/v1/users/123", method="GET")
        assert watcher.matches_pattern(req, r".*api/v\d+.*")
        assert watcher.matches_pattern(req, r"\d+")
        assert not watcher.matches_pattern(req, r"v2")

    def test_matches_pattern_method_and_url(self):
        """matches_pattern handles 'METHOD /path' format."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue)
        
        req = RequestInfo(url="https://example.com/api/users", method="GET")
        assert watcher.matches_pattern(req, "GET /api")
        assert not watcher.matches_pattern(req, "POST /api")

    def test_matches_pattern_invalid_regex(self):
        """matches_pattern handles invalid regex gracefully."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue)
        
        req = RequestInfo(url="https://example.com/api", method="GET")
        # Invalid regex should return False, not crash
        assert not watcher.matches_pattern(req, "[invalid")

    def test_wait_for_match_immediate(self):
        """wait_for_match returns immediately if matching request is in queue."""
        queue = collections.deque(maxlen=100)
        req = RequestInfo(url="https://example.com/api/users", method="GET", status=200)
        queue.append(req)
        
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=10.0)
        result = watcher.wait_for_match("example.com")
        
        assert result.url == req.url
        assert result.status == 200
        assert len(queue) == 0  # Request removed from queue

    def test_wait_for_match_timeout(self):
        """wait_for_match raises OpticsError on timeout."""
        queue = collections.deque(maxlen=100)
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=0.1)
        
        with pytest.raises(OpticsError) as exc_info:
            watcher.wait_for_match("nonexistent")
        
        assert exc_info.value.code == Code.E0201
        assert "not found" in str(exc_info.value.message).lower()

    def test_wait_for_match_cleans_stale(self):
        """wait_for_match removes stale requests and re-raises timeout error."""
        queue = collections.deque(maxlen=100)
        # Create a request that's so old it exceeds 2x the minimum 1-second timeout
        old_req = RequestInfo(url="https://old.com", method="GET", status=200)
        old_req.captured_at = time.monotonic() - 10  # 10 seconds old
        queue.append(old_req)
        
        # Use minimum timeout (clamped to 1.0s)
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=0.1)  # Will be clamped to 1.0s
        
        # Try to find a different request - the old one should be cleaned up
        try:
            watcher.wait_for_match("different.com")
            assert False, "Should have timed out"
        except OpticsError as e:
            assert e.code == Code.E0201
            # After cleanup, queue should be empty
            assert len(queue) == 0

    def test_wait_for_match_first_match_wins(self):
        """wait_for_match returns first matching request."""
        queue = collections.deque(maxlen=100)
        req1 = RequestInfo(url="https://example.com/api/first", method="GET", status=200)
        req2 = RequestInfo(url="https://example.com/api/second", method="GET", status=201)
        queue.append(req1)
        queue.append(req2)
        
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=10.0)
        result = watcher.wait_for_match("api")
        
        assert result.url == req1.url
        assert result.status == 200


class TestPlaywrightNetworkInterceptor:
    """Test PlaywrightNetworkInterceptor setup and routing."""

    @pytest.mark.asyncio
    async def test_interceptor_creation(self):
        """Interceptor can be created with page and queue."""
        # Mock page object (we won't actually use Playwright in unit tests)
        class MockPage:
            async def route(self, pattern, handler):
                pass
        
        queue = collections.deque(maxlen=100)
        page = MockPage()
        interceptor = PlaywrightNetworkInterceptor(page, queue)
        
        assert interceptor.page is page
        assert interceptor.request_queue is queue
        assert not interceptor._setup_complete

    @pytest.mark.asyncio
    async def test_interceptor_setup(self):
        """Interceptor setup registers route handler."""
        class MockPage:
            def __init__(self):
                self.routes = []
            
            async def route(self, pattern, handler):
                self.routes.append((pattern, handler))
        
        queue = collections.deque(maxlen=100)
        page = MockPage()
        interceptor = PlaywrightNetworkInterceptor(page, queue)
        
        await interceptor.setup()
        
        assert interceptor._setup_complete
        assert len(page.routes) == 1
        assert page.routes[0][0] == "**/*"

    @pytest.mark.asyncio
    async def test_interceptor_setup_idempotent(self):
        """Interceptor setup can be called multiple times safely."""
        class MockPage:
            def __init__(self):
                self.routes = []
            
            async def route(self, pattern, handler):
                self.routes.append((pattern, handler))
        
        queue = collections.deque(maxlen=100)
        page = MockPage()
        interceptor = PlaywrightNetworkInterceptor(page, queue)
        
        await interceptor.setup()
        await interceptor.setup()  # Second call
        
        # Should only register once
        assert len(page.routes) == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
