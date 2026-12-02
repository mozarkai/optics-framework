import json
import urllib.parse

import pytest

from optics_framework.common import utils
from optics_framework.common.logging_config import mask_secrets, register_config_secret, register_secret
from optics_framework.common.models import ElementData


def test_a_marked_element_stays_masked_after_the_first_stored_value():
    elements = ElementData()
    elements.add_element("pin", "@:5555")
    register_secret(elements.secrets, "title", "Backpack")

    assert mask_secrets("PIN 5555") == "PIN ****"


SECRET = """R&D<2026>'s "key"\\x"""


@pytest.mark.parametrize("written", [
    f'<node text="{SECRET.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace(chr(34), "&quot;").replace(chr(39), "&apos;")}"/>',
    f'<input value="{SECRET.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace(chr(34), "&#34;").replace(chr(39), "&#39;")}">',
    f"<span>{SECRET.replace('&', '&amp;').replace('<', '&lt;')}</span>",
    json.dumps({"api_key": SECRET}),
    json.dumps({"api_key": SECRET}, ensure_ascii=False),
    repr([SECRET]),
    "https://example.com/redeem?code=" + urllib.parse.quote(SECRET, safe=""),
    "https://example.com/redeem?code=" + urllib.parse.quote_plus(SECRET, safe=""),
], ids=["xml attribute", "html numeric entities", "xml text", "json", "json unicode", "repr", "url quote", "url quote_plus"])
def test_a_secret_is_masked_however_the_text_escapes_it(written):
    elements = ElementData()
    register_secret(elements.secrets, "api_key", SECRET)

    masked = mask_secrets(written)

    assert "****" in masked
    for fragment in ("R&", "R&amp;D", "2026", "key&", "x\\"):
        assert fragment not in masked


def test_a_config_secret_is_masked_in_a_saved_page_source(tmp_path):
    register_config_secret("password", "Tr0ub4dor&3")
    page_source = '<hierarchy><node text="Tr0ub4dor&amp;3" class="android.widget.EditText"/></hierarchy>'

    utils.save_page_source_file(mask_secrets(page_source), "failure_login", str(tmp_path))

    (saved,) = tmp_path.iterdir()
    content = saved.read_text(encoding="utf-8")
    assert "Tr0ub4dor" not in content
    assert 'text="****"' in content


def test_text_without_the_secret_is_left_as_written():
    elements = ElementData()
    register_secret(elements.secrets, "token", "a&b<c>d")

    assert mask_secrets("<node text=\"a&amp;b\"/>") == "<node text=\"a&amp;b\"/>"
