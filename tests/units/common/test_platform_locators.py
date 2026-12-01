"""A locator a platform registers is read as a "Native" locator, and only a source that answers it is asked."""
import pytest

from optics_framework.common import platform_locators, utils
from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, phone_screen


@pytest.mark.parametrize(("element", "kind"), [
    pytest.param("predicate=label == 'OK' AND visible == 1", "Native", id="predicate string"),
    pytest.param("classchain=**/XCUIElementTypeButton[`label == 'OK'`]", "Native", id="class chain"),
    pytest.param('UIAutomator=new UiSelector().text("OK")', "Native", id="UiSelector, any case"),
    pytest.param("  predicate=name BEGINSWITH 'Pay'", "Native", id="leading spaces"),
    pytest.param("text=predicate=x", "Text", id="text= wins over a platform prefix"),
    pytest.param("Pay with UPI", "Text", id="plain text"),
    pytest.param("//android.widget.Button", "XPath", id="xpath"),
    pytest.param("id:submit", "XPath", id="id"),
    pytest.param("android.widget.Button", "Class", id="class name"),
])
def test_the_type_of_a_locator(element, kind):
    assert utils.determine_element_type(element) == kind


def test_a_driver_adds_a_lookup_without_changes_to_the_core(monkeypatch):
    monkeypatch.setattr(platform_locators, "_REGISTRY", dict(platform_locators._REGISTRY))
    platform_locators.register("datamatcher=", {"android": "-android datamatcher"})
    locator, query = platform_locators.find('datamatcher={"name": "hasEntry"}')
    assert utils.determine_element_type('datamatcher={"name": "hasEntry"}') == platform_locators.NATIVE
    assert (locator.by_on("Android"), locator.by_on("iOS"), query) == ("-android datamatcher", None, '{"name": "hasEntry"}')


def test_registering_the_same_lookup_again_changes_nothing():
    before = dict(platform_locators._REGISTRY)
    platform_locators.register("predicate=", {"ios": "-ios predicate string", "android": "-android predicate string"})
    assert platform_locators._REGISTRY == before


@pytest.mark.parametrize(("prefix", "lookups", "reason"), [
    pytest.param("predicate=", {"android": "-android uiautomator"}, "already registered", id="taken by another lookup"),
    pytest.param("predicate", {"ios": "-ios predicate string"}, "ends with '='", id="no equals sign"),
    pytest.param("viewtag=", {}, "names no platform", id="no platform"),
])
def test_a_registration_that_cannot_work_is_refused(monkeypatch, prefix, lookups, reason):
    monkeypatch.setattr(platform_locators, "_REGISTRY", dict(platform_locators._REGISTRY))
    with pytest.raises(ValueError, match=reason):
        platform_locators.register(prefix, lookups)


def test_a_source_that_does_not_answer_a_platform_locator_is_never_asked_and_ocr_does_not_read_it():
    phone = Phone([Node("label == 'OK'", (50, 50))])
    results = phone_screen(phone, ocr=True).locate("predicate=label == 'OK'")
    with pytest.raises(OpticsError) as caught:
        next(results)
    assert caught.value.code == Code.E0201
    assert phone.lookups == []
