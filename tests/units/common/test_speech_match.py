"""What Assert Speech finds in the text a speech engine writes, in the forms faster-whisper gave the same spoken digits."""
import pytest

from optics_framework.common.speech_match import holds

pytestmark = pytest.mark.white_box


@pytest.mark.parametrize("exact", [False, True], ids=["near", "exact"])
@pytest.mark.parametrize("phrase", ["password is 481592", "password is four eight one five nine two"])
@pytest.mark.parametrize("heard", ["Your one-time password is 481592.", "Your one-time password is 4-8-1-5-9-2", "Your one-time password is 4, 8, 1, 5, 9, 2."])
def test_a_code_read_out_digit_by_digit_is_heard_however_it_is_written(heard, phrase, exact):
    assert holds(heard, phrase, exact)


@pytest.mark.parametrize("heard, phrase, found", [
    ("Please call 98765-43210", "call 9876543210", True),
    ("Please call 987-654-3210", "98765 43210", True),
    ("Three, two, one, go", "three", True),
    ("Your code is 1, 2, 3, 4, 5", "code is 1234", False),
    ("Your code is 1, 2, 3, 5", "code is 1234", False),
    ("Call 98765 43210 code 1234 56", "call 9876543210 code 1234", False),
    ("Code 56 1234 call 98765 43210", "1234 call 9876543210", False),
    ("You have 1 500 point bonus", "1500 points", False),
    ("You have one $100,000 bond", "$1,100,000", False),
    ("Pay 1, 2, 5 dollars or more", "$125", False),
    ("Press 1, 2 or 3", "press 12", False),
], ids=["phone number", "phone number in other parts", "one digit of a count", "longer code", "other code", "longer code after a phone number", "longer code before a phone number", "number after a count", "amount after a count", "amount after two choices", "two choices"])
def test_only_the_same_digits_are_the_same_number(heard, phrase, found):
    assert holds(heard, phrase) is found
