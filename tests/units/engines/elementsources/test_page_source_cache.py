"""An unchanged page source is parsed and masked once per element source, not per poll."""

from types import SimpleNamespace

from optics_framework.common.page_masking import cached_masked_appium_source, cached_masked_page
from optics_framework.engines.elementsources.selenium_page_source import SeleniumPageSource

HTML = '<html><body><input type="password" value="hunter2"><button>Sign in</button></body></html>'


def test_an_unchanged_page_reuses_its_parse_and_stays_masked():
    cache = {}
    tree, masked = cached_masked_page(cache, HTML)
    again_tree, again_masked = cached_masked_page(cache, HTML)

    assert again_tree is tree
    assert again_masked == masked
    assert "hunter2" not in masked

    changed_tree, _ = cached_masked_page(cache, HTML.replace("Sign in", "Log in"))
    assert changed_tree is not tree


def test_an_unchanged_appium_source_reuses_its_parse():
    cache = {}
    driver = SimpleNamespace(is_web_page=lambda: False)
    source = '<hierarchy><node text="Sign in" bounds="[0,0][10,10]"/></hierarchy>'

    tree, _ = cached_masked_appium_source(cache, driver, source)
    again_tree, _ = cached_masked_appium_source(cache, driver, source)
    changed_tree, _ = cached_masked_appium_source(cache, driver, source.replace("Sign in", "Other"))

    assert again_tree is tree
    assert changed_tree is not tree


class _FakeWebDriver:
    def __init__(self, page_source):
        self.page_source = page_source


class _FakeDriver:
    def __init__(self, page_source):
        self.webdriver = _FakeWebDriver(page_source)

    def require_webdriver(self):
        return self.webdriver


def test_a_selenium_source_reuses_its_parse_until_the_page_changes():
    driver = _FakeDriver(HTML)
    source = SeleniumPageSource(driver)

    first, _ = source.get_page_source()
    first_tree = source.tree
    again, _ = source.get_page_source()
    assert source.tree is first_tree
    assert again == first
    assert "hunter2" not in again

    driver.webdriver.page_source = HTML.replace("Sign in", "Log in")
    source.get_page_source()
    assert source.tree is not first_tree
