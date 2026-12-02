import io
import json
import sys
import threading
import types
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List

import pytest

from optics_framework.common.audio_interface import (
    AudioClip,
    AudioInterface,
    AudioSegment,
    AudioTranscript,
)
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.expose_api import SessionConfig, _refuse_server_side_reads
from optics_framework.common.factories import AudioFactory
from optics_framework.engines.audiosources.file import FileAudioSource
from optics_framework.optics import Optics


pytestmark = pytest.mark.white_box


def _make_wav(path: Path, duration_s: float = 0.2, sample_rate: int = 16000) -> bytes:
    frames = b"\x00\x00" * int(duration_s * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(frames)
    data = buf.getvalue()
    path.write_bytes(data)
    return data


class _SequenceSTT(AudioInterface):
    """Test STT engine returning pre-configured utterances per capture."""

    def __init__(self, config: Dict[str, Any] | None = None) -> None:
        caps = (config or {}).get("capabilities") or {}
        self._utterances: List[str] = list(caps.get("utterances", []))
        self._idx = 0

    def transcribe(self, audio: AudioClip | bytes, language: str | None = None) -> AudioTranscript:
        if not self._utterances:
            text = ""
        elif self._idx < len(self._utterances):
            text = self._utterances[self._idx]
            self._idx += 1
        else:
            text = self._utterances[-1]
        return AudioTranscript(
            text=text,
            segments=[AudioSegment(text=text, start_s=0.0, end_s=0.2)],
            language=language or "en",
        )


def _register_sequence_stt(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = types.ModuleType("optics_framework.engines.audio_models.sequence_stt")
    mod.SequenceSTT = _SequenceSTT  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "optics_framework.engines.audio_models.sequence_stt", mod)
    monkeypatch.setitem(
        AudioFactory._registry.module_paths,
        "sequence_stt",
        "optics_framework.engines.audio_models.sequence_stt",
    )


def _audio_optics(tmp_path: Path, wav_paths: List[Path], utterances: List[str], save_captures: bool = True) -> Optics:
    out_dir = tmp_path / "execution_output"
    out_dir.mkdir(exist_ok=True)
    optics = Optics()
    optics.setup(
        config={
            "driver_sources": [{"appium": {"enabled": True, "capabilities": {"platformName": "Android"}}}],
            "elements_sources": [],
            "audio_sources": [{"file": {"enabled": True, "capabilities": {"paths": [str(p) for p in wav_paths]}}}],
            "audio_detection": [{"sequence_stt": {"enabled": True, "capabilities": {"utterances": utterances}}}],
            "save_captures": save_captures,
        },
        execution_output_path_param=str(out_dir),
    )
    return optics


def test_file_audio_source_reads_wav_sequence(tmp_path: Path) -> None:
    wav1 = tmp_path / "clip1.wav"
    wav2 = tmp_path / "clip2.wav"
    b1 = _make_wav(wav1, duration_s=0.25)
    b2 = _make_wav(wav2, duration_s=0.5)

    source = FileAudioSource({"capabilities": {"paths": [str(wav1), str(wav2)]}})
    c1 = source.capture()
    c2 = source.capture()
    assert c1.data == b1
    assert c1.sample_rate == 16000
    assert c1.duration_s == pytest.approx(0.25)
    assert c2.data == b2
    assert c2.duration_s == pytest.approx(0.5)


def test_assert_audio_polls_until_match_and_reads_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register_sequence_stt(monkeypatch)
    wav1 = tmp_path / "c1.wav"
    wav2 = tmp_path / "c2.wav"
    _make_wav(wav1)
    _make_wav(wav2)

    optics = _audio_optics(tmp_path, [wav1, wav2], ["Please hold", "Payment done for order 42"])
    try:
        optics.assert_audio("payment done", timeout="5", duration="0.2", match_type="contains")
        transcript = optics.get_audio_transcript(duration="0.2")
        assert "Payment done" in transcript
    finally:
        optics.quit()


@pytest.mark.parametrize(
    "match_type,utterance,expected,should_pass",
    [
        ("exact", "  Payment   Done ", "payment done", True),
        ("exact", "Payment done now", "payment done", False),
        ("regex", "Order #9812 confirmed", r"order #\d+ confirmed", True),
    ],
)
def test_assert_audio_match_types(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    match_type: str,
    utterance: str,
    expected: str,
    should_pass: bool,
) -> None:
    _register_sequence_stt(monkeypatch)
    wav = tmp_path / "clip.wav"
    _make_wav(wav)
    optics = _audio_optics(tmp_path, [wav], [utterance])
    try:
        if should_pass:
            optics.assert_audio(expected, timeout="0", duration="0.2", match_type=match_type)
        else:
            with pytest.raises(OpticsError) as exc_info:
                optics.assert_audio(expected, timeout="0", duration="0.2", match_type=match_type)
            assert exc_info.value.code == Code.E0401
    finally:
        optics.quit()


def test_assert_audio_failure_saves_wav_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register_sequence_stt(monkeypatch)
    wav = tmp_path / "fail.wav"
    raw = _make_wav(wav)
    optics = _audio_optics(tmp_path, [wav], ["Something else"], save_captures=True)
    try:
        with pytest.raises(OpticsError) as exc_info:
            optics.assert_audio("Payment done", timeout="0", duration="0.2")
        assert exc_info.value.code == Code.E0401
        saved_wavs = list((tmp_path / "execution_output").glob("*-audio_failure.wav"))
        assert len(saved_wavs) == 1
        assert saved_wavs[0].read_bytes() == raw
    finally:
        optics.quit()


def test_assert_audio_sensitive_masks_secret_and_skips_wav_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register_sequence_stt(monkeypatch)
    wav = tmp_path / "fail.wav"
    _make_wav(wav)
    optics = _audio_optics(tmp_path, [wav], ["OTP is 994411"], save_captures=True)
    try:
        with pytest.raises(OpticsError) as exc_info:
            optics.assert_audio("@:OTP is 123456", timeout="0", duration="0.2")
        msg = str(exc_info.value)
        assert exc_info.value.code == Code.E0401
        assert "123456" not in msg
        assert "994411" not in msg
        saved_wavs = list((tmp_path / "execution_output").glob("*-audio_failure.wav"))
        assert saved_wavs == []
    finally:
        optics.quit()


def test_file_audio_source_empty_wav_raises_e0601(tmp_path: Path) -> None:
    wav = tmp_path / "empty.wav"
    wav.write_bytes(b"")
    source = FileAudioSource({"capabilities": {"path": str(wav)}})
    with pytest.raises(OpticsError) as exc_info:
        source.capture()
    assert exc_info.value.code == Code.E0601


@pytest.mark.parametrize(
    "kwargs",
    [
        {"expected": "hello", "timeout": "0", "match_type": "bogus"},
        {"expected": "[unclosed", "timeout": "0", "match_type": "regex"},
        {"expected": "hello", "timeout": "not-a-number", "match_type": "contains"},
        {"expected": "", "timeout": "0"},
        {"expected": "   ", "timeout": "0"},
        {"expected": "@:", "timeout": "0"},
        {"expected": "@:   ", "timeout": "0"},
    ],
)
def test_assert_audio_invalid_params_raise_e0403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: Dict[str, Any]
) -> None:
    _register_sequence_stt(monkeypatch)
    wav = tmp_path / "clip.wav"
    _make_wav(wav)
    optics = _audio_optics(tmp_path, [wav], ["hello"])
    try:
        with pytest.raises(OpticsError) as exc_info:
            optics.assert_audio(**kwargs)
        assert exc_info.value.code == Code.E0403
    finally:
        optics.quit()


def test_assert_audio_requires_configured_engines(tmp_path: Path) -> None:
    optics = Optics()
    optics.setup(
        config={"driver_sources": [{"appium": {"enabled": True, "capabilities": {"platformName": "Android"}}}], "elements_sources": []},
        execution_output_path_param=str(tmp_path),
    )
    try:
        with pytest.raises(OpticsError) as exc_info:
            optics.assert_audio("hello", timeout="0")
        assert exc_info.value.code == Code.E0501
    finally:
        optics.quit()


def test_remote_stt_transcribes_against_local_http_endpoint(tmp_path: Path) -> None:
    wav = tmp_path / "http_clip.wav"
    _make_wav(wav)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = json.dumps({"text": "Transfer complete", "language": "en"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        optics = Optics()
        optics.setup(
            config={
                "driver_sources": [{"appium": {"enabled": True, "capabilities": {"platformName": "Android"}}}],
                "elements_sources": [],
                "audio_sources": [{"file": {"enabled": True, "capabilities": {"path": str(wav)}}}],
                "audio_detection": [
                    {"remote_stt": {"enabled": True, "url": f"http://127.0.0.1:{server.server_address[1]}/v1/audio/transcriptions"}}
                ],
            },
            execution_output_path_param=str(tmp_path),
        )
        try:
            optics.assert_audio("transfer complete", timeout="1", duration="0.2")
        finally:
            optics.quit()
    finally:
        server.shutdown()
        server.server_close()


def test_remote_session_refuses_server_audio_files_and_microphones(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("optics_framework.common.expose_api.server_reads_allowed", True)
    cfg = SessionConfig(audio_sources=[{"adb": {"enabled": True}}], audio_detection=["faster_whisper"])
    normalized = cfg.normalize_sources()
    assert "adb" in normalized["audio_sources"][0]
    assert "faster_whisper" in normalized["audio_detection"][0]

    monkeypatch.setattr("optics_framework.common.expose_api.server_reads_allowed", False)
    with pytest.raises(OpticsError) as exc_info:
        _refuse_server_side_reads("file", None, {"path": "/etc/passwd"}, enabled=True)
    assert exc_info.value.code == Code.E0501

    with pytest.raises(OpticsError) as mic_exc:
        _refuse_server_side_reads("microphone", None, {}, enabled=True)
    assert mic_exc.value.code == Code.E0501


def test_remote_stt_non_dict_json_raises_e0601(tmp_path: Path) -> None:
    from optics_framework.engines.audio_models.remote_stt import RemoteSTTAudio

    wav = tmp_path / "clip.wav"
    raw = _make_wav(wav)

    class _ListHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = json.dumps(["unexpected", "list"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _ListHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        stt = RemoteSTTAudio({"url": f"http://127.0.0.1:{server.server_address[1]}/v1/audio/transcriptions"})
        with pytest.raises(OpticsError) as exc_info:
            stt.transcribe(raw)
        assert exc_info.value.code == Code.E0601
    finally:
        server.shutdown()
        server.server_close()


def test_remote_stt_null_text_returns_empty_string(tmp_path: Path) -> None:
    from optics_framework.engines.audio_models.remote_stt import RemoteSTTAudio

    wav = tmp_path / "clip.wav"
    raw = _make_wav(wav)

    class _NullTextHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = json.dumps({"text": None, "language": "en"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _NullTextHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        stt = RemoteSTTAudio({"url": f"http://127.0.0.1:{server.server_address[1]}/v1/audio/transcriptions"})
        transcript = stt.transcribe(raw)
        assert transcript.text == ""
    finally:
        server.shutdown()
        server.server_close()


def test_remote_session_blocks_adb_adb_path_and_api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("optics_framework.common.expose_api.server_reads_allowed", False)
    for engine, caps, enabled in [
        ("adb", {}, True),
        ("some_engine", {"adb_path": "/usr/bin/adb"}, False),
        ("remote_stt", {"api_key_env": "OPENAI_API_KEY"}, True),
        ("remote_stt", {}, True),
        ("whisper", {"model_size": "/tmp/model.pt"}, True),
        ("whisper", {"model_size": "..\\evil.pt"}, True),
        ("faster_whisper", {"model_size": "large-v3"}, True),
        ("faster_whisper", {"model_size": "medium"}, True),
    ]:
        with pytest.raises(OpticsError) as exc_info:
            _refuse_server_side_reads(engine, None, caps, enabled=enabled)
        assert exc_info.value.code == Code.E0501

    _refuse_server_side_reads("remote_stt", "http://127.0.0.1:8000", {"api_key": ""}, enabled=True)
    _refuse_server_side_reads("whisper", None, {"model_size": "base"}, enabled=True)


def test_adb_audio_source_riff_wav_passthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from optics_framework.engines.audiosources.adb import AdbAudioSource

    wav_bytes = _make_wav(tmp_path / "adb_clip.wav")

    def _fake_run(*_args: Any, **_kwargs: Any) -> types.SimpleNamespace:
        return types.SimpleNamespace(returncode=0, stdout=wav_bytes, stderr=b"")

    monkeypatch.setattr("optics_framework.engines.audiosources.adb.subprocess.run", _fake_run)
    source = AdbAudioSource({"capabilities": {"sample_rate": 16000, "channels": 1}})
    clip = source.capture(duration_s=0.5)
    assert clip.data == wav_bytes
    assert clip.data[:4] == b"RIFF"
    assert clip.data[8:12] == b"WAVE"


def test_mcp_server_and_generate_forward_audio_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from optics_framework.common.config_handler import Config
    from optics_framework.helper.generate import _CONFIG_SECTIONS, RobotGenerator
    from optics_framework.helper.mcp_server import _session_config

    assert "audio_sources" in _CONFIG_SECTIONS
    assert "audio_detection" in _CONFIG_SECTIONS

    cfg = Config(
        driver_sources=[{"appium": {"enabled": True}}],
        elements_sources=[],
        audio_sources=[{"adb": {"enabled": True}}],
        audio_detection=[{"faster_whisper": {"enabled": True}}],
    )
    transformed = RobotGenerator()._transform_config_structure(cfg)
    assert transformed["audio_sources"] == cfg.audio_sources
    assert transformed["audio_detection"] == cfg.audio_detection

    monkeypatch.setattr("optics_framework.common.expose_api.server_reads_allowed", True)
    session_cfg = _session_config(
        "appium",
        "",
        {},
        None,
        audio_sources=["adb"],
        audio_detection=[{"faster_whisper": {"enabled": True}}],
    )
    normalized = session_cfg.normalize_sources()
    assert "adb" in normalized["audio_sources"][0]
    assert "faster_whisper" in normalized["audio_detection"][0]

    _register_sequence_stt(monkeypatch)
    wav = tmp_path / "setup_clip.wav"
    _make_wav(wav)
    optics = Optics()
    optics.setup(
        driver_sources=[{"appium": {"enabled": True, "capabilities": {"platformName": "Android"}}}],
        elements_sources=[],
        audio_sources=[{"file": {"enabled": True, "capabilities": {"path": str(wav)}}}],
        audio_detection=[{"sequence_stt": {"enabled": True}}],
        execution_output_path_param=str(tmp_path),
    )
    try:
        assert optics.config is not None
        assert optics.config.audio_sources[0]["file"].enabled is True
        assert optics.config.audio_detection[0]["sequence_stt"].enabled is True
    finally:
        optics.quit()
