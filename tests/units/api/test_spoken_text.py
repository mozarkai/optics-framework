"""What a device says, checked by the spoken-text keywords on a fake phone that speaks and a fake speech engine."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Phone, PhoneSpeech, phone_keywords


@pytest.fixture
def listening(tmp_path, fake_time):
    """A verifier listening to a phone that says one more of ``says`` each time its recording is read; ``speech`` is
    True for an engine that hears it, an engine of its own, or False for none."""
    def build(*says, speech=True):
        phone = Phone([], says=says)
        engine = speech(phone) if callable(speech) else speech
        verifier = phone_keywords(phone, tmp_path, speech=engine).verifier
        verifier.start_listening()
        return verifier
    return build


def failure_of(check):
    with pytest.raises(OpticsError) as failure:
        check()
    return failure.value


@pytest.mark.parametrize("expected, match", [
    pytest.param("Payment done", "contains", id="among other words"),
    pytest.param("payment DONE!", "contains", id="ignoring case and punctuation"),
    pytest.param("Processing. Payment done, thank you.", "exact", id="all that was said"),
    pytest.param("thank you", "contains", id="at the end"),
])
def test_passes_once_the_device_says_the_words(listening, expected, match):
    listening("Processing.", "Payment done, thank you.").assert_spoken_text(expected, timeout="10", match=match)


@pytest.mark.parametrize("said, expected", [
    pytest.param("Don’t hang up.", "don't hang up", id="a curly apostrophe heard"),
    pytest.param("Don't hang up.", "Don’t hang up", id="a curly apostrophe expected"),
])
def test_an_apostrophe_is_the_same_in_either_form(listening, said, expected):
    listening(said).assert_spoken_text(expected, timeout="10", match="exact")


@pytest.mark.parametrize("says, expected, match, heard", [
    pytest.param(("Payment failed.",), "Payment done", "contains", "said 'Payment failed.'", id="other words"),
    pytest.param(("Payment done, thank you.",), "Payment done", "exact", "said 'Payment done, thank you.'", id="more than exact"),
    pytest.param(("Payment", "done"), "done Payment", "contains", "said 'Payment done'", id="the words out of order"),
])
def test_fails_with_what_the_device_said_and_keeps_the_recording(listening, tmp_path, says, expected, match, heard):
    failure = failure_of(lambda: listening(*says).assert_spoken_text(expected, timeout="5", match=match))

    [recording] = tmp_path.glob("*-spoken_text.wav")
    assert (failure.code, failure.message) == (
        Code.E0401,
        f"The device {heard} but expected '{expected}'. "
        f"Listen to it in {recording}; what was heard is in {recording.with_suffix('.txt')}.",
    )
    assert recording.read_bytes()[:4] == b"RIFF"
    assert recording.with_suffix(".txt").read_text(encoding="utf-8") == " ".join(says)


def test_a_device_that_says_nothing_fails_without_a_recording(listening, tmp_path):
    failure = failure_of(lambda: listening().assert_spoken_text("Payment done", timeout="3"))

    assert (failure.code, failure.message) == (Code.E0401, "The device said nothing but expected 'Payment done'.")
    assert not list(tmp_path.glob("*spoken_text*"))


def test_get_spoken_text_returns_what_was_said(listening):
    verifier = listening("Your OTP is 4 2 7 1.")

    assert verifier.get_spoken_text() == "Your OTP is 4 2 7 1."


@pytest.mark.parametrize("check", [
    pytest.param(lambda verifier: verifier.assert_spoken_text("Payment done", timeout="0"), id="assert"),
    pytest.param(lambda verifier: verifier.get_spoken_text(), id="get"),
])
def test_a_check_after_stop_listening_asks_for_start_listening(listening, check):
    verifier = listening("Payment done")
    verifier.stop_listening()

    failure = failure_of(lambda: check(verifier))

    assert failure.code == Code.E0306
    assert "Start Listening" in failure.message


def test_a_session_without_a_speech_engine_says_how_to_add_one(listening):
    failure = failure_of(lambda: listening("Payment done", speech=False).assert_spoken_text("Payment done", timeout="0"))

    assert (failure.code, failure.message) == (
        Code.E0501,
        "Checking what the device says needs a speech_to_text engine. Enable one, such as deepgram, in config.yaml.",
    )


@pytest.mark.parametrize("expected, match, message", [
    pytest.param("Payment done", "starts", "match must be one of contains, exact, got 'starts'.", id="unknown match"),
    pytest.param(" ... ", "contains", "Assert Spoken Text needs the words to expect.", id="no words"),
])
def test_refuses_params_that_cannot_be_checked(listening, expected, match, message):
    failure = failure_of(lambda: listening("Payment done").assert_spoken_text(expected, timeout="0", match=match))

    assert (failure.code, failure.message) == (Code.E0403, message)


def test_each_transcription_gets_only_the_time_left_of_the_check(listening):
    engines = []

    def hearing(phone):
        engines.append(PhoneSpeech(phone))
        return engines[0]

    failure_of(lambda: listening("Processing.", "Please wait.", "Still working.", speech=hearing).assert_spoken_text(
        "Payment done", timeout="10"))

    limits = engines[0].time_limits
    assert len(limits) == 3
    assert all(2.0 <= limit <= 10 for limit in limits)
    assert limits == sorted(limits, reverse=True)


def test_an_engine_that_fails_still_keeps_the_recording(listening, tmp_path):
    refused = OpticsError(Code.E0801, message="Deepgram could not transcribe the recording.")

    failure = failure_of(lambda: listening("Payment done", speech=lambda phone: PhoneSpeech(phone, fails=refused))
                         .assert_spoken_text("Payment done", timeout="10"))

    [recording] = tmp_path.glob("*-spoken_text.wav")
    assert failure.code == Code.E0801
    assert failure.message == (
        f"Could not tell what the device said. Listen to it in {recording}; "
        f"what was heard is in {recording.with_suffix('.txt')}."
    )
    assert failure.__cause__ is refused


def test_the_last_look_is_at_the_deadline_not_a_poll_after_it(listening, fake_time):
    failure_of(lambda: listening("Processing.", "Please wait.", "Still working.").assert_spoken_text(
        "Payment done", timeout="2.5"))

    assert fake_time.slept[:2] == [1.0, 1.0]
    assert sum(fake_time.slept) <= 2.5
