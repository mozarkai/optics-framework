import base64
import json

import numpy as np
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.audiosources.playwright_audio import (
    BINDING_NAME,
    CHANNEL,
    PlaywrightAudio,
    TAP_SCRIPT,
)


class _Sink:
    def __init__(self):
        self.sounds = []
        self.links = []

    def sound(self, samples, rate, channel, at, lost=0):
        self.sounds.append((samples, rate, channel, at, lost))

    def link(self, channel, up, at):
        self.links.append((channel, up, at))


class _Driver:
    def __init__(self):
        self.registered = None

    def run_in_every_page(self, script, binding, callback):
        self.registered = (script, binding, callback)


def _chunk(samples, rate=16000):
    arr = np.asarray(samples, dtype=np.float32)
    return json.dumps({"rate": rate, "pcm": base64.b64encode(arr.tobytes()).decode("ascii")})


def test_listen_requires_driver_and_hook():
    no_driver = PlaywrightAudio(driver=None)
    sink = _Sink()
    with pytest.raises(OpticsError) as exc:
        no_driver.listen(sink)
    assert exc.value.code is Code.E0501

    no_hook = PlaywrightAudio(driver=object())
    with pytest.raises(OpticsError) as exc2:
        no_hook.listen(sink)
    assert exc2.value.code is Code.E0501


def test_listen_forwards_decoded_pcm_and_ignores_malformed_chunks():
    driver = _Driver()
    sink = _Sink()
    source = PlaywrightAudio(driver=driver)
    source.listen(sink)

    assert driver.registered[0] == TAP_SCRIPT
    assert driver.registered[1] == BINDING_NAME
    assert sink.links[0][0] == CHANNEL
    assert sink.links[0][1] is True

    callback = driver.registered[2]
    callback("not-json")
    callback(json.dumps({"rate": 16000, "pcm": "%%%"}))
    callback(_chunk([0.25, -0.5, 0.75], rate=16000))

    assert len(sink.sounds) == 1
    samples, rate, channel, _, lost = sink.sounds[0]
    assert rate == 16000
    assert channel == CHANNEL
    assert lost == 0
    np.testing.assert_allclose(samples, [0.25, -0.5, 0.75], atol=1e-6)


def test_close_stops_forwarding_and_marks_link_down():
    driver = _Driver()
    sink = _Sink()
    source = PlaywrightAudio(driver=driver)
    source.listen(sink)
    callback = driver.registered[2]

    source.close()
    callback(_chunk([0.1, 0.2], rate=16000))

    assert sink.sounds == []
    assert sink.links[-1][0] == CHANNEL
    assert sink.links[-1][1] is False


def test_buffer_caps_retained_samples():
    driver = _Driver()
    sink = _Sink()
    source = PlaywrightAudio(driver=driver, config={"capabilities": {"max_buffer_s": 0.001}})
    source.listen(sink)
    callback = driver.registered[2]

    # At 1000 Hz, max_buffer_s=0.001 allows at most 1 sample retained
    callback(_chunk([0.1, 0.2, 0.3], rate=1000))
    assert source._buffered_samples <= 1


def test_close_invokes_page_tap_stop_when_supported():
    class _StoppingDriver(_Driver):
        def __init__(self):
            super().__init__()
            self.scripts = []

        def execute_script(self, script):
            self.scripts.append(script)

    driver = _StoppingDriver()
    sink = _Sink()
    source = PlaywrightAudio(driver=driver)
    source.listen(sink)
    source.close()

    assert driver.scripts == ["if (window.__opticsAudioTapStop) window.__opticsAudioTapStop();"]


def test_on_chunk_skips_base64_decode_after_close(monkeypatch):
    driver = _Driver()
    sink = _Sink()
    source = PlaywrightAudio(driver=driver)
    source.listen(sink)
    callback = driver.registered[2]
    payload = _chunk([0.1, 0.2], rate=16000)

    source.close()

    calls = []

    def _fail_decode(*args, **kwargs):
        calls.append(args)
        raise AssertionError("b64decode should not be called after close")

    monkeypatch.setattr(base64, "b64decode", _fail_decode)
    callback(payload)

    assert calls == []
    assert sink.sounds == []


def test_tap_script_releases_hooked_media_on_track_ended():
    assert "const tracks = stream ? stream.getAudioTracks() : [];" in TAP_SCRIPT
    assert "tracks[0].addEventListener('ended', () => hookedMedia.delete(this), { once: true });" in TAP_SCRIPT
