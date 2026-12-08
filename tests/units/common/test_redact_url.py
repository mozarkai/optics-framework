"""A URL in a log keeps its host and port, and never takes the log call down."""
import pytest

from optics_framework.common.utils import redact_url

UNPARSABLE = "<unparsable url>"


class TestRedactUrl:
    @pytest.mark.parametrize(("url", "expected"), [
        ("https://api.example.com", "https://api.example.com"),
        ("https://api.example.com/v1/orders?token=abc", "https://api.example.com"),
        ("https://user:pass@api.example.com/v1/orders", "https://api.example.com"),
        ("http://127.0.0.1:8080/health", "http://127.0.0.1:8080"),
        ("https://api.example.com:8443?key=1", "https://api.example.com:8443"),
        ("http://[::1]:9000/x", "http://[::1]:9000"),
        ("http://[::1]/x", "http://[::1]"),
    ])
    def test_the_host_and_port_survive_while_credentials_and_path_do_not(self, url, expected):
        redacted = redact_url(url)
        assert redacted == expected
        for secret in ("user", "pass", "token", "abc", "key=1", "/v1", "/health"):
            assert secret not in redacted

    @pytest.mark.parametrize("url", ["", "http://", "://bad", "/relative/path", None, 123, b"https://x.test"])
    def test_a_url_that_is_not_one_is_named_and_never_raises(self, url):
        assert redact_url(url) == UNPARSABLE

    def test_a_port_that_is_not_a_number_does_not_raise(self):
        assert redact_url("https://user@api.example.com:notaport/x") == "https://api.example.com"
