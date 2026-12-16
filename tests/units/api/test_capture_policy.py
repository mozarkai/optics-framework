"""How much evidence a step saves: every step, only the steps that failed, or none."""
import pytest

from optics_framework.common.error import ElementNotFound
from tests.units.fakes import Layer, Node, Phone, phone_keywords


def _images(output):
    return sorted(path.name for path in output.glob("*.jpg"))


def test_a_passing_step_saves_no_image_when_captures_are_kept_for_failures(tmp_path):
    keywords = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures="on_failure")

    keywords.action_keyword.press_element("Submit")

    assert _images(tmp_path) == []


def test_a_failing_step_saves_the_frame_it_held(tmp_path):
    keywords = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures="on_failure")

    with pytest.raises(ElementNotFound):
        keywords.action_keyword.press_element("Not on the screen")

    assert [name for name in _images(tmp_path) if "pre_press_element" in name]


def test_always_saves_the_frame_of_a_step_that_passes(tmp_path):
    keywords = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures="always")

    keywords.action_keyword.press_element("Submit")

    assert [name for name in _images(tmp_path) if "pre_press_element" in name]


def test_off_saves_no_image_and_takes_no_screenshot(tmp_path):
    keywords = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures="off")

    keywords.action_keyword.press_element("Submit")

    assert _images(tmp_path) == []
    assert keywords.action_keyword.capture_output_dir is None


def test_true_and_false_still_mean_every_step_and_none(tmp_path):
    always = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures=True)
    always.action_keyword.press_element("Submit")
    assert _images(tmp_path)

    other = tmp_path / "none"
    other.mkdir()
    off = phone_keywords(Phone([Node("Submit", (10, 20))]), other, save_captures=False)
    off.action_keyword.press_element("Submit")
    assert _images(other) == []


def test_the_config_reads_the_policy_words_and_the_booleans_that_meant_them():
    from optics_framework.common.config_handler import Config

    assert Config(save_captures=True).capture_policy == "always"
    assert Config(save_captures=False).capture_policy == "off"
    assert Config(save_captures="on_failure").capture_policy == "on_failure"
    assert Config(save_captures="always").capture_policy == "always"
    assert Config(save_captures="off").capture_policy == "off"
    # A YAML file that quotes its booleans reads as the booleans they were.
    assert Config(save_captures="true").capture_policy == "always"
    assert Config(save_captures="false").capture_policy == "off"


def test_a_capture_dir_exists_for_every_policy_but_off():
    from optics_framework.common.config_handler import Config

    def capture_dir(policy):
        return Config(save_captures=policy, execution_output_path="/tmp/out").capture_dir

    assert capture_dir("always") == "/tmp/out"
    assert capture_dir("on_failure") == "/tmp/out"
    assert capture_dir("off") is None


def test_a_passing_assertion_saves_no_image_when_captures_are_kept_for_failures(tmp_path):
    keywords = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures="on_failure")

    assert keywords.verifier.assert_presence("Submit", "0") is True

    assert _images(tmp_path) == []


def test_a_failing_assertion_saves_the_frame_it_held(tmp_path):
    keywords = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures="on_failure")

    with pytest.raises(ElementNotFound):
        keywords.verifier.assert_presence("Not on the screen", "0")

    assert [name for name in _images(tmp_path) if "assert_elements_" in name]


def test_off_reads_no_screen_for_an_assertion(tmp_path):
    phone = Phone([Node("Submit", (10, 20))])
    keywords = phone_keywords(phone, tmp_path, save_captures="off")

    assert keywords.verifier.assert_presence("Submit", "0") is True
    assert "Submit" in phone.lookups
    assert phone.captures == 0
    assert _images(tmp_path) == []


def test_a_failing_step_leaves_one_pre_frame_when_captures_are_always(tmp_path):
    keywords = phone_keywords(Phone([Node("Submit", (10, 20))]), tmp_path, save_captures=True)

    with pytest.raises(ElementNotFound):
        keywords.action_keyword.press_element("Not on the screen")

    assert len([name for name in _images(tmp_path) if "pre_press_element" in name]) == 1


def test_a_passing_press_by_coordinates_saves_no_image_when_captures_are_kept_for_failures(tmp_path):
    phone = Phone([Node("Submit", (10, 20))])
    keywords = phone_keywords(phone, tmp_path, save_captures="on_failure")

    keywords.action_keyword.press_by_coordinates("10", "20")

    assert phone.captures == 0
    assert _images(tmp_path) == []


def test_a_press_by_coordinates_that_fails_keeps_its_frame(tmp_path):
    phone = Phone([Node("Submit", (10, 20))], Layer([Node("Popup", (50, 50))]))
    keywords = phone_keywords(phone, tmp_path, save_captures="on_failure")

    with pytest.raises(RuntimeError):
        keywords.action_keyword.press_by_coordinates("10", "20")

    assert [name for name in _images(tmp_path) if "press_by_coordinates" in name]


def test_off_reads_no_screen_for_a_press_by_coordinates(tmp_path):
    phone = Phone([Node("Submit", (10, 20))])
    keywords = phone_keywords(phone, tmp_path, save_captures="off")

    keywords.action_keyword.press_by_coordinates("10", "20")

    assert phone.captures == 0
    assert _images(tmp_path) == []
