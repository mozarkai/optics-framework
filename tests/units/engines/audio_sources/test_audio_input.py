"""audio_input: which input of this computer a project's capabilities.device names."""
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.audio_sources import audio_input
from tests.units.fakes import PlayingInput, SoundCard


@pytest.fixture
def card(monkeypatch):
    card = SoundCard()
    monkeypatch.setattr(audio_input, "sd", card)
    return card


@pytest.mark.parametrize(("device", "name"), [
    pytest.param(None, "MacBook Pro Microphone", id="the default input"),
    pytest.param("loopback", "Loopback Audio", id="a part of the name in another case"),
    pytest.param(1, "Loopback Audio", id="an index"),
    pytest.param("MacBook", "MacBook Pro Microphone", id="a name an output device shares"),
])
def test_the_device_names_the_input_that_is_heard(card, device, name):
    source = audio_input.AudioInput({"capabilities": {"device": device}})
    source.close()

    assert source.name == name
    assert [stream.closed for stream in card.streams] == [True]


@pytest.mark.parametrize(("device", "problem"), [
    pytest.param("Blue Yeti", "'Blue Yeti' names no audio input", id="no input"),
    pytest.param("o", "'o' names several audio inputs", id="several inputs"),
    pytest.param(2, "'2' names no audio input", id="the index of an output"),
])
def test_a_device_that_names_no_one_input_lists_the_inputs(card, device, problem):
    with pytest.raises(OpticsError) as error:
        audio_input.AudioInput({"capabilities": {"device": device}})

    assert error.value.code == Code.E0501
    assert problem in error.value.message
    assert "The inputs are 0: MacBook Pro Microphone, 1: Loopback Audio." in error.value.message
    assert card.streams == []


def test_an_input_that_cannot_start_is_closed(card, monkeypatch):
    def refuse(_stream):
        raise card.PortAudioError("Device unavailable")

    monkeypatch.setattr(PlayingInput, "start", refuse)
    with pytest.raises(OpticsError) as error:
        audio_input.AudioInput({"capabilities": {"device": "loopback"}})

    assert error.value.code == Code.E0501
    assert [stream.closed for stream in card.streams] == [True]


def test_without_sounddevice_the_error_names_the_install_command(monkeypatch):
    monkeypatch.setattr(audio_input, "sd", None)

    with pytest.raises(OpticsError) as error:
        audio_input.AudioInput({})

    assert error.value.code == Code.E0601
    assert "optics setup --install audio-input" in str(error.value.own_hint)
