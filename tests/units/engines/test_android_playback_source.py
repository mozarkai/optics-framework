"""The emulator's wire protocol over loopback, including a read blocked on silence."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.common.audio_recorder import Recorder, SessionAudio
from optics_framework.common.error import OpticsError
from optics_framework.engines.audiosources import android_playback


def _source(platform="Android", serial="emulator-5554", url="http://localhost:4723"):
    driver = SimpleNamespace(appium_server_url=url, capabilities={"platformName": platform, "appium:udid": serial})
    return android_playback.AndroidPlayback(driver)


@pytest.mark.parametrize("platform, serial, url", [
    ("iOS", "emulator-5554", "http://localhost"),
    ("Android", "usb-device", "http://localhost"),
    ("Android", "emulator-5554", "https://grid.example.org"),
])
def test_unsupported_device_cannot_fall_back_to_another_input(platform, serial, url):
    session = SessionAudio([_source(platform, serial, url)], Recorder())
    with pytest.raises(OpticsError, match="local Android Appium"):
        session.start()


def test_never_use_another_emulators_token(tmp_path, monkeypatch):
    monkeypatch.setattr(android_playback, "_running", lambda: tmp_path)
    (tmp_path / "pid_1.ini").write_text("port.serial=5556\ngrpc.port=8554\ngrpc.token=other")
    source, sink = _source(), Recorder()
    with pytest.raises(OpticsError, match="-grpc-use-token"):
        source.listen(sink)


def test_session_records_signed_mono_and_cancels_a_silent_stream(tmp_path, monkeypatch):
    grpc = pytest.importorskip("grpc")
    pytest.importorskip("google.protobuf")
    received, stopped = Event(), Event()

    class Capture(Recorder):
        def sound(self, samples, rate, channel, at, lost=0):
            self.block = (samples, rate, channel)
            super().sound(samples, rate, channel, at, lost)
            received.set()

    def status(request, context):
        if dict(context.invocation_metadata()).get("authorization") != "Bearer fixture":
            context.abort(grpc.StatusCode.UNAUTHENTICATED, "bad credentials")
        return b""

    def stream(request, context):
        context.add_callback(stopped.set)
        # AudioFormat { samplingRate: 16000, format: AUD_FMT_S16 } and AudioPacket.audio.
        if request == b"\x08\x80\x7d\x18\x01":
            yield b"\x1a\x06\x00\x80\x00\x00\x00\x40"
        stopped.wait(10)

    monkeypatch.setattr(android_playback, "_running", lambda: tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        server = grpc.server(pool)
        server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("android.emulation.control.EmulatorController", {
            "getStatus": grpc.unary_unary_rpc_method_handler(status),
            "streamAudio": grpc.unary_stream_rpc_method_handler(stream),
        }),))
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        sink = Capture()
        session = SessionAudio([_source()], sink)
        try:
            ini = tmp_path / "pid_1.ini"
            config = f"port.serial=5554\ngrpc.port={port}\ngrpc.token="
            ini.write_text(config + "invalid")
            with pytest.raises(OpticsError, match="Cannot connect"):
                session.start()
            ini.write_text(config + "fixture")
            session.start()
            assert received.wait(5)
            samples, rate, channel = sink.block
            assert (rate, channel) == (16000, "android_playback")
            np.testing.assert_array_equal(samples, [-1, 0, 0.5])
            session.close()
            assert stopped.wait(5)
        finally:
            session.close()
            server.stop(0).wait()
