"""Device output from a local Android SDK emulator's authenticated streamAudio RPC."""
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np

from optics_framework.common.audio_interface import AudioSink, AudioSourceInterface
from optics_framework.common.error import Code, OpticsError

_SERVICE = "/android.emulation.control.EmulatorController/"
_RATE = 16000


def _running() -> Path:
    if sys.platform == "darwin":
        root = Path.home() / "Library/Caches/TemporaryItems"
    elif sys.platform == "win32":
        root = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    else:
        root = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    return root / "avd/running"


def _endpoint(driver: Any) -> tuple[int, str]:
    caps = getattr(driver, "capabilities", {}) or {}
    platform = caps.get("platformName") or caps.get("appium:platformName")
    serial = caps.get("appium:udid") or caps.get("udid")
    host = urlsplit(getattr(driver, "appium_server_url", "")).hostname
    match = re.fullmatch(r"emulator-([0-9]+)", str(serial))
    if host not in ("localhost", "127.0.0.1", "::1") or str(platform).lower() != "android" or not match:
        raise OpticsError(Code.E0501, message="android_playback needs local Android Appium with an explicit emulator udid (emulator-5554)")
    endpoints = []
    for entry in _running().glob("pid_*.ini"):
        try:
            values = dict(line.split("=", 1) for line in entry.read_text(encoding="utf-8").splitlines() if "=" in line)
            if values.get("port.serial") == match[1] and values.get("grpc.token"):
                port = int(values["grpc.port"])
                if 0 < port < 65536:
                    endpoints.append((port, values["grpc.token"]))
        except (OSError, ValueError, KeyError):
            continue  # A sibling emulator may be starting or exiting.
    if len(endpoints) != 1:
        raise OpticsError(Code.E0501, message=f"Start one local {serial} with -grpc <port> -grpc-use-token for android_playback")
    return endpoints[0]


def _stream(channel: Any) -> Any:
    # Wire subset of the SDK's lib/emulator_controller.proto. Omitted channels defaults to mono.
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
    field = descriptor_pb2.FieldDescriptorProto
    schema = descriptor_pb2.FileDescriptorProto(name="playback.proto", syntax="proto3")
    fmt = schema.message_type.add(name="AudioFormat")
    fmt.field.add(name="samplingRate", number=1, type=field.TYPE_UINT64)
    fmt.field.add(name="format", number=3, type=field.TYPE_INT32)
    packet = schema.message_type.add(name="AudioPacket")
    packet.field.add(name="audio", number=3, type=field.TYPE_BYTES)
    types = descriptor_pool.DescriptorPool().Add(schema).message_types_by_name
    request = message_factory.GetMessageClass(types["AudioFormat"])(samplingRate=_RATE, format=1)  # AUD_FMT_S16
    rpc = channel.unary_stream(_SERVICE + "streamAudio", response_deserializer=message_factory.GetMessageClass(types["AudioPacket"]).FromString)
    return rpc(request.SerializeToString())


class AndroidPlayback(AudioSourceInterface):
    NAME = "android_playback"
    REQUIRED_DRIVER_TYPE = "appium"

    def __init__(self, driver: Any = None, config: dict | None = None) -> None:
        self._driver = driver
        self._channel: Any = None
        self._thread: threading.Thread | None = None

    def listen(self, sink: AudioSink) -> None:
        port, token = _endpoint(self._driver)
        try:
            import grpc
            import google.protobuf  # noqa: F401
        except ImportError as error:
            raise OpticsError(Code.E0501, message="Run optics setup --install android_playback") from error
        credentials = grpc.composite_channel_credentials(grpc.local_channel_credentials(), grpc.access_token_call_credentials(token))
        self._channel = grpc.secure_channel(f"127.0.0.1:{port}", credentials)
        try:
            # Silence may produce no packets. Check credentials without waiting for sound.
            self._channel.unary_unary(_SERVICE + "getStatus")(b"", timeout=5)
            packets = _stream(self._channel)
        except grpc.RpcError:
            self.close()
            raise OpticsError(Code.E0501, message="Cannot connect to Android emulator playback. Check -grpc and -grpc-use-token") from None

        def receive() -> None:
            try:
                for packet in packets:
                    samples = np.frombuffer(packet.audio, dtype="<i2").astype(np.float32) / 32768
                    sink.sound(samples, _RATE, self.NAME, time.monotonic())
            except grpc.RpcError:
                pass  # Closing the channel cancels a blocked read.
            finally:
                sink.link(self.NAME, False, time.monotonic())

        sink.link(self.NAME, True, time.monotonic())
        self._thread = threading.Thread(target=receive, daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._channel is not None:
            self._channel.close()
            self._channel = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
