"""In-browser audio source for Playwright Chromium/Electron sessions (no microphone or loopback required)."""
from __future__ import annotations

import base64
import threading
import time
from collections import deque
from typing import Any, Optional

import numpy as np

from optics_framework.common.audio_interface import AudioSink, AudioSourceInterface
from optics_framework.common.error import Code, OpticsError

CHANNEL = "playwright_audio"
BINDING_NAME = "__opticsAudioChunk"
DEFAULT_SAMPLE_RATE = 48000
MAX_BUFFER_S = 120.0

# In-page tap installed via driver.run_in_every_page: mirrors <audio>/<video>
# (including detached `new Audio(url).play()`) and Web Audio destination output
# into a muted processor that forwards mono float32 PCM frames as base64 chunks.
TAP_SCRIPT = r"""
(() => {
  if (window.__opticsAudioTapInstalled) return;
  window.__opticsAudioTapInstalled = true;
  const SEND = typeof window.__opticsAudioChunk === 'function' ? window.__opticsAudioChunk : null;
  if (!SEND) return;
  const encode = (f32) => {
    const bytes = new Uint8Array(f32.buffer, f32.byteOffset, f32.byteLength);
    let bin = '';
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(bin);
  };
  let tapCtx = null;
  const ensureCtx = () => {
    if (!tapCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return null;
      tapCtx = new Ctx();
      const proc = tapCtx.createScriptProcessor(4096, 1, 1);
      proc.onaudioprocess = (ev) => {
        const input = ev.inputBuffer.getChannelData(0);
        try { SEND(JSON.stringify({ rate: tapCtx.sampleRate, pcm: encode(input) })); } catch (_) {}
      };
      const mute = tapCtx.createGain();
      mute.gain.value = 0;
      proc.connect(mute);
      mute.connect(tapCtx.destination);
      tapCtx.__opticsProc = proc;
    }
    if (tapCtx.state === 'suspended') tapCtx.resume().catch(() => {});
    return tapCtx;
  };
  const hookedMedia = new WeakSet();
  const origPlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    try {
      const ctx = ensureCtx();
      if (ctx && !hookedMedia.has(this) && typeof this.captureStream === 'function') {
        const attach = () => {
          if (hookedMedia.has(this)) return true;
          const stream = this.captureStream();
          const tracks = stream ? stream.getAudioTracks() : [];
          if (tracks.length > 0) {
            hookedMedia.add(this);
            tracks[0].addEventListener('ended', () => hookedMedia.delete(this), { once: true });
            ctx.createMediaStreamSource(stream).connect(ctx.__opticsProc);
            return true;
          }
          return false;
        };
        if (!attach()) this.addEventListener('loadedmetadata', attach, { once: true });
      }
    } catch (_) {}
    return origPlay.apply(this, args);
  };
  window.__opticsAudioTapStop = () => {
    try {
      HTMLMediaElement.prototype.play = origPlay;
      if (tapCtx && typeof tapCtx.close === 'function') tapCtx.close().catch(() => {});
      tapCtx = null;
      window.__opticsAudioTapInstalled = false;
    } catch (_) {}
  };
})();
"""


class PlaywrightAudio(AudioSourceInterface):
    """Captures mono audio played by the active Playwright page without OS loopback devices."""

    NAME = "playwright_audio"
    REQUIRED_DRIVER_TYPE = "playwright"
    HEARS_ITSELF = False

    def __init__(self, driver: Any = None, config: Optional[dict] = None) -> None:
        self._driver = driver
        caps = (config or {}).get("capabilities") or {}
        self._max_buffer_s = float(caps.get("max_buffer_s", MAX_BUFFER_S))
        self._lock = threading.Lock()
        self._sink: Optional[AudioSink] = None
        self._closed = False
        self._buffered_samples = 0
        self._buffer: deque[tuple[np.ndarray, int]] = deque()

    def listen(self, sink: AudioSink) -> None:
        if self._driver is None:
            raise OpticsError(
                Code.E0501,
                message="playwright_audio requires an active Playwright driver session",
            )
        hook = getattr(self._driver, "run_in_every_page", None)
        if not callable(hook):
            raise OpticsError(
                Code.E0501,
                message="The configured driver does not expose run_in_every_page required by playwright_audio",
            )
        with self._lock:
            self._sink = sink
            self._closed = False
        hook(TAP_SCRIPT, BINDING_NAME, self._on_chunk)
        sink.link(CHANNEL, True, time.monotonic())

    def _on_chunk(self, payload: Any) -> None:
        import json

        with self._lock:
            if self._closed or self._sink is None:
                return
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            rate = int(data.get("rate") or DEFAULT_SAMPLE_RATE)
            raw = base64.b64decode(data["pcm"], validate=True)
            samples = np.frombuffer(raw, dtype=np.float32).copy()
        except Exception:
            return
        if samples.size == 0 or rate <= 0:
            return
        with self._lock:
            if self._closed or self._sink is None:
                return
            self._remember_locked(samples, rate)
            self._sink.sound(samples, rate, CHANNEL, time.monotonic(), 0)

    def _remember_locked(self, samples: np.ndarray, rate: int) -> None:
        cap = int(max(0.0, self._max_buffer_s) * rate)
        self._buffer.append((samples, rate))
        self._buffered_samples += int(samples.size)
        while self._buffer and self._buffered_samples > cap:
            dropped, _ = self._buffer.popleft()
            self._buffered_samples -= int(dropped.size)

    def _stop_page_tap(self) -> None:
        script = "if (window.__opticsAudioTapStop) window.__opticsAudioTapStop();"
        for attr in ("execute_script", "evaluate"):
            fn = getattr(self._driver, attr, None)
            if callable(fn):
                try:
                    fn(script)
                except Exception:
                    pass
                return

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sink = self._sink
            self._sink = None
            self._buffer.clear()
            self._buffered_samples = 0
        self._stop_page_tap()
        if sink is not None:
            sink.link(CHANNEL, False, time.monotonic())
