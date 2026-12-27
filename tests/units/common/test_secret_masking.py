import contextvars
import json
import logging
from types import SimpleNamespace

import pytest

from optics_framework.common.events import Event, EventStatus, redact_event
from optics_framework.common.logging_config import SecretMaskingFilter, mask_log_secrets, mask_secrets, register_secret
from optics_framework.engines.drivers.appium import Appium
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource


@pytest.mark.parametrize(
    "caps",
    [
        {"platformName": "TizenTV"},
        {"platformName": "iOS", "browserName": "Safari"},
    ],
    ids=["tizen_tv_web", "ios_safari_web"],
)
@pytest.mark.parametrize("source_cls", [AppiumPageSource, AppiumFindElement], ids=["page_source", "find_element"])
def test_appium_web_page_source_masks_typed_password(caps, source_cls):
    html = '<html><body><input id="pw" type="password" value="Hunter2"></body></html>'
    field = ["input", {"id": "pw", "type": "password", "value": "Hunter2"}, [0, 0, 300, 40], False, []]
    tv_snapshot = json.dumps(["html", {}, None, False, [["body", {}, None, False, [field]]]])
    wrapper = Appium.__new__(Appium)
    wrapper.capabilities = caps
    wrapper.driver = SimpleNamespace(capabilities=caps, page_source=html, execute_script=lambda _script: tv_snapshot)

    source = source_cls(driver=wrapper)
    returned, _ = source.get_page_source()
    assert "Hunter2" not in returned
    assert "****" in returned


def test_redaction_keeps_lookup_times_valid_json_when_a_secret_matches_its_digits():
    secrets = set()
    register_secret(secrets, "password", "12.5")
    event = Event(
        entity_type="keyword",
        entity_id="step-1",
        name="Press Element",
        status=EventStatus.RUNNING,
        extra={"lookup_times": json.dumps({"Element": 12.5})},
    )

    redacted = redact_event(event)

    assert json.loads(redacted.extra["lookup_times"]) == {"Element": 12.5}


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://u:pa#ss@hub.example.com/wd/hub", "https://u:****@hub.example.com/wd/hub"),
        ("https://hub.example.com/wd/hub?api_key=rawkey&page=1", "https://hub.example.com/wd/hub?api_key=****&page=1"),
        ("https://hub.example.com/wd/hub?token=alpha;omega", "https://hub.example.com/wd/hub?token=****"),
        # An OAuth implicit flow returns the token in the fragment.
        ("https://app.example.com/cb#access_token=ya29.a0Af&expires_in=3600", "https://app.example.com/cb#access_token=****&expires_in=3600"),
        # Another parameter's value is searched too, and a secret's value runs to the next & or #, ? and = included.
        ("https://h/#tab=1?token=rawtok", "https://h/#tab=1?token=****"),
        ("https://h/?password=p?ss=word&page=1", "https://h/?password=****&page=1"),
        ("https://h/?%74oken=rawtok&page=1", "https://h/?%74oken=****&page=1"),
        # A plural that also counts or lists ordinary things names no secret on its own, nor one before another word.
        ("https://h/v1?max_tokens=4096&keys=id,name&pins=3&secrets_count=2", "https://h/v1?max_tokens=4096&keys=id,name&pins=3&secrets_count=2"),
    ],
)
def test_mask_secrets_masks_url_credentials_and_only_secret_named_params(raw_url, expected):
    assert mask_secrets(raw_url) == expected


def test_a_secret_no_url_can_hold_is_masked_without_failing_the_log_call():
    lone_surrogate = "s3cr\ud800t"
    lines: list[str] = []
    logger = logging.getLogger("test.lone_surrogate_secret")
    logger.addFilter(SecretMaskingFilter())
    logger.addHandler(_Collect(lines))
    logger.propagate = False

    def log() -> None:
        register_secret(set(), "password", lone_surrogate)
        logger.warning("password %s at 50%% and %r", lone_surrogate, lone_surrogate)

    contextvars.copy_context().run(log)

    assert lines == ["password **** at 50% and '****'"]


def test_a_secret_whose_url_form_is_too_short_to_mask_leaves_other_text_alone():
    lines: list[str] = []
    logger = logging.getLogger("test.short_url_form_secret")
    logger.addFilter(SecretMaskingFilter())
    logger.addHandler(_Collect(lines))
    logger.propagate = False

    def log() -> None:
        # requests decodes %61%62 to "ab", which would mask every "ab" a log writes.
        register_secret(set(), "password", "%61%62")
        logger.warning("about a tab, password %s", "%61%62")

    contextvars.copy_context().run(log)

    assert lines == ["about a tab, password ****"]


# Each line writes the secret as one serializer escapes it; the logger, a saved page source and a browser console line
# all mask it.
@pytest.mark.parametrize(
    ("secret", "line", "masked"),
    [
        ("plain words 1", "GET /search?q=plain+words+1&page=2", "GET /search?q=****&page=2"),
        ("my secret&x=1", "POST /login body=user=asha&note=my+secret%26x%3D1", "POST /login body=user=asha&note=****"),
        ("my secret&x=1", "GET https://h/x?q=my%20secret%26x%3D1", "GET https://h/x?q=****"),
        ("Tr0ub4dor&3", '<node text="Tr0ub4dor&amp;3" class="EditText"/>', '<node text="****" class="EditText"/>'),
        ("it's <\"x\">1", "<p>it's &lt;\"x\"&gt;1</p>", "<p>****</p>"),
        ("it's <\"x\">1", '<node text="it\'s &lt;&quot;x&quot;&gt;1"/>', '<node text="****"/>'),
        ("it's <\"x\">1", '<input value="it\'s <&quot;x&quot;>1">', '<input value="****">'),
        ("it's <\"x\">1", "<p>it&#x27;s &lt;&quot;x&quot;&gt;1</p>", "<p>****</p>"),
        ("it's <\"x\">1", "<p>it&#39;s &lt;&#34;x&#34;&gt;1</p>", "<p>****</p>"),
        ("it's <\"x\">1", "<p>it&apos;s &lt;&quot;x&quot;&gt;1</p>", "<p>****</p>"),
        ("it's <\"x\">1", "<p>it's &lt;\"x\">1</p>", "<p>****</p>"),
        ("pa\tss\r\nword", '<node text="pa&#9;ss&#13;&#10;word"/>', '<node text="****"/>'),
        ("pa\tss\r\nword", '<node text="pa&#09;ss&#13;&#10;word"/>', '<node text="****"/>'),
        ("pa\tss\r\nword", '<node text="pa&#x9;ss&#xD;&#xA;word"/>', '<node text="****"/>'),
        ("pa\r\nss<1", "<p>pa&#13;\nss&lt;1</p>", "<p>****</p>"),
        ("pa\r\nss<1", "<p>pa&#xD;\nss&lt;1</p>", "<p>****</p>"),
        ('a>b\tc"1', '<node text="a>b&#x9;c&quot;1"/>', '<node text="****"/>'),
        ("it's\tx1", "<p>it&#39;s&#x9;x1</p>", "<p>****</p>"),
        ("my secret/x", "GET https://h/x?q=my%20secret%2fx", "GET https://h/x?q=****"),
    ],
    ids=["query string", "form body", "url part", "android page source", "xml text", "xml attribute", "html attribute",
         "html escape", "numeric references", "xml apos", "xml text with a raw >", "attribute line breaks",
         "elementtree attribute line breaks", "hex attribute line breaks", "lxml text carriage return",
         "canonical xml text", "canonical xml attribute", "go xml escape", "lowercase url escape"],
)
def test_a_secret_is_masked_as_a_url_a_form_and_xml_or_html_write_it(secret, line, masked):
    lines: list[str] = []
    logger = logging.getLogger(f"test.written_forms.{line}")
    logger.addFilter(SecretMaskingFilter())
    logger.addHandler(_Collect(lines))
    logger.propagate = False

    def log() -> list[str]:
        register_secret(set(), "password", secret)
        logger.warning(line)
        return [*lines, mask_secrets(line), mask_log_secrets(line)]

    assert contextvars.copy_context().run(log) == [masked] * 3


class _Collect(logging.Handler):
    def __init__(self, lines: list[str]):
        super().__init__()
        self.lines = lines

    def emit(self, record):
        self.lines.append(record.getMessage())
