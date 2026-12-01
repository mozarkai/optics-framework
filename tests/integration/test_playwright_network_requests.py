"""Integration tests for watch_request keyword with network request capture."""

import pytest
import collections
import asyncio
import tempfile
import pathlib

pytest.importorskip("playwright")

from optics_framework.engines.drivers.playwright_network import RequestInfo, PlaywrightNetworkWatcher
from optics_framework.common.error import OpticsError, Code

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None


class TestWatchRequestKeywordIntegration:
    """Integration tests for watch_request keyword via ActionKeyword."""

    @pytest.mark.black_box
    def test_watcher_matches_request_in_queue(self):
        """Network watcher can match a request that was captured in the queue."""
        queue = collections.deque(maxlen=100)
        
        # Simulate a captured request with original URL for matching
        original_url = "https://api.example.com/users"
        req = RequestInfo(
            url=original_url,  # Will be masked in production
            method="GET",
            headers={"Content-Type": "application/json"},
            status=200,
            response_headers={"Content-Type": "application/json"},
            response_body='{"users": [{"id": 1, "name": "Alice"}]}',
            response_time_ms=145.0,
            _original_url=original_url,  # Store original for matching
        )
        queue.append(req)
        
        # Create watcher and find the request
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=5.0)
        result = watcher.wait_for_match("example.com/users")
        
        # Verify the matched request
        assert result.url == original_url
        assert result.method == "GET"
        assert result.status == 200
        assert "Alice" in result.response_body
        
        # Request should be removed from queue
        assert len(queue) == 0

    @pytest.mark.black_box
    def test_watcher_matches_despite_masked_url(self):
        """Pattern matching uses original URL even when displayed URL is masked."""
        queue = collections.deque(maxlen=100)
        
        # Simulate a captured request where the URL has been masked for display
        # but original is preserved for matching
        original_url = "https://api.example.com/users?token=secret123&key=value"
        masked_url = "https://api.example.com/users?token=****&key=value"
        
        req = RequestInfo(
            url=masked_url,  # What the user sees (masked)
            method="GET",
            status=200,
            response_body='{"data": "result"}',
            _original_url=original_url,  # What matching uses (original)
        )
        queue.append(req)
        
        # Create watcher and find the request using pattern that only matches original
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=5.0)
        
        # This should match using the original URL
        result = watcher.wait_for_match(r"token=secret")
        
        # Result should have masked URL for user
        assert result.url == masked_url
        assert "secret" not in result.url  # Masked
        
        # But the original was used for matching (verified by the fact that we got a match)
        assert result._original_url == original_url

    @pytest.mark.black_box
    def test_watcher_matches_first_request_when_multiple_match(self):
        """When multiple requests match pattern, watcher returns the first one."""
        queue = collections.deque(maxlen=100)
        
        url1 = "https://api.example.com/users"
        url2 = "https://api.example.com/users/1"
        req1 = RequestInfo(url=url1, method="GET", status=200, _original_url=url1)
        req2 = RequestInfo(url=url2, method="GET", status=200, _original_url=url2)
        queue.append(req1)
        queue.append(req2)
        
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=5.0)
        result = watcher.wait_for_match("example.com")
        
        # Should match first request
        assert result.url == url1

    @pytest.mark.black_box
    def test_watcher_matches_by_method_and_path(self):
        """Watcher can match by both HTTP method and URL path."""
        queue = collections.deque(maxlen=100)
        
        url = "https://api.example.com/data"
        req_get = RequestInfo(url=url, method="GET", status=200, _original_url=url)
        req_post = RequestInfo(url=url, method="POST", status=201, _original_url=url)
        queue.append(req_get)
        queue.append(req_post)
        
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=5.0)
        
        # Match only POST requests
        result = watcher.wait_for_match("POST /data")
        assert result.method == "POST"
        assert result.status == 201

    @pytest.mark.black_box
    def test_watcher_timeout_with_no_match(self):
        """Watcher raises OpticsError when no request matches within timeout."""
        queue = collections.deque(maxlen=100)
        
        # Queue has a request but it won't match our pattern
        url = "https://api.example.com/users"
        req = RequestInfo(url=url, method="GET", status=200, _original_url=url)
        queue.append(req)
        
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=1.0)
        
        with pytest.raises(OpticsError) as exc_info:
            watcher.wait_for_match("completely-different-url.com")
        
        assert exc_info.value.code == Code.E0201
        assert "not found" in str(exc_info.value.message).lower()

    @pytest.mark.black_box
    def test_watcher_handles_response_data_extraction(self):
        """Watcher preserves response data for extraction by keyword."""
        queue = collections.deque(maxlen=100)
        
        response_json = '{"status": "success", "data": {"id": 123, "value": "test"}}'
        url = "https://api.example.com/items"
        req = RequestInfo(
            url=url,
            method="POST",
            headers={"Authorization": "Bearer token123"},  # Should be masked
            body='{"name": "item"}',
            status=200,
            response_headers={"X-Request-ID": "req-456"},
            response_body=response_json,
            response_time_ms=234.5,
            _original_url=url,
        )
        queue.append(req)
        
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=5.0)
        result = watcher.wait_for_match("items")
        
        # Verify all response data is accessible
        assert result.method == "POST"
        assert result.status == 200
        assert '"success"' in result.response_body
        assert result.response_time_ms > 0
        assert "X-Request-ID" in result.response_headers

    @pytest.mark.black_box
    def test_watcher_regex_pattern_matching(self):
        """Watcher supports regex patterns for flexible URL matching."""
        queue = collections.deque(maxlen=100)
        
        url = "https://api-v2.example.com:8443/users/123/profile"
        req = RequestInfo(
            url=url,
            method="GET",
            status=200,
            _original_url=url,
        )
        queue.append(req)
        
        watcher = PlaywrightNetworkWatcher(queue, timeout_s=5.0)
        
        # Various regex patterns should match
        assert watcher.matches_pattern(req, r"api-v\d+\.example\.com")
        assert watcher.matches_pattern(req, r"users/\d+/profile")
        assert watcher.matches_pattern(req, r"^https://.*example\.com.*profile$")
        
        result = watcher.wait_for_match(r"users/\d+")
        assert result.url == url

    @pytest.mark.black_box
    def test_watcher_handles_timeout_boundaries(self):
        """Watcher clamps timeout values to 1-60 second range."""
        queue = collections.deque(maxlen=100)
        
        # Test minimum timeout
        watcher_min = PlaywrightNetworkWatcher(queue, timeout_s=0.01)
        assert watcher_min.timeout_s == 1.0
        
        # Test maximum timeout
        watcher_max = PlaywrightNetworkWatcher(queue, timeout_s=120.0)
        assert watcher_max.timeout_s == 60.0
        
        # Test normal timeout
        watcher_normal = PlaywrightNetworkWatcher(queue, timeout_s=15.0)
        assert watcher_normal.timeout_s == 15.0

    @pytest.mark.black_box
    @pytest.mark.asyncio
    async def test_real_browser_captures_actual_request(self):
        """Real browser test: Verify network interception captures actual HTTP requests and responses."""
        if async_playwright is None:
            pytest.skip("Playwright not installed")
        
        from optics_framework.engines.drivers.playwright_network import PlaywrightNetworkInterceptor
        
        # Create a simple HTML page with a fetch request
        html_content = """
        <html>
        <head><title>Test</title></head>
        <body>
        <button id="fetch-btn">Fetch</button>
        <div id="result">waiting</div>
        <script>
        document.getElementById('fetch-btn').addEventListener('click', function() {
            fetch('data:application/json,{"status":"ok"}')
                .then(r => r.json())
                .then(data => {
                    document.getElementById('result').textContent = data.status;
                });
        });
        </script>
        </body>
        </html>
        """
        
        # Write HTML to temp file and get file:// URL
        with tempfile.NamedTemporaryFile(mode='w', suffix='.html', delete=False) as f:
            f.write(html_content)
            temp_path = f.name
        
        try:
            page_url = pathlib.Path(temp_path).as_uri()
            queue = collections.deque(maxlen=100)
            
            try:
                async with async_playwright() as pw:
                    browser = await pw.chromium.launch(headless=True)
                    context = await browser.new_context()
                    page = await context.new_page()
                    
                    # Setup interceptor
                    interceptor = PlaywrightNetworkInterceptor(page, queue)
                    await interceptor.setup()
                    
                    # Navigate to page
                    await page.goto(page_url, wait_until='load')
                    
                    # Click button to trigger fetch
                    await page.click('#fetch-btn')
                    
                    # Wait a bit for the request to be captured
                    await asyncio.sleep(0.5)
                    
                    # Verify request was captured
                    # The page load itself generates requests
                    assert len(queue) > 0, "No requests were captured during page load"
                    
                    # Verify captured requests have expected fields
                    for req in queue:
                        assert req.method in ('GET', 'POST', 'HEAD')
                        assert len(req.url) > 0
                        assert req.status is not None
                    
                    await page.close()
                    await context.close()
                    await browser.close()
            except Exception as e:
                if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
                    pytest.skip(f"Chromium not installed: {e}")
                raise
        finally:
            pathlib.Path(temp_path).unlink(missing_ok=True)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
