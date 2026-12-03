import pytest

from optics_framework.common.utils import determine_element_type


@pytest.mark.parametrize(
    ("element", "element_type"),
    [
        # Web/DOM selector prefixes must not read as visible text, or OCR searches the screen for the literal
        # selector on every miss. They share the "CSS" type the web element source already resolves.
        ("role=button", "CSS"),
        ('role=button[name="Save"]', "CSS"),
        ("id=save", "CSS"),
        ("data-testid=save", "CSS"),
        ("data-test=save", "CSS"),
        ("data-test-id=save", "CSS"),
        ("testid=save", "CSS"),
        ("label=Email address", "CSS"),
        ("placeholder=Search", "CSS"),
        ("alt=Company logo", "CSS"),
        ("title=Close", "CSS"),
        ("loc=css:.btn", "CSS"),
        ("loc=role:button", "CSS"),
        ("loc=href:/home", "CSS"),
        # The prefix is case-insensitive, like the rest of the classifier.
        ("ROLE=button", "CSS"),
        ("Data-TestId=save", "CSS"),
        # A bare css= selector and its data-testid= spelling now classify alike.
        ('css=[data-testid="save"]', "CSS"),
        # text= is a label to read, xpath= and id: are XPath: these keep their types.
        ("text=Submit", "Text"),
        ("text_only:Submit", "Text"),
        ("xpath=//div", "XPath"),
        ("//button", "XPath"),
        ("id:save", "XPath"),
        ("css=.submit", "CSS"),
        ("logo.png", "Image"),
        ("Submit", "Text"),
    ],
)
def test_determine_element_type(element, element_type):
    assert determine_element_type(element) == element_type
