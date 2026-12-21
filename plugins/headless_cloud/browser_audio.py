"""Real-time headless Chromium WebRTC/WebAudio PCM capture for OK-NTE sound triggers.

Provides:
- ``AUDIO_TAP_INIT_JS`` / ``AUDIO_TAP_STOP_JS``: browser-side WebRTC & media audio tap
  using ``AudioWorkletNode`` (with automatic ``ScriptProcessorNode`` fallback when CSP
  or context restrictions block ``Blob`` worklets) and hidden muted ``<audio>`` sinks
  to work around Chromium's WebRTC-to-WebAudio silent-track quirk (crbug.com/933677).
- ``BrowserWebRTCAudioCaptureSource``: Linux/headless ``AudioCaptureSource`` subclass
  feeding 48kHz mono ``float32`` PCM chunks into OK-NTE's ``SoundListener``.
- ``load_wav_mono_float32``: lightweight ``scipy``/``wave`` WAV loader matching
  ``librosa.load(path, sr=48000)`` so ``SoundListener`` works without ``librosa``.
"""

from __future__ import annotations

import base64
import logging
import math
import queue
import threading
import wave
from typing import Any, Callable

import numpy as np

logger = logging.getLogger("headless_cloud.browser_audio")

AUDIO_PCM_BINDING_NAME = "__oknte_audio_pcm"

try:
    from src.sound_trigger.capture.base import (
        CAPTURE_SAMPLE_RATE,
        AudioCaptureSource as _BaseAudioCaptureSource,
        PushFn,
    )
except Exception:  # pragma: no cover - fallback when imported outside ok-nte tree
    CAPTURE_SAMPLE_RATE = 48000
    PushFn = Callable[[np.ndarray], None]

    class _BaseAudioCaptureSource:  # type: ignore[no-redef]
        sample_rate = CAPTURE_SAMPLE_RATE

        def __init__(self, queue_max: int = 4):
            self._queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=queue_max)
            self._stop = threading.Event()
            self._ready = threading.Event()
            self._failed = threading.Event()
            self._thread: threading.Thread | None = None
            self._error: BaseException | None = None

        def _mark_ready(self) -> None:
            self._ready.set()

        def _push(self, chunk: np.ndarray) -> None:
            if chunk is None or len(chunk) == 0:
                return
            chunk = np.ascontiguousarray(chunk, dtype=np.float32)
            while True:
                try:
                    self._queue.put_nowait(chunk)
                    return
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        pass


AUDIO_TAP_INIT_JS = r"""() => {
  if (window.__oknteAudioTap && !window.__oknteAudioTap.stopped) {
    try { window.__oknteAudioTap.scan(); } catch (e) {}
    return window.__oknteAudioTap.status();
  }

  const TARGET_SR = 48000;
  const WORKLET_BATCH = 1920; // ~40ms @ 48kHz (reduces Playwright CDP binding load while preserving dodge/counter latency)
  const SCRIPT_PROC_SIZE = 2048; // ~42.7ms @ 48kHz
  const MAX_IN_FLIGHT = 4;

  const state = {
    stopped: false,
    forwarding: window.__oknteAudioForwarding === true,
    ctx: null,
    mixGain: null,
    zeroGain: null,
    processor: null,
    processorInitPromise: null,
    mode: 'pending',
    inFlight: 0,
    chunksSent: 0,
    chunksDropped: 0,
    tracks: new Map(), // trackId -> { track, source, sinkEl, onEnded }
    scanTimer: null,
    workletError: null,
  };

  if (!Array.isArray(window.__oknteAudioTapPCs)) {
    window.__oknteAudioTapPCs = [];
  }

  function bytesToBase64(u8) {
    const CHUNK = 0x2000;
    const parts = [];
    for (let i = 0; i < u8.length; i += CHUNK) {
      parts.push(String.fromCharCode.apply(null, u8.subarray(i, i + CHUNK)));
    }
    return btoa(parts.join(''));
  }

  function sendInt16Buffer(buf, sampleRate) {
    if (state.stopped || !state.forwarding) return;
    const binding = window.__oknte_audio_pcm;
    if (typeof binding !== 'function') return;
    if (state.inFlight >= MAX_IN_FLIGHT) {
      state.chunksDropped += 1;
      return;
    }
    const u8 = new Uint8Array(buf);
    if (!u8.byteLength) return;
    const b64 = bytesToBase64(u8);
    state.inFlight += 1;
    try {
      const ret = binding(b64, sampleRate || TARGET_SR);
      state.chunksSent += 1;
      if (ret && typeof ret.finally === 'function') {
        ret.finally(() => {
          state.inFlight = Math.max(0, state.inFlight - 1);
        }).catch(() => {});
      } else {
        state.inFlight = Math.max(0, state.inFlight - 1);
      }
    } catch (e) {
      state.inFlight = Math.max(0, state.inFlight - 1);
    }
  }

  function floatToInt16Buffer(f32) {
    const out = new Int16Array(f32.length);
    for (let i = 0; i < f32.length; i++) {
      const s = Math.max(-1, Math.min(1, f32[i]));
      out[i] = s < 0 ? (s * 32768) | 0 : (s * 32767) | 0;
    }
    return out.buffer;
  }

  function ensureAudioGraph() {
    if (state.stopped) return Promise.resolve(false);
    if (state.ctx && state.processor) {
      if (state.forwarding) {
        if (state.ctx.state === 'suspended') {
          state.ctx.resume().catch(() => {});
        }
      } else if (state.ctx.state === 'running') {
        state.ctx.suspend().catch(() => {});
      }
      return Promise.resolve(true);
    }
    if (state.processorInitPromise) {
      return state.processorInitPromise;
    }

    state.processorInitPromise = (async () => {
      if (state.stopped) return false;
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return false;

      if (!state.ctx) {
        try {
          state.ctx = new AudioCtx({ sampleRate: TARGET_SR });
        } catch (e) {
          state.ctx = new AudioCtx();
        }
      }
      const ctx = state.ctx;
      if (state.forwarding) {
        if (ctx.state === 'suspended') {
          ctx.resume().catch(() => {});
        }
      } else if (ctx.state === 'running') {
        ctx.suspend().catch(() => {});
      }

      if (!state.mixGain) {
        state.mixGain = ctx.createGain();
        state.mixGain.gain.value = 1.0;
      }
      if (!state.zeroGain) {
        state.zeroGain = ctx.createGain();
        state.zeroGain.gain.value = 0.0;
        state.zeroGain.connect(ctx.destination);
      }

      let created = false;
      if (!state.stopped && ctx.audioWorklet && typeof AudioWorkletNode === 'function') {
        try {
          const workletCode = `
            class OknteAudioTapProcessor extends AudioWorkletProcessor {
              constructor() {
                super();
                this._buf = new Float32Array(${WORKLET_BATCH});
                this._offset = 0;
              }
              process(inputs) {
                const input = inputs[0];
                if (input && input.length > 0) {
                  const ch0 = input[0];
                  const ch1 = input.length > 1 ? input[1] : null;
                  for (let i = 0; i < ch0.length; i++) {
                    this._buf[this._offset++] = ch1 ? 0.5 * (ch0[i] + ch1[i]) : ch0[i];
                    if (this._offset >= this._buf.length) {
                      const out = new Int16Array(this._buf.length);
                      for (let j = 0; j < this._buf.length; j++) {
                        const s = Math.max(-1, Math.min(1, this._buf[j]));
                        out[j] = s < 0 ? (s * 32768) | 0 : (s * 32767) | 0;
                      }
                      this.port.postMessage(out.buffer, [out.buffer]);
                      this._offset = 0;
                    }
                  }
                }
                return true;
              }
            }
            registerProcessor('oknte-audio-tap', OknteAudioTapProcessor);
          `;
          const blob = new Blob([workletCode], { type: 'application/javascript' });
          const blobUrl = URL.createObjectURL(blob);
          try {
            await ctx.audioWorklet.addModule(blobUrl);
          } finally {
            URL.revokeObjectURL(blobUrl);
          }
          if (state.stopped) return false;
          const node = new AudioWorkletNode(ctx, 'oknte-audio-tap', {
            numberOfInputs: 1,
            numberOfOutputs: 1,
            channelCount: 2,
          });
          node.port.onmessage = (ev) => {
            if (ev && ev.data) {
              sendInt16Buffer(ev.data, ctx.sampleRate);
            }
          };
          state.mixGain.connect(node);
          node.connect(state.zeroGain);
          state.processor = node;
          state.mode = 'worklet';
          created = true;
        } catch (err) {
          state.workletError = String(err || 'worklet_failed');
        }
      }

      if (!created && !state.stopped && typeof ctx.createScriptProcessor === 'function') {
        try {
          const sp = ctx.createScriptProcessor(SCRIPT_PROC_SIZE, 2, 1);
          sp.onaudioprocess = (ev) => {
            if (state.stopped) return;
            const inBuf = ev.inputBuffer;
            const ch0 = inBuf.getChannelData(0);
            const ch1 = inBuf.numberOfChannels > 1 ? inBuf.getChannelData(1) : null;
            const mono = new Float32Array(ch0.length);
            if (ch1) {
              for (let i = 0; i < ch0.length; i++) mono[i] = 0.5 * (ch0[i] + ch1[i]);
            } else {
              mono.set(ch0);
            }
            sendInt16Buffer(floatToInt16Buffer(mono), ctx.sampleRate);
          };
          state.mixGain.connect(sp);
          sp.connect(state.zeroGain);
          state.processor = sp;
          state.mode = 'script_processor';
          created = true;
        } catch (err) {
          state.workletError = String(err || 'script_processor_failed');
        }
      }

      return created;
    })().finally(() => {
      state.processorInitPromise = null;
    });

    return state.processorInitPromise;
  }

  function detachTrack(trackId) {
    const entry = state.tracks.get(trackId);
    if (!entry) return;
    state.tracks.delete(trackId);
    try {
      if (entry.track && entry.onEnded) {
        entry.track.removeEventListener('ended', entry.onEnded);
      }
    } catch (e) {}
    try {
      if (entry.source) entry.source.disconnect();
    } catch (e) {}
    try {
      if (entry.sinkEl) {
        entry.sinkEl.pause();
        entry.sinkEl.srcObject = null;
      }
    } catch (e) {}
  }

  function attachTrack(track, needsHiddenSink) {
    if (state.stopped || !track || track.kind !== 'audio') return;
    if (track.readyState === 'ended') return;
    const tid = String(track.id || '');
    if (!tid || state.tracks.has(tid)) return;

    // Reserve slot before async graph setup so concurrent scans never double-attach
    const entry = { track, source: null, sinkEl: null, onEnded: null };
    state.tracks.set(tid, entry);

    const onEnded = () => detachTrack(tid);
    entry.onEnded = onEnded;
    try {
      track.addEventListener('ended', onEnded, { once: true });
    } catch (e) {}

    ensureAudioGraph().then((ok) => {
      if (!ok || state.stopped || !state.tracks.has(tid) || track.readyState === 'ended') {
        detachTrack(tid);
        return;
      }
      try {
        const stream = new MediaStream([track]);
        if (needsHiddenSink) {
          // Work around Chromium crbug.com/933677: WebRTC remote audio tracks only pump
          // non-zero PCM into MediaStreamAudioSourceNode when attached to a playing <audio>.
          const sink = document.createElement('audio');
          sink.setAttribute('data-oknte-audio-sink', '1');
          sink.muted = true;
          sink.autoplay = true;
          sink.playsInline = true;
          sink.srcObject = stream;
          sink.play().catch(() => {});
          entry.sinkEl = sink;
        }
        const source = state.ctx.createMediaStreamSource(stream);
        source.connect(state.mixGain);
        entry.source = source;
        if (state.forwarding) {
          if (state.ctx.state === 'suspended') {
            state.ctx.resume().catch(() => {});
          }
        } else if (state.ctx.state === 'running') {
          state.ctx.suspend().catch(() => {});
        }
      } catch (e) {
        detachTrack(tid);
      }
    }).catch(() => detachTrack(tid));
  }

  function unwrapRef(item) {
    if (!item) return null;
    try {
      if (typeof item.deref === 'function') return item.deref() || null;
    } catch (e) {}
    return item;
  }

  function hookPeerConnection(pc) {
    if (!pc || pc.__oknteAudioHooked) return;
    try {
      pc.__oknteAudioHooked = true;
      pc.addEventListener('track', (ev) => {
        if (ev && ev.track && ev.track.kind === 'audio') {
          attachTrack(ev.track, true);
        }
      });
    } catch (e) {}
  }

  function scan() {
    if (state.stopped) return;
    // Prune ended tracks
    for (const [tid, entry] of Array.from(state.tracks.entries())) {
      if (!entry.track || entry.track.readyState === 'ended') {
        detachTrack(tid);
      }
    }

    // 1. Scan PeerConnections from both ok-script registry and our own hook
    const lists = [];
    if (Array.isArray(window.__okPeerConnections)) lists.push(window.__okPeerConnections);
    if (Array.isArray(window.__oknteAudioTapPCs)) lists.push(window.__oknteAudioTapPCs);
    for (const list of lists) {
      for (const raw of list) {
        const pc = unwrapRef(raw);
        if (!pc) continue;
        hookPeerConnection(pc);
        try {
          const receivers = typeof pc.getReceivers === 'function' ? pc.getReceivers() : [];
          for (const r of receivers) {
            if (r && r.track && r.track.kind === 'audio' && r.track.readyState === 'live') {
              attachTrack(r.track, true);
            }
          }
        } catch (e) {}
      }
    }

    // 2. Fallback: scan DOM <video>/<audio> elements with MediaStream srcObject
    try {
      const mediaEls = document.querySelectorAll('video, audio');
      for (const el of mediaEls) {
        if (!el || el.hasAttribute('data-oknte-audio-sink')) continue;
        const srcUrl = String(el.currentSrc || el.src || '');
        if (srcUrl.includes('silent.')) continue;
        const srcObj = el.srcObject;
        if (srcObj && typeof srcObj.getAudioTracks === 'function') {
          for (const track of srcObj.getAudioTracks()) {
            if (track && track.readyState === 'live') {
              attachTrack(track, false);
            }
          }
        }
      }
    } catch (e) {}

    if (state.ctx) {
      if (state.forwarding && state.ctx.state === 'suspended' && state.tracks.size > 0) {
        state.ctx.resume().catch(() => {});
      } else if (!state.forwarding && state.ctx.state === 'running') {
        state.ctx.suspend().catch(() => {});
      }
    }
  }

  function stop() {
    if (state.stopped) return true;
    state.stopped = true;
    if (state.scanTimer !== null) {
      try { clearInterval(state.scanTimer); } catch (e) {}
      state.scanTimer = null;
    }
    for (const tid of Array.from(state.tracks.keys())) {
      detachTrack(tid);
    }
    try {
      if (state.processor) {
        if (state.processor.port) state.processor.port.onmessage = null;
        if ('onaudioprocess' in state.processor) state.processor.onaudioprocess = null;
        state.processor.disconnect();
      }
    } catch (e) {}
    state.processor = null;
    try { if (state.mixGain) state.mixGain.disconnect(); } catch (e) {}
    state.mixGain = null;
    try { if (state.zeroGain) state.zeroGain.disconnect(); } catch (e) {}
    state.zeroGain = null;
    if (state.ctx) {
      const ctx = state.ctx;
      state.ctx = null;
      try { ctx.close().catch(() => {}); } catch (e) {}
    }
    return true;
  }

  // Wrap RTCPeerConnection once per document (stacks cleanly with ok-script PEER_CONNECTION_REGISTRY_JS)
  const NativePC = window.RTCPeerConnection;
  if (NativePC && !NativePC.__oknteAudioWrapped) {
    const WrappedPC = new Proxy(NativePC, {
      construct(target, args, newTarget) {
        const pc = Reflect.construct(target, args, newTarget);
        try {
          if (typeof WeakRef === 'function') {
            window.__oknteAudioTapPCs.push(new WeakRef(pc));
          } else {
            window.__oknteAudioTapPCs.push(pc);
          }
          if (window.__oknteAudioTapPCs.length > 32) {
            window.__oknteAudioTapPCs.splice(0, window.__oknteAudioTapPCs.length - 32);
          }
          hookPeerConnection(pc);
        } catch (e) {}
        return pc;
      },
    });
    try { WrappedPC.__oknteAudioWrapped = true; } catch (e) {}
    if (window.webkitRTCPeerConnection === NativePC) {
      window.webkitRTCPeerConnection = WrappedPC;
    }
    window.RTCPeerConnection = WrappedPC;
  }

  state.scanTimer = setInterval(scan, 1000);
  scan();

  const api = {
    get stopped() { return state.stopped; },
    get forwarding() { return state.forwarding; },
    setForwarding(enabled) {
      const flag = Boolean(enabled);
      window.__oknteAudioForwarding = flag;
      state.forwarding = flag;
      if (state.ctx) {
        if (flag) {
          if (state.ctx.state === 'suspended') {
            state.ctx.resume().catch(() => {});
          }
        } else if (state.ctx.state === 'running') {
          state.ctx.suspend().catch(() => {});
        }
      }
      if (flag && !state.stopped) {
        try { scan(); } catch (e) {}
      }
      return state.forwarding;
    },
    scan,
    stop,
    status() {
      return {
        stopped: state.stopped,
        forwarding: state.forwarding,
        mode: state.mode,
        sampleRate: state.ctx ? state.ctx.sampleRate : TARGET_SR,
        contextState: state.ctx ? state.ctx.state : 'idle',
        trackCount: state.tracks.size,
        chunksSent: state.chunksSent,
        chunksDropped: state.chunksDropped,
        workletError: state.workletError,
      };
    },
  };
  window.__oknteAudioTap = api;
  window.__oknteAudioTapStop = stop;
  return api.status();
}"""

AUDIO_TAP_SET_FORWARDING_JS = """(enabled) => {
  const flag = Boolean(enabled);
  window.__oknteAudioForwarding = flag;
  try {
    if (window.__oknteAudioTap && typeof window.__oknteAudioTap.setForwarding === 'function') {
      return window.__oknteAudioTap.setForwarding(flag);
    }
  } catch (e) {}
  return flag;
}"""

AUDIO_TAP_STOP_JS = """() => {
  try {
    if (typeof window.__oknteAudioTapStop === 'function') {
      window.__oknteAudioTapStop();
    } else if (window.__oknteAudioTap && typeof window.__oknteAudioTap.stop === 'function') {
      window.__oknteAudioTap.stop();
    }
  } catch (e) {}
  return true;
}"""


def resample_pcm_mono_float32(
    samples: np.ndarray,
    src_rate: int,
    target_rate: int = CAPTURE_SAMPLE_RATE,
) -> np.ndarray:
    """Resample 1D mono PCM to ``target_rate`` Hz ``np.float32``."""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.mean(axis=-1, dtype=np.float32)
    if arr.size == 0:
        return np.empty(0, dtype=np.float32)

    sr_in = int(src_rate or 0)
    sr_out = int(target_rate or 0)
    if sr_in <= 0 or sr_out <= 0 or sr_in == sr_out:
        return np.ascontiguousarray(arr, dtype=np.float32)

    g = math.gcd(sr_out, sr_in)
    up = sr_out // g
    down = sr_in // g
    if up <= 4096 and down <= 4096:
        try:
            from scipy.signal import resample_poly

            resampled = resample_poly(arr, up, down)
            return np.ascontiguousarray(resampled, dtype=np.float32)
        except Exception as exc:
            logger.debug("scipy resample_poly unavailable, falling back to linear interp: %s", exc)

    out_len = max(1, int(round(arr.size * sr_out / sr_in)))
    if arr.size == 1:
        return np.full(out_len, float(arr[0]), dtype=np.float32)
    x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False, dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False, dtype=np.float64)
    return np.ascontiguousarray(np.interp(x_new, x_old, arr), dtype=np.float32)


def decode_pcm_base64(
    b64_data: str,
    *,
    fmt: str = "int16",
    src_rate: int = CAPTURE_SAMPLE_RATE,
    target_rate: int = CAPTURE_SAMPLE_RATE,
) -> np.ndarray:
    """Decode base64-encoded little-endian mono PCM into ``target_rate`` Hz ``float32``."""
    if not b64_data:
        return np.empty(0, dtype=np.float32)
    raw = base64.b64decode(b64_data)
    if not raw:
        return np.empty(0, dtype=np.float32)

    fmt_norm = str(fmt or "int16").strip().lower()
    if fmt_norm in ("f32", "float32"):
        usable = (len(raw) // 4) * 4
        if usable == 0:
            return np.empty(0, dtype=np.float32)
        samples = np.frombuffer(raw[:usable], dtype="<f4").astype(np.float32, copy=False)
    else:
        usable = (len(raw) // 2) * 2
        if usable == 0:
            return np.empty(0, dtype=np.float32)
        samples = np.frombuffer(raw[:usable], dtype="<i2").astype(np.float32) * (1.0 / 32768.0)

    return resample_pcm_mono_float32(samples, src_rate=src_rate, target_rate=target_rate)


def _read_wav_stdlib(path: str) -> tuple[int, np.ndarray]:
    with wave.open(path, "rb") as wf:
        orig_sr = int(wf.getframerate())
        n_channels = int(wf.getnchannels())
        sampwidth = int(wf.getsampwidth())
        raw = wf.readframes(wf.getnframes())

    if not raw:
        return orig_sr, np.empty(0, dtype=np.float32)

    if sampwidth == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 3:
        # Unpack 24-bit little-endian signed PCM
        u8 = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        signed = (
            u8[:, 0].astype(np.int32)
            | (u8[:, 1].astype(np.int32) << 8)
            | (u8[:, 2].astype(np.int32) << 16)
        )
        signed = np.where(signed >= 0x800000, signed - 0x1000000, signed)
        data = signed.astype(np.float32) / 8388608.0
    elif sampwidth == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth}")

    if n_channels > 1:
        usable = (data.size // n_channels) * n_channels
        data = data[:usable].reshape(-1, n_channels)
    return orig_sr, data


def load_wav_mono_float32(
    path: str,
    sr: int | None = CAPTURE_SAMPLE_RATE,
    mono: bool = True,
    **_kwargs: Any,
) -> tuple[np.ndarray, int]:
    """Drop-in ``librosa.load`` fallback for WAV templates using ``scipy``/stdlib ``wave``."""
    orig_sr: int
    arr: np.ndarray
    try:
        from scipy.io import wavfile

        orig_sr_raw, data = wavfile.read(path)
        orig_sr = int(orig_sr_raw)
        if data.dtype == np.uint8:
            arr = (data.astype(np.float32) - 128.0) / 128.0
        elif np.issubdtype(data.dtype, np.integer):
            scale = float(int(np.iinfo(data.dtype).max) + 1)
            arr = data.astype(np.float32) / scale
        else:
            arr = data.astype(np.float32, copy=False)
    except Exception:
        orig_sr, arr = _read_wav_stdlib(path)

    if mono and arr.ndim > 1:
        arr = arr.mean(axis=1, dtype=np.float32)
    elif not mono and arr.ndim > 1:
        arr = np.ascontiguousarray(arr.T, dtype=np.float32)

    target_sr = orig_sr if sr is None else int(sr)
    if target_sr != orig_sr and arr.size > 0:
        if arr.ndim == 1:
            arr = resample_pcm_mono_float32(arr, src_rate=orig_sr, target_rate=target_sr)
        else:
            arr = np.stack(
                [resample_pcm_mono_float32(ch, src_rate=orig_sr, target_rate=target_sr) for ch in arr],
                axis=0,
            )
    else:
        arr = np.ascontiguousarray(arr, dtype=np.float32)
    return arr, target_sr


class BrowserWebRTCAudioCaptureSource(_BaseAudioCaptureSource):
    """AudioCaptureSource receiving real-time PCM from ``HeadlessBrowserCaptureMethod``."""

    def __init__(
        self,
        capture_getter: Callable[[], Any] | None = None,
        *,
        queue_max: int = 4,
        process_name: str | None = None,
        hwnd: int | None = None,
        poll_interval: float = 0.25,
    ):
        super().__init__(queue_max=queue_max)
        self._capture_getter = capture_getter
        self._process_name = process_name
        self._hwnd = hwnd
        self._poll_interval = max(0.05, float(poll_interval))
        self._bound_lock = threading.Lock()
        self._bound_capture: Any = None
        self._stats_lock = threading.Lock()
        self._chunks_received = 0
        self._samples_received = 0
        self._last_sample_rate = CAPTURE_SAMPLE_RATE

    @property
    def name(self) -> str:
        return "browser-webrtc"

    @property
    def chunks_received(self) -> int:
        with self._stats_lock:
            return self._chunks_received

    @property
    def samples_received(self) -> int:
        with self._stats_lock:
            return self._samples_received

    @property
    def last_sample_rate(self) -> int:
        with self._stats_lock:
            return self._last_sample_rate

    def push_pcm_chunk(self, samples: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> None:
        """Push mono/stereo PCM samples into the bounded capture queue (thread-safe)."""
        if self._stop.is_set() or samples is None:
            return
        arr = resample_pcm_mono_float32(samples, src_rate=int(sample_rate or CAPTURE_SAMPLE_RATE), target_rate=self.sample_rate)
        if arr.size == 0:
            return
        with self._stats_lock:
            self._chunks_received += 1
            self._samples_received += int(arr.size)
            self._last_sample_rate = int(sample_rate or self.sample_rate)
        self._push(arr)

    def push_pcm_base64(
        self,
        b64_data: str,
        sample_rate: int = CAPTURE_SAMPLE_RATE,
        *,
        fmt: str = "int16",
    ) -> None:
        """Decode and push base64 PCM from browser JS into the bounded capture queue."""
        if self._stop.is_set() or not b64_data:
            return
        arr = decode_pcm_base64(
            b64_data,
            fmt=fmt,
            src_rate=int(sample_rate or self.sample_rate),
            target_rate=self.sample_rate,
        )
        if arr.size == 0:
            return
        with self._stats_lock:
            self._chunks_received += 1
            self._samples_received += int(arr.size)
            self._last_sample_rate = int(sample_rate or self.sample_rate)
        self._push(arr)

    def _on_browser_pcm(self, samples: np.ndarray, sample_rate: int) -> None:
        self.push_pcm_chunk(samples, sample_rate=sample_rate)

    def _reconcile_capture(self) -> None:
        getter = self._capture_getter
        target = None
        if callable(getter):
            try:
                target = getter()
            except Exception as exc:
                logger.debug("Browser audio capture_getter failed: %s", exc)
                target = None

        with self._bound_lock:
            current = self._bound_capture
            if target is current:
                return
            if current is not None:
                rem = getattr(current, "remove_audio_listener", None)
                if callable(rem):
                    try:
                        rem(self._on_browser_pcm)
                    except Exception:
                        pass
            self._bound_capture = None
            if target is not None and not self._stop.is_set():
                add = getattr(target, "add_audio_listener", None)
                if callable(add):
                    try:
                        add(self._on_browser_pcm)
                        self._bound_capture = target
                    except Exception as exc:
                        logger.debug("Failed attaching audio listener to browser capture: %s", exc)

    def _unbind_capture(self) -> None:
        with self._bound_lock:
            current = self._bound_capture
            self._bound_capture = None
        if current is not None:
            rem = getattr(current, "remove_audio_listener", None)
            if callable(rem):
                try:
                    rem(self._on_browser_pcm)
                except Exception:
                    pass

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _produce(self, push: PushFn) -> None:
        # Mark ready immediately so RuntimeServices / SoundListener never hang waiting for
        # a browser window that may launch later or reconnect mid-session.
        _ = push
        self._mark_ready()
        try:
            while not self._stop.is_set():
                self._reconcile_capture()
                self._stop.wait(self._poll_interval)
        finally:
            self._unbind_capture()
            self._drain_queue()

    def stop(self) -> None:
        self._stop.set()
        self._unbind_capture()
        super().stop()
        self._drain_queue()
