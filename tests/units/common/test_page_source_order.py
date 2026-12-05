"""The page source comes from the first element source config.yaml lists that has one, in every session."""
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager

# Each session builds new sources, and an unordered collection of them can come out in any order; this many sessions
# show a source asked out of order unless the order is kept.
SESSIONS = 40


class Source(ElementSourceInterface):
    def __init__(self, name):
        self.name = name

    def capture(self):
        raise NotImplementedError

    def locate(self, element, index=None):
        return None

    def get_page_source(self):
        return f"<{self.name}/>", "0"

    def get_interactive_elements(self, filter_config=None):
        return []

    def assert_elements(self, elements, timeout=10, rule="any"):
        return False, ""


def test_the_first_listed_source_gives_the_page_source_in_every_session():
    answered = set()
    for _ in range(SESSIONS):
        manager = StrategyManager(InstanceFallback([Source("find_element"), Source("page_source")]), None, None)
        answered.add(manager.capture_pagesource_from()[1].name)
    assert answered == {"find_element"}
