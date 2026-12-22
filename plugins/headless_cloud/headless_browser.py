"""Headless Playwright browser capture & remote interaction engine for OK-NTE.

Zero Win32 / WGC dependencies: works identically on Windows (10/11) and Linux/Docker.
Combines:
- ok-script's high-FPS WebRTC frame tap (with Playwright PNG fallback)
- StarRailAssistant's headless stability features (CDP viewport override, stale process &
  profile lock cleanup + retry, CDP compositor JPEG preview, language/sandbox args)
- Full thread-safe remote pointer/drag/keyboard methods for Web console & HTTP Operator API
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger("headless_cloud.browser")

TAP_CHECK_INTERVAL = 1.0
TAP_CHECK_INTERVAL_CONNECTED = 5.0
WEBRTC_MAX_CONSECUTIVE_NO_FRAME = 15
SCREENSHOT_TIMEOUT_MS = 5000
FRAME_SOURCE_TIMEOUT = 12.0
TAP_RETRY_AFTER_FAILURE = 30.0
DEFAULT_MAX_CAPTURE_FPS = 12.0
INPUT_PRIORITY_WAIT_SEC = 0.08


def _resolve_max_capture_fps(cfg: dict[str, Any] | None = None) -> float:
    raw: Any = None
    if isinstance(cfg, dict) and "max_capture_fps" in cfg and cfg["max_capture_fps"] is not None:
        raw = cfg["max_capture_fps"]
    elif "OKNTE_MAX_CAPTURE_FPS" in os.environ:
        raw = os.environ["OKNTE_MAX_CAPTURE_FPS"]
    if raw is None or str(raw).strip() == "":
        return DEFAULT_MAX_CAPTURE_FPS
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CAPTURE_FPS
    if val <= 0:
        return 0.0
    return max(1.0, min(60.0, val))

PROFILE_LOCK_FILES = (
    "DevToolsActivePort",
    "lockfile",
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
)

STALE_BROWSER_NAMES = {
    "chrome",
    "chrome.exe",
    "chromium",
    "chromium-browser",
    "msedge",
    "msedge.exe",
    "headless_shell",
    "chrome-headless-shell",
}

FAKE_POINTER_LOCK_JS = """() => {
  if (window.__okFakePointerLock === undefined) {
    window.__okFakePointerLock = null;
    Object.defineProperty(Document.prototype, 'pointerLockElement', {
      configurable: true,
      get() { return window.__okFakePointerLock; }
    });
    window.__okRequestPointerLock = function () {
      if (window.__okFakePointerLock !== this) {
        window.__okFakePointerLock = this;
        document.dispatchEvent(new Event('pointerlockchange'));
      }
      return Promise.resolve();
    };
    Element.prototype.requestPointerLock = window.__okRequestPointerLock;
    Document.prototype.exitPointerLock = function () {
      if (window.__okFakePointerLock) {
        window.__okFakePointerLock = null;
        document.dispatchEvent(new Event('pointerlockchange'));
      }
    };
  }
  for (const el of document.querySelectorAll('video, canvas')) {
    if (Object.prototype.hasOwnProperty.call(el, 'requestPointerLock')) {
      el.requestPointerLock = window.__okRequestPointerLock;
    }
  }
  return true;
}"""

BLOCK_POINTER_LOCK_JS = """() => {
  const blocked = function () {
    return Promise.reject(new DOMException(
      'Pointer Lock is disabled in headless mode.',
      'NotAllowedError'
    ));
  };
  Object.defineProperty(Element.prototype, 'requestPointerLock', {
    configurable: true,
    writable: true,
    value: blocked,
  });
  if (document.pointerLockElement && document.exitPointerLock) {
    document.exitPointerLock();
  }
  return true;
}"""

# WebRTC frame binary protocol (matches ok.device.capture_methods.browser_webrtc 80-byte header).
# header[11] (bytes 44..47) is unused padding in ok-script and carries our colorSpace flags:
#   bits 0..3: matrix (0=unspecified/legacy, 1=bt709, 2=bt601, 3=rgb/bgra)
#   bit  4   : fullRange (1=full [0..255], 0=limited/TV [16..235])
WEBRTC_MAGIC = 0x4F4B5450
WEBRTC_HEADER_SIZE = 80
WEBRTC_STATUS_FRAME = 1
WEBRTC_STATUS_NO_FRAME = 2
WEBRTC_STATUS_ENDED = 3
WEBRTC_FORMAT_BGRA = 1
WEBRTC_FORMAT_I420 = 2
WEBRTC_FORMAT_NV12 = 3

CS_MATRIX_UNSPECIFIED = 0
CS_MATRIX_BT709 = 1
CS_MATRIX_BT601 = 2
CS_MATRIX_RGB = 3
CS_FLAG_FULL_RANGE = 0x10

WEBRTC_COLOR_AWARE_TAP_JS = r"""async ({wsUrl}) => {
  const liveTrack = (s) => s instanceof MediaStream ?
    s.getVideoTracks().find(t => t.readyState === 'live') : undefined;
  const area = (el) => { const r = el.getBoundingClientRect(); return r.width * r.height; };
  const pick = () => {
    let best = null, bestArea = 0;
    for (const v of document.querySelectorAll('video')) {
      const source = liveTrack(v.srcObject);
      if (!source || !v.videoWidth || area(v) <= bestArea) continue;
      bestArea = area(v);
      best = {source, video: v, element: v};
    }
    if (best) return best;
    const connections = window.__okPeerConnections || [];
    let source = null, pixels = -1;
    for (let i = connections.length - 1; i >= 0; i--) {
      const pc = connections[i].deref();
      if (!pc || pc.signalingState === 'closed') { connections.splice(i, 1); continue; }
      for (const r of pc.getReceivers()) {
        const t = r.track;
        if (!t || t.kind !== 'video' || t.readyState !== 'live' || t.muted) continue;
        const s = t.getSettings();
        if ((s.width || 0) * (s.height || 0) > pixels) { pixels = (s.width || 0) * (s.height || 0); source = t; }
      }
    }
    if (!source) return null;
    let element = null;
    bestArea = 0;
    for (const el of document.querySelectorAll('canvas, video')) {
      if (area(el) > bestArea) { bestArea = area(el); element = el; }
    }
    return {source, video: null, element};
  };
  const old = window.__okWebRtcTap;
  const current = pick();
  if (old) {
    if (old.colorAware && old.wsUrl === wsUrl && old.ws && old.ws.readyState === WebSocket.OPEN && !old.ended && current &&
        current.source === old.source && current.element === old.element) {
      return {status: 'ok', videoColorSpace: old.videoColorSpace || null, transport: old.transport || 'direct-ws'};
    }
    old.close();
  }
  if (!current) return {status: 'no-video', videoColorSpace: null, transport: null};
  const {source, video, element} = current;
  const track = source.clone();
  const reader = new MediaStreamTrackProcessor({track}).readable.getReader();
  const tap = {
    wsUrl,
    source,
    video,
    element,
    latest: null,
    ended: false,
    colorAware: true,
    videoColorSpace: null,
    transport: 'direct-ws',
    ws: null,
  };
  let cachedRect = null;
  let cachedRectAt = 0;
  let pooledBuf = null;
  let pooledBufSize = 0;
  const onResize = () => { cachedRect = null; cachedRectAt = 0; };
  try { window.addEventListener('resize', onResize, {passive: true}); } catch (e) {}
  tap.close = () => {
    tap.ended = true;
    try { window.removeEventListener('resize', onResize); } catch (e) {}
    try { reader.cancel(); } catch (e) {}
    track.stop();
    if (tap.latest) { tap.latest.close(); tap.latest = null; }
    pooledBuf = null;
    pooledBufSize = 0;
    try { if (tap.ws) tap.ws.close(); } catch (e) {}
  };
  const recordColorSpace = (f) => {
    if (!f) return;
    const cs = f.colorSpace || {};
    const vr = f.visibleRect || {};
    tap.videoColorSpace = {
      format: f.format || null,
      primaries: cs.primaries || null,
      transfer: cs.transfer || null,
      matrix: cs.matrix || null,
      fullRange: typeof cs.fullRange === 'boolean' ? cs.fullRange : null,
      width: vr.width || f.codedWidth || 0,
      height: vr.height || f.codedHeight || 0,
    };
  };
  (async () => {
    try {
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        if (!tap.videoColorSpace) recordColorSpace(value);
        if (tap.latest) tap.latest.close();
        tap.latest = value;
      }
    } catch (e) {}
    tap.ended = true;
  })();
  const contentRect = () => {
    const now = performance.now();
    if (cachedRect && (now - cachedRectAt) < 2000) {
      return cachedRect;
    }
    const r = element ? element.getBoundingClientRect() :
      {left: 0, top: 0, width: window.innerWidth, height: window.innerHeight};
    const vw = video ? video.videoWidth : 0, vh = video ? video.videoHeight : 0;
    let fit = video ? getComputedStyle(video).objectFit : 'fill';
    let w = r.width, h = r.height;
    if (fit === 'scale-down') fit = (vw <= r.width && vh <= r.height) ? 'none' : 'contain';
    if (vw && vh && fit !== 'fill') {
      const s = fit === 'none' ? 1 : (fit === 'cover' ? Math.max : Math.min)(r.width / vw, r.height / vh);
      w = vw * s; h = vh * s;
    }
    cachedRect = [r.left + (r.width - w) / 2, r.top + (r.height - h) / 2, w, h, r.left, r.top, r.width, r.height];
    cachedRectAt = now;
    return cachedRect;
  };
  const FORMATS = {BGRA: 1, BGRX: 1, I420: 2, NV12: 3};
  const encodeColorSpace = (f, useNative) => {
    if (!useNative) return 3;
    const cs = f.colorSpace || {};
    const m = cs.matrix || null;
    const vr = f.visibleRect || {};
    const vw = vr.width || f.codedWidth || 0;
    const vh = vr.height || f.codedHeight || 0;
    let matrixCode = 0;
    if (m === 'bt709' || (!m && (vw >= 1280 || vh >= 720))) {
      matrixCode = 1;
    } else if (m === 'smpte170m' || m === 'bt470bg' || m === 'fcc') {
      matrixCode = 2;
    } else if (m === 'rgb') {
      matrixCode = 3;
    }
    const fullBit = cs.fullRange === true ? 0x10 : 0;
    return matrixCode | fullBit;
  };
  const reply = (status) => {
    const buf = new ArrayBuffer(80);
    new Uint32Array(buf, 0, 2).set([0x4f4b5450, status]);
    if (tap.ws) tap.ws.send(buf, false);
  };
  const handleRequest = async () => {
    if (tap.ended) return reply(3);
    if (!tap.latest) return reply(2);
    const f = tap.latest.clone();
    let buf = null;
    let transferred = false;
    try {
      recordColorSpace(f);
      const cs = f.colorSpace || {};
      const m = cs.matrix || null;
      const supportedMatrix = !m || m === 'bt709' || m === 'smpte170m' || m === 'bt470bg' || m === 'fcc';
      const nativeFormat = (f.format === 'I420' || f.format === 'NV12') && supportedMatrix;
      const opts = nativeFormat ? {} : {format: 'BGRA'};
      const totalSize = 80 + f.allocationSize(opts);
      if (pooledBuf && pooledBuf.byteLength === totalSize) {
        buf = pooledBuf;
        pooledBuf = null;
      } else {
        buf = new ArrayBuffer(totalSize);
      }
      pooledBufSize = totalSize;
      const layout = await f.copyTo(new Uint8Array(buf, 80), opts);
      const header = new Uint32Array(buf, 0, 12);
      header.set([0x4f4b5450, 1, f.visibleRect.width, f.visibleRect.height,
                  FORMATS[nativeFormat ? f.format : 'BGRA']]);
      layout.forEach((p, i) => { header[5 + i * 2] = p.offset; header[6 + i * 2] = p.stride; });
      header[11] = encodeColorSpace(f, nativeFormat);
      new Float32Array(buf, 48, 8).set(contentRect());
      transferred = tap.ws ? tap.ws.send(buf, true) === true : false;
      if (!transferred && !tap.ended && buf.byteLength === pooledBufSize) {
        pooledBuf = buf;
      }
    } catch (e) {
      if (buf && !transferred && !tap.ended && buf.byteLength === pooledBufSize) {
        pooledBuf = buf;
      }
      reply(2);
    } finally {
      f.close();
    }
  };

  // Tier 1: SharedWorker WebSocket avoids Chromium CDP Network.webSocketFrameSent
  // base64-encoding 3.1MB binary frames onto Playwright's single CDP/Node pipe.
  const connectSharedWorker = async () => {
    if (typeof SharedWorker !== 'function' || typeof Blob !== 'function' || typeof URL === 'undefined') {
      return null;
    }
    const workerCode = [
      'let port = null, ws = null;',
      'onconnect = (e) => {',
      '  if (ws) { try { ws.close(); } catch (err) {} ws = null; }',
      '  port = e.ports[0];',
      '  port.onmessage = (ev) => {',
      '    const d = ev.data;',
      '    if (!d) return;',
      '    if (d.cmd === "init") {',
      '      try {',
      '        ws = new WebSocket(d.wsUrl);',
      '        ws.binaryType = "arraybuffer";',
      '        ws.onopen = () => port.postMessage({type: "open"});',
      '        ws.onerror = () => port.postMessage({type: "error"});',
      '        ws.onclose = () => port.postMessage({type: "close"});',
      '        ws.onmessage = () => port.postMessage({type: "req"});',
      '      } catch (err) {',
      '        port.postMessage({type: "error"});',
      '      }',
      '    } else if (d.cmd === "send" && ws && ws.readyState === 1) {',
      '      try {',
      '        ws.send(d.buf);',
      '        if (d.recycle && d.buf instanceof ArrayBuffer) {',
      '          port.postMessage({type: "recycle", buf: d.buf}, [d.buf]);',
      '        }',
      '      } catch (err) {}',
      '    } else if (d.cmd === "close") {',
      '      if (ws) { try { ws.close(); } catch (err) {} ws = null; }',
      '      try { self.close(); } catch (err) {}',
      '    }',
      '  };',
      '};',
    ].join('\n');
    let sw = null;
    let blobUrl = null;
    const revokeBlob = () => {
      if (blobUrl) {
        try { URL.revokeObjectURL(blobUrl); } catch (err) {}
        blobUrl = null;
      }
    };
    try {
      blobUrl = URL.createObjectURL(new Blob([workerCode], {type: 'application/javascript'}));
      const swName = 'ok-webrtc-tap-' + Date.now() + '-' + Math.random().toString(36).slice(2);
      sw = new SharedWorker(blobUrl, {name: swName});
      sw.port.start();
    } catch (e) {
      revokeBlob();
      return null;
    }
    let wasOpen = false;
    const adapter = {
      readyState: WebSocket.CONNECTING,
      send(buf, recycle) {
        if (adapter.readyState !== WebSocket.OPEN) return false;
        try {
          if (buf instanceof ArrayBuffer) {
            sw.port.postMessage({cmd: 'send', buf, recycle: !!recycle}, [buf]);
            return true;
          }
          sw.port.postMessage({cmd: 'send', buf, recycle: false});
          return false;
        } catch (e) {
          return false;
        }
      },
      close() {
        adapter.readyState = WebSocket.CLOSED;
        revokeBlob();
        try { sw.onerror = null; } catch (e) {}
        try { sw.port.onmessage = null; } catch (e) {}
        try { sw.port.postMessage({cmd: 'close'}); } catch (e) {}
        try { sw.port.close(); } catch (e) {}
      },
    };
    const opened = await new Promise(resolve => {
      let settled = false;
      const done = (ok) => {
        if (settled) return;
        settled = true;
        revokeBlob();
        resolve(ok);
      };
      const timer = setTimeout(() => done(false), 2000);
      sw.onerror = () => { clearTimeout(timer); done(false); };
      sw.port.onmessage = (ev) => {
        const m = ev.data;
        if (!m) return;
        if (m.type === 'open') {
          clearTimeout(timer);
          wasOpen = true;
          adapter.readyState = WebSocket.OPEN;
          done(true);
        } else if (m.type === 'error') {
          clearTimeout(timer);
          adapter.readyState = WebSocket.CLOSED;
          done(false);
        } else if (m.type === 'close') {
          clearTimeout(timer);
          adapter.readyState = WebSocket.CLOSED;
          if (wasOpen) tap.ended = true;
          done(false);
        } else if (m.type === 'recycle') {
          if (!tap.ended && m.buf instanceof ArrayBuffer && m.buf.byteLength === pooledBufSize) {
            pooledBuf = m.buf;
          }
        } else if (m.type === 'req') {
          handleRequest();
        }
      };
      try {
        sw.port.postMessage({cmd: 'init', wsUrl});
      } catch (e) {
        clearTimeout(timer);
        done(false);
      }
    });
    if (!opened) {
      adapter.close();
      return null;
    }
    return adapter;
  };

  // Tier 2: Direct page WebSocket fallback (for opaque origins or strict worker-src CSP).
  const connectDirectWs = async () => {
    const rawWs = new WebSocket(wsUrl);
    rawWs.binaryType = 'arraybuffer';
    let wasOpen = false;
    const adapter = {
      get readyState() { return rawWs.readyState; },
      send(buf, _recycle) {
        if (rawWs.readyState === WebSocket.OPEN) {
          rawWs.send(buf);
        }
        return false;
      },
      close() {
        try { rawWs.onclose = null; } catch (e) {}
        try { rawWs.close(); } catch (e) {}
      },
    };
    rawWs.onmessage = () => { handleRequest(); };
    rawWs.onclose = () => { if (wasOpen) tap.ended = true; };
    const opened = await new Promise(resolve => {
      let settled = false;
      const done = (ok) => {
        if (settled) return;
        settled = true;
        resolve(ok);
      };
      const timer = setTimeout(() => done(false), 3000);
      rawWs.onopen = () => { clearTimeout(timer); wasOpen = true; done(true); };
      rawWs.onerror = () => { clearTimeout(timer); done(false); };
    });
    if (!opened) {
      adapter.close();
      return null;
    }
    return adapter;
  };

  let wsAdapter = await connectSharedWorker();
  if (wsAdapter) {
    tap.transport = 'shared-worker';
  } else {
    wsAdapter = await connectDirectWs();
    tap.transport = 'direct-ws';
  }
  tap.ws = wsAdapter;
  if (!wsAdapter) { tap.close(); return {status: 'ws-failed', videoColorSpace: null, transport: null}; }
  window.__okWebRtcTap = tap;
  return {status: 'ok', videoColorSpace: tap.videoColorSpace || null, transport: tap.transport};
}"""

# Exact ITU-R YUV -> BGR 3x4 affine matrices for cv2.transform(yuv3_uint8, M) -> bgr_uint8.
_YUV2BGR_MATRICES: dict[tuple[int, bool], Any] | None = None


def _get_yuv2bgr_matrix(matrix_code: int, full_range: bool) -> Any | None:
    global _YUV2BGR_MATRICES
    if _YUV2BGR_MATRICES is None:
        import numpy as np

        sy_lim = 255.0 / 219.0
        sc_lim = 255.0 / 224.0
        # BT.709 (Kr=0.2126, Kb=0.0722, Kg=0.7152)
        b_u_709, g_u_709, g_v_709, r_v_709 = 1.8556, -0.18732427, -0.46812427, 1.5748
        # BT.601 (Kr=0.299, Kb=0.114, Kg=0.587)
        b_u_601, g_u_601, g_v_601, r_v_601 = 1.772, -0.34413629, -0.71413629, 1.402

        def _mat(sy: float, y_off: float, sc: float, bu: float, gu: float, gv: float, rv: float) -> Any:
            return np.array(
                [
                    [sy, sc * bu, 0.0, sy * (-y_off) + sc * bu * (-128.0)],
                    [sy, sc * gu, sc * gv, sy * (-y_off) + sc * (gu + gv) * (-128.0)],
                    [sy, 0.0, sc * rv, sy * (-y_off) + sc * rv * (-128.0)],
                ],
                dtype=np.float32,
            )

        _YUV2BGR_MATRICES = {
            (CS_MATRIX_BT709, False): _mat(sy_lim, 16.0, sc_lim, b_u_709, g_u_709, g_v_709, r_v_709),
            (CS_MATRIX_BT709, True): _mat(1.0, 0.0, 1.0, b_u_709, g_u_709, g_v_709, r_v_709),
            (CS_MATRIX_BT601, True): _mat(1.0, 0.0, 1.0, b_u_601, g_u_601, g_v_601, r_v_601),
        }
    return _YUV2BGR_MATRICES.get((matrix_code, full_range))


def decode_webrtc_frame_bgr(
    message: bytes | bytearray | memoryview,
    w: int,
    h: int,
    fmt: int,
    offsets: list[int],
    strides: list[int],
    cs_flags: int = 0,
) -> Any:
    """Decode a WebRTC VideoFrame binary payload to BGR uint8 with color-space accuracy."""
    import cv2
    import numpy as np

    def plane(i: int, rows: int, row_bytes: int) -> Any:
        return np.frombuffer(message, np.uint8, rows * strides[i], offsets[i]).reshape(rows, strides[i])[:, :row_bytes]

    if fmt == WEBRTC_FORMAT_BGRA:
        return cv2.cvtColor(plane(0, h, w * 4).reshape(h, w, 4), cv2.COLOR_BGRA2BGR)

    matrix_code = int(cs_flags) & 0x0F
    full_range = bool(int(cs_flags) & CS_FLAG_FULL_RANGE)
    custom_mat = _get_yuv2bgr_matrix(matrix_code, full_range)

    if fmt == WEBRTC_FORMAT_I420:
        cw, ch = (w + 1) // 2, (h + 1) // 2
        h2, w2 = (h // 2) * 2, (w // 2) * 2
        if custom_mat is not None and h2 > 0 and w2 > 0:
            y = np.ascontiguousarray(plane(0, h2, w2))
            u_small = np.ascontiguousarray(plane(1, ch, cw))[: h2 // 2, : w2 // 2]
            v_small = np.ascontiguousarray(plane(2, ch, cw))[: h2 // 2, : w2 // 2]
            u_up = cv2.resize(u_small, (w2, h2), interpolation=cv2.INTER_NEAREST)
            v_up = cv2.resize(v_small, (w2, h2), interpolation=cv2.INTER_NEAREST)
            return cv2.transform(cv2.merge((y, u_up, v_up)), custom_mat)
        if (
            w % 2 == 0
            and h % 2 == 0
            and strides == [w, cw, cw]
            and offsets[1] == offsets[0] + w * h
            and offsets[2] == offsets[1] + cw * ch
        ):
            yuv = np.frombuffer(message, np.uint8, w * h * 3 // 2, offsets[0]).reshape(h * 3 // 2, w)
        else:
            u = np.ascontiguousarray(plane(1, ch, cw))[: h // 2, : w // 2]
            v = np.ascontiguousarray(plane(2, ch, cw))[: h // 2, : w // 2]
            yuv = np.concatenate([plane(0, h2, w2), u.reshape(-1, w2), v.reshape(-1, w2)])
        return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)

    if fmt == WEBRTC_FORMAT_NV12:
        h2, w2 = (h // 2) * 2, (w // 2) * 2
        y = np.ascontiguousarray(plane(0, h2, w2))
        uv = np.ascontiguousarray(plane(1, h2 // 2, w2)).reshape(h2 // 2, w2 // 2, 2)
        if custom_mat is not None and h2 > 0 and w2 > 0:
            u_up = cv2.resize(uv[:, :, 0], (w2, h2), interpolation=cv2.INTER_NEAREST)
            v_up = cv2.resize(uv[:, :, 1], (w2, h2), interpolation=cv2.INTER_NEAREST)
            return cv2.transform(cv2.merge((y, u_up, v_up)), custom_mat)
        return cv2.cvtColorTwoPlane(y, uv, cv2.COLOR_YUV2BGR_NV12)

    raise ValueError(f"unsupported WebRTC frame format {fmt}")


def parse_webrtc_message(message: bytes | bytearray | memoryview) -> tuple[int, Any, Any, Any, int]:
    """Return (status, frame_bgr, content_rect, element_rect, cs_flags) from a tap message."""
    import numpy as np

    if len(message) < WEBRTC_HEADER_SIZE:
        return WEBRTC_STATUS_NO_FRAME, None, None, None, 0
    header = np.frombuffer(message, np.uint32, 12)
    if int(header[0]) != WEBRTC_MAGIC:
        return WEBRTC_STATUS_NO_FRAME, None, None, None, 0
    status = int(header[1])
    if status != WEBRTC_STATUS_FRAME:
        return status, None, None, None, 0
    w, h, fmt = int(header[2]), int(header[3]), int(header[4])
    offsets = [int(header[5 + i * 2]) + WEBRTC_HEADER_SIZE for i in range(3)]
    strides = [int(header[6 + i * 2]) for i in range(3)]
    cs_flags = int(header[11])
    rects = np.frombuffer(message, np.float32, 8, 48)
    frame = decode_webrtc_frame_bgr(message, w, h, fmt, offsets, strides, cs_flags=cs_flags)
    return status, frame, tuple(rects[:4]), tuple(rects[4:]), cs_flags

try:
    from ok.device.capture_methods.base import BaseCaptureMethod as _OkBaseCaptureMethod
    from ok.task.exceptions import CaptureBusyException, CaptureException
except ImportError:

    class CaptureException(RuntimeError):
        pass

    class CaptureBusyException(RuntimeError):
        pass

    class _OkBaseCaptureMethod:  # type: ignore[no-redef]
        name = "None"
        description = ""

        def __init__(self):
            self._size = (0, 0)
            self.exit_event = None

        @property
        def width(self):
            return self._size[0]

        @property
        def height(self):
            return self._size[1]

        def close(self):
            pass

        def connected(self):
            return False


_LOOPBACK_NO_PROXY_HOSTS = ("127.0.0.1", "localhost", "::1")


def ensure_loopback_no_proxy(env: dict[str, str] | None = None) -> None:
    """Ensure NO_PROXY/no_proxy exclude loopback whenever HTTP/HTTPS/ALL proxy env vars are set."""
    target = os.environ if env is None else env
    has_proxy = any(
        (target.get(k) or "").strip()
        for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    )
    if not has_proxy:
        return
    existing = (target.get("NO_PROXY") or target.get("no_proxy") or "").strip()
    items = [p.strip() for p in existing.split(",") if p.strip()]
    lower_set = {p.lower() for p in items}
    for host in _LOOPBACK_NO_PROXY_HOSTS:
        if host not in lower_set:
            items.append(host)
            lower_set.add(host)
    merged = ",".join(items)
    target["NO_PROXY"] = merged
    target["no_proxy"] = merged


def sanitize_account_tag(account_tag: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", (account_tag or "").strip()).strip("_")
    return safe or "default"


def resolve_profile_dir(profile_root: str | Path, account_tag: str) -> Path:
    return Path(profile_root) / sanitize_account_tag(account_tag)


def build_chromium_launch_args(
    width: int,
    height: int,
    *,
    headless: bool = True,
    mute_audio: bool = True,
    extra_args: list[str] | None = None,
    platform_name: str | None = None,
) -> list[str]:
    """Assemble Chromium CLI flags suitable for both Windows headless and Linux/Docker."""
    plat = platform_name or sys.platform
    args = [
        f"--window-size={width},{height}",
        "--force-device-scale-factor=1",
        "--high-dpi-support=1",
        "--lang=zh-CN",
        "--accept-lang=zh-CN,zh",
        "--disable-infobars",
        "--disable-blink-features=AutomationControlled",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWinOcclusion",
        "--autoplay-policy=no-user-gesture-required",
    ]
    if headless:
        args.append(f"--screen-info={{{width}x{height}}}")
    if mute_audio:
        args.append("--mute-audio")
    if plat != "win32":
        args.extend([
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu-sandbox",
        ])
    elif headless:
        args.append("--disable-gpu-sandbox")

    for arg in extra_args or []:
        if arg and arg not in args:
            args.append(arg)
    return args


def clean_profile_locks(profile_dir: Path) -> list[Path]:
    """Remove Chromium singleton lock files left behind after abrupt crashes."""
    removed: list[Path] = []
    if not profile_dir.exists():
        return removed
    for name in PROFILE_LOCK_FILES:
        target = profile_dir / name
        if target.exists() or target.is_symlink():
            try:
                target.unlink(missing_ok=True)
                removed.append(target)
            except OSError as e:
                logger.debug("Failed to remove profile lock %s: %s", target, e)
    return removed


def kill_stale_browser_processes(profile_dir: Path) -> list[int]:
    """Terminate lingering browser processes still holding ``profile_dir``."""
    try:
        import psutil
    except ImportError:
        return []

    target_str = str(profile_dir.resolve())
    killed: list[int] = []
    procs = []
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in STALE_BROWSER_NAMES:
                continue
            cmdline = " ".join(proc.info.get("cmdline") or [])
            if target_str in cmdline or str(profile_dir) in cmdline:
                proc.kill()
                killed.append(proc.pid)
                procs.append(proc)
        except Exception:
            continue
    if procs:
        try:
            psutil.wait_procs(procs, timeout=5)
        except Exception:
            pass
        logger.info("Cleaned %d stale browser process(es) for profile %s", len(killed), profile_dir)
    return killed


class HeadlessBrowserCaptureMethod(_OkBaseCaptureMethod):
    """Cross-platform Playwright headless capture method compatible with OK-NTE."""

    name = "Headless Browser Capture"
    description = "Cross-platform Playwright headless browser capture (WebRTC + CDP)"

    def __init__(self, config: dict[str, Any], exit_event: Any, global_config: Any = None):
        super().__init__()
        self.config = dict(config or {})
        self.exit_event = exit_event
        self.global_config = global_config

        res = self.config.get("resolution", (1920, 1080))
        self._size = (int(res[0]), int(res[1]))
        self.headless = bool(self.config.get("headless", True))
        self.mute_audio = bool(self.config.get("mute_audio", True))
        self.audio_capture_enabled = bool(self.config.get("audio_capture", False))
        self.capture_mode = self.config.get("capture", "webrtc")
        self.account_tag = sanitize_account_tag(self.config.get("account_tag", "default"))
        self.profile_dir = resolve_profile_dir(
            self.config.get("profile_root", "cache/playwright_headless"),
            self.account_tag,
        )
        if "cdp_url" in self.config and self.config["cdp_url"] is not None:
            raw_cdp = str(self.config["cdp_url"])
        elif "OKNTE_CDP_URL" in os.environ:
            raw_cdp = os.environ["OKNTE_CDP_URL"]
        elif "CGM_BROWSER_CDP_URL" in os.environ:
            raw_cdp = os.environ["CGM_BROWSER_CDP_URL"]
        else:
            raw_cdp = ""
        self.cdp_url = raw_cdp.strip()

        self.playwright = None
        self._cdp_browser = None
        self._owns_browser = True
        self._owns_context = False
        self.browser = None
        self.page = None
        self._cdp = None
        self._cdp_script_ids: list[str] = []
        self._webrtc = None
        self._tap_offset = (0.0, 0.0)
        self._next_tap_check = 0.0
        self._tap_installed = False
        self._tap_transport: str | None = None
        self._webrtc_no_frame_count = 0
        self._last_frame_ts = 0.0
        self._frame_source: str | None = None
        self._video_color_space: dict[str, Any] | None = None
        self._logged_video_cs_sig: str | None = None
        self._frame_lock = threading.Lock()
        self._loopback_origins: set[str] = set()
        self._last_http_error: tuple[int, str, float] | None = None
        self._last_dialog_message: str = ""
        self._last_navigated_at: float = 0.0
        self._console_errors: list[str] = []
        self._audio_lock = threading.Lock()
        self._audio_listeners: list[Any] = []
        self._audio_binding_page: Any = None
        self._audio_chunks_received: int = 0
        self._audio_forwarding: bool = False
        self._max_capture_fps: float = _resolve_max_capture_fps(self.config)
        self._last_frame_ts: float = 0.0
        self._input_active_lock = threading.Lock()
        self._input_active_count: int = 0
        self._input_seq: int = 0
        self._input_idle_event = threading.Event()
        self._input_idle_event.set()

        # Win32-compat attributes expected by some ok-script helpers
        self.hwnd = 0
        self.x_offset = 0
        self.y_offset = 0
        self.exe_full_path = self.config.get("executable_path") or ""

        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(
            target=self._start_loop, daemon=True, name="HeadlessPlaywrightLoop"
        )
        self.loop_thread.start()
        logger.info(
            "HeadlessBrowserCaptureMethod init size=%s headless=%s mode=%s profile=%s",
            self._size,
            self.headless,
            self.capture_mode,
            self.profile_dir,
        )

    def _start_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run_in_loop(self, coro: Any, timeout: float | None = None) -> Any:
        if not self.loop.is_running():
            coro.close()
            return None
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def _run_quietly(self, coro: Any, timeout: float = FRAME_SOURCE_TIMEOUT) -> Any:
        if not self.loop.is_running():
            coro.close()
            return None
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError as e:
            future.cancel()
            logger.debug("Playwright background call timed out: %s", e)
            return None
        except Exception as e:
            logger.debug("Playwright background call failed: %s", e)
            return None

    def begin_input_action(self) -> None:
        """Signal that a browser input action is executing so frame capture yields priority."""
        lock = getattr(self, "_input_active_lock", None)
        idle_ev = getattr(self, "_input_idle_event", None)
        if lock is not None:
            with lock:
                self._input_active_count = int(getattr(self, "_input_active_count", 0) or 0) + 1
                if idle_ev is not None:
                    idle_ev.clear()
        elif idle_ev is not None:
            idle_ev.clear()

    def end_input_action(self) -> None:
        """Release input priority and invalidate capture throttle so next_frame() is immediate."""
        lock = getattr(self, "_input_active_lock", None)
        idle_ev = getattr(self, "_input_idle_event", None)
        if lock is not None:
            with lock:
                cnt = max(0, int(getattr(self, "_input_active_count", 0) or 0) - 1)
                self._input_active_count = cnt
                if cnt == 0 and idle_ev is not None:
                    idle_ev.set()
        elif idle_ev is not None:
            idle_ev.set()
        self._input_seq = int(getattr(self, "_input_seq", 0) or 0) + 1
        self._last_frame_ts = 0.0

    def invalidate_capture_throttle(self) -> None:
        self._last_frame_ts = 0.0

    def get_abs_cords(self, x: int, y: int) -> tuple[int, int]:
        return int(x), int(y)

    def clickable(self) -> bool:
        return self.connected()

    def connected(self) -> bool:
        return self.page is not None and not self.page.is_closed()

    @property
    def frame_source(self) -> str:
        return self._frame_source or "none"

    @property
    def last_http_error(self) -> tuple[int, str, float] | None:
        return self._last_http_error

    def get_recent_console_errors(self, limit: int = 5) -> list[str]:
        n = max(1, int(limit or 5))
        return list(self._console_errors[-n:])

    # ── WebRTC / WebAudio PCM capture bridge ──

    def add_audio_listener(self, callback: Any) -> None:
        if not callable(callback):
            return
        with self._audio_lock:
            if callback not in self._audio_listeners:
                self._audio_listeners.append(callback)

    def remove_audio_listener(self, callback: Any) -> None:
        with self._audio_lock:
            try:
                self._audio_listeners.remove(callback)
            except ValueError:
                pass

    async def _set_audio_forwarding_async(self, enabled: bool) -> bool:
        page = getattr(self, "page", None)
        if page is None or page.is_closed():
            return False
        from plugins.headless_cloud.browser_audio import AUDIO_TAP_SET_FORWARDING_JS

        applied = False
        frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
        for frame in frames:
            try:
                await asyncio.wait_for(
                    frame.evaluate(AUDIO_TAP_SET_FORWARDING_JS, bool(enabled)),
                    timeout=1.5,
                )
                applied = True
            except Exception:
                continue
        return applied

    def set_audio_forwarding(self, enabled: bool, *, sync: bool = False) -> bool:
        """Toggle browser->Python audio PCM CDP forwarding to eliminate idle CDP contention."""
        flag = bool(enabled)
        lock = getattr(self, "_audio_lock", None)
        if lock is not None:
            with lock:
                prev = getattr(self, "_audio_forwarding", True)
                self._audio_forwarding = flag
        else:
            prev = getattr(self, "_audio_forwarding", True)
            self._audio_forwarding = flag

        if not getattr(self, "audio_capture_enabled", False):
            return flag
        if not sync and prev == flag:
            return flag
        loop = getattr(self, "loop", None)
        if loop is None or not loop.is_running():
            return flag
        if not self.connected():
            return flag
        if sync:
            self._run_quietly(self._set_audio_forwarding_async(flag), timeout=2.0)
        else:
            try:
                asyncio.run_coroutine_threadsafe(self._set_audio_forwarding_async(flag), loop)
            except Exception:
                pass
        return flag

    def dispatch_audio_pcm(self, b64_data: str, sample_rate: int = 48000, *, fmt: str = "int16") -> bool:
        """Decode browser-pushed base64 PCM once and fan out to registered listeners."""
        if not getattr(self, "_audio_forwarding", False):
            return False
        with self._audio_lock:
            listeners = list(self._audio_listeners)
        if not listeners or not b64_data:
            return False
        from plugins.headless_cloud.browser_audio import CAPTURE_SAMPLE_RATE, decode_pcm_base64

        try:
            sr = int(sample_rate or CAPTURE_SAMPLE_RATE)
        except (TypeError, ValueError):
            sr = CAPTURE_SAMPLE_RATE
        try:
            pcm = decode_pcm_base64(b64_data, fmt=fmt, src_rate=sr, target_rate=CAPTURE_SAMPLE_RATE)
        except Exception as exc:
            logger.debug("Failed decoding browser audio PCM chunk: %s", exc)
            return False
        if pcm.size == 0:
            return False
        with self._audio_lock:
            self._audio_chunks_received += 1
        for cb in listeners:
            try:
                cb(pcm, CAPTURE_SAMPLE_RATE)
            except Exception as exc:
                logger.debug("Audio PCM listener raised: %s", exc)
        return True

    def get_audio_tap_status(self) -> dict[str, Any]:
        with self._audio_lock:
            listener_count = len(self._audio_listeners)
            chunks_received = self._audio_chunks_received
        base: dict[str, Any] = {
            "enabled": bool(self.audio_capture_enabled),
            "forwarding": bool(getattr(self, "_audio_forwarding", True)),
            "connected": self.connected(),
            "listeners": listener_count,
            "chunks_received": chunks_received,
            "page_status": None,
        }
        if self.audio_capture_enabled and self.connected():
            res = self.evaluate_js(
                "() => (window.__oknteAudioTap && typeof window.__oknteAudioTap.status === 'function') "
                "? window.__oknteAudioTap.status() : null"
            )
            if isinstance(res, dict):
                base["page_status"] = res
        return base

    def start_browser(self) -> None:
        if self.connected():
            return
        nav_timeout = max(30.0, float(self.config.get("navigation_timeout", 60) or 60))
        self.run_in_loop(self._start_browser_async(), timeout=max(90.0, nav_timeout + 30.0))

    async def _start_browser_async(self) -> None:
        try:
            await self._launch_with_recovery_async()
        except Exception:
            await self._close_async()
            raise

    async def _launch_with_recovery_async(self) -> None:
        if self.cdp_url:
            try:
                await self._launch_browser_async()
            except Exception as first_err:
                logger.warning(
                    "Initial CDP browser attach to %s failed (%s); retrying once...",
                    self.cdp_url,
                    first_err,
                )
                await self._close_async()
                await asyncio.sleep(0.5)
                try:
                    await self._launch_browser_async()
                except Exception as second_err:
                    detail = str(second_err)
                    if str(first_err) and str(first_err) != detail:
                        detail = f"{detail} (initial attempt: {first_err})"
                    raise CaptureException(
                        f"Failed to attach to shared Chromium via CDP ({self.cdp_url}): {detail}"
                    ) from second_err
            return
        try:
            await self._launch_browser_async()
        except Exception as first_err:
            logger.warning(
                "Initial browser launch failed (%s); cleaning stale processes/locks and retrying once...",
                first_err,
            )
            await self._close_async()
            kill_stale_browser_processes(self.profile_dir)
            clean_profile_locks(self.profile_dir)
            try:
                await self._launch_browser_async()
            except Exception as second_err:
                if isinstance(second_err, CaptureException):
                    raise
                raise CaptureException(f"Failed to launch Chromium browser: {second_err}") from second_err

    async def _launch_browser_async(self) -> None:
        from playwright.async_api import async_playwright

        # Clean up any stale prior connection before creating a fresh Playwright instance
        if (
            self.playwright is not None
            or self.browser is not None
            or self.page is not None
            or self._cdp_browser is not None
        ):
            await self._close_async()

        # Guard Playwright Node driver & CDP HTTP/WS handshakes against external HTTP_PROXY/ALL_PROXY
        ensure_loopback_no_proxy()

        self.playwright = await async_playwright().start()
        self._loopback_origins = set()
        self._last_http_error = None
        self._console_errors = []
        width, height = self._size

        if self.cdp_url:
            logger.info("Connecting to external shared Chromium via CDP: %s", self.cdp_url)
            self._cdp_browser = await self.playwright.chromium.connect_over_cdp(self.cdp_url, timeout=15000)
            self._owns_browser = False
            if self._cdp_browser.contexts:
                self.browser = self._cdp_browser.contexts[0]
                self._owns_context = False
            else:
                self.browser = await self._cdp_browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=1,
                    locale="zh-CN",
                )
                self._owns_context = True
        else:
            self._owns_browser = True
            self._owns_context = False
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            args = build_chromium_launch_args(
                width,
                height,
                headless=self.headless,
                mute_audio=self.mute_audio,
                extra_args=list(self.config.get("args") or []),
            )

            common_kwargs: dict[str, Any] = {
                "user_data_dir": str(self.profile_dir),
                "headless": self.headless,
                "args": args,
                "viewport": {"width": width, "height": height},
                "device_scale_factor": 1,
                "locale": "zh-CN",
                "ignore_https_errors": False,
            }

            executable_path = (self.config.get("executable_path") or "").strip()
            if not executable_path and sys.platform != "win32":
                for candidate in (
                    "/usr/local/bin/chromium-container",
                    "/usr/bin/chromium",
                    "/usr/bin/chromium-browser",
                    "/usr/bin/google-chrome",
                ):
                    if os.path.isfile(candidate):
                        executable_path = candidate
                        break

            launch_errors: list[str] = []
            if executable_path:
                try:
                    logger.info("Launching Chromium via executable_path=%s", executable_path)
                    self.browser = await self.playwright.chromium.launch_persistent_context(
                        executable_path=executable_path, **common_kwargs
                    )
                except Exception as e:
                    launch_errors.append(f"executable_path({executable_path}): {e}")
            else:
                channels = list(self.config.get("channels") or ["msedge", "chrome", "chromium"])
                for channel in channels:
                    try:
                        logger.info("Attempting Playwright persistent context channel=%s", channel)
                        self.browser = await self.playwright.chromium.launch_persistent_context(
                            channel=channel, **common_kwargs
                        )
                        logger.info("Launched browser with channel=%s", channel)
                        break
                    except Exception as e:
                        launch_errors.append(f"channel({channel}): {e}")
                        logger.warning("Failed to launch channel %s: %s", channel, e)
                if self.browser is None:
                    try:
                        logger.info("Falling back to bundled Playwright Chromium")
                        self.browser = await self.playwright.chromium.launch_persistent_context(**common_kwargs)
                    except Exception as e:
                        launch_errors.append(f"bundled: {e}")

            if self.browser is None:
                raise CaptureException("Failed to launch Chromium browser: " + "; ".join(launch_errors))

        await asyncio.sleep(0.1)
        url = self.config.get("url") or "https://yh.wanmei.com/cloud/"

        # Select or create primary open page (filter out closed tabs on reused shared CDP Chromium)
        open_pages = [p for p in list(self.browser.pages) if not p.is_closed()]
        self.page = open_pages[0] if open_pages else await self.browser.new_page()
        for extra_page in open_pages:
            if extra_page is not self.page:
                try:
                    await extra_page.close()
                except Exception:
                    pass

        def _on_dialog(dialog) -> None:
            try:
                self._last_dialog_message = str(dialog.message or "").strip()
                logger.info("Auto-dismissed browser dialog: %s", self._last_dialog_message)
                asyncio.ensure_future(dialog.accept())
            except Exception:
                pass

        self.page.on("dialog", _on_dialog)

        # Track 5xx HTTP responses on the cloud origin for maintenance detection
        origin_host = urlsplit(url).netloc

        def _on_response(resp: Any) -> None:
            try:
                if resp.status >= 502 and urlsplit(resp.url).netloc == origin_host:
                    self._last_http_error = (resp.status, resp.url, time.monotonic())
            except Exception:
                pass

        self.page.on("response", _on_response)

        def _record_console_error(msg_text: str) -> None:
            clean = re.sub(r"\s+", " ", str(msg_text or "")).strip()[:280]
            if not clean:
                return
            if not self._console_errors or self._console_errors[-1] != clean:
                self._console_errors.append(clean)
                if len(self._console_errors) > 20:
                    del self._console_errors[:-20]

        def _on_console(msg: Any) -> None:
            try:
                if str(getattr(msg, "type", "") or "").lower() == "error":
                    txt = str(getattr(msg, "text", "") or "")
                    _record_console_error(f"console.error: {txt}")
                    logger.debug("Browser console error: %s", txt[:240])
            except Exception:
                pass

        def _on_pageerror(err: Any) -> None:
            try:
                txt = str(err or "")
                _record_console_error(f"pageerror: {txt}")
                logger.warning("Browser pageerror: %s", txt[:240])
            except Exception:
                pass

        self.page.on("console", _on_console)
        self.page.on("pageerror", _on_pageerror)

        # Open CDP session & enforce exact viewport + screen metrics (important in headless Chromium,
        # which otherwise defaults window.screen to 800x600 when no X11 display exists)
        self._cdp_script_ids = []
        try:
            self._cdp = await self.browser.new_cdp_session(self.page)
            await self._cdp.send(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                    "screenWidth": width,
                    "screenHeight": height,
                    "positionX": 0,
                    "positionY": 0,
                },
            )
        except Exception as e:
            logger.debug("CDP Emulation.setDeviceMetricsOverride skipped: %s", e)

        # Inject pointer-lock policy & WebRTC PeerConnection registry before navigating.
        # On shared CDP browsers, register via tracked CDP Page.addScriptToEvaluateOnNewDocument
        # so scripts can be cleanly removed on detach without accumulating across reconnects.
        init_scripts: list[str] = []
        pointer_lock_mode = self.config.get("fake_pointer_lock", True)
        if pointer_lock_mode is True:
            init_scripts.append(f"({FAKE_POINTER_LOCK_JS})()")
        elif pointer_lock_mode == "block":
            init_scripts.append(f"({BLOCK_POINTER_LOCK_JS})()")

        if self.capture_mode == "webrtc":
            try:
                from ok.device.capture_methods.browser_webrtc import PEER_CONNECTION_REGISTRY_JS

                init_scripts.append(f"({PEER_CONNECTION_REGISTRY_JS})()")
            except ImportError:
                logger.warning("ok.device.capture_methods.browser_webrtc unavailable; using screenshot capture.")
                self.capture_mode = "screenshot"

        if self.audio_capture_enabled:
            from plugins.headless_cloud.browser_audio import AUDIO_PCM_BINDING_NAME, AUDIO_TAP_INIT_JS

            if self._audio_binding_page is not self.page:
                def _on_audio_pcm(_source: Any, b64_data: str = "", sample_rate: int = 48000) -> None:
                    self.dispatch_audio_pcm(b64_data, sample_rate)

                try:
                    await self.page.expose_binding(AUDIO_PCM_BINDING_NAME, _on_audio_pcm)
                    self._audio_binding_page = self.page
                except Exception as exc:
                    if "already registered" in str(exc).lower():
                        self._audio_binding_page = self.page
                    else:
                        logger.warning("Failed to expose browser audio PCM binding: %s", exc)
            init_scripts.append(f"({AUDIO_TAP_INIT_JS})()")

        if init_scripts:
            if not self._owns_browser and self._cdp is not None:
                for src_js in init_scripts:
                    try:
                        res = await self._cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": src_js})
                        ident = res.get("identifier") if isinstance(res, dict) else None
                        if ident:
                            self._cdp_script_ids.append(str(ident))
                    except Exception as e:
                        logger.debug("CDP addScriptToEvaluateOnNewDocument skipped: %s", e)
            else:
                for src_js in init_scripts:
                    await self.browser.add_init_script(script=src_js)

        await self.page.set_viewport_size({"width": width, "height": height})

        nav_timeout = int(self.config.get("navigation_timeout", 60)) * 1000
        if self.page.url.rstrip("/") != url.rstrip("/"):
            await self.page.goto(url, timeout=nav_timeout, wait_until="domcontentloaded")
        self._last_navigated_at = time.monotonic()

        if pointer_lock_mode is True:
            try:
                await self.page.evaluate(FAKE_POINTER_LOCK_JS)
            except Exception:
                pass
        if self.capture_mode == "webrtc":
            try:
                from ok.device.capture_methods.browser_webrtc import PEER_CONNECTION_REGISTRY_JS

                await self.page.evaluate(PEER_CONNECTION_REGISTRY_JS)
            except Exception:
                pass
        if self.audio_capture_enabled:
            try:
                from plugins.headless_cloud.browser_audio import (
                    AUDIO_TAP_INIT_JS,
                    AUDIO_TAP_SET_FORWARDING_JS,
                )

                desired_forwarding = bool(getattr(self, "_audio_forwarding", False))
                for frame in [self.page.main_frame] + [f for f in self.page.frames if f != self.page.main_frame]:
                    try:
                        await frame.evaluate(AUDIO_TAP_INIT_JS)
                        await frame.evaluate(AUDIO_TAP_SET_FORWARDING_JS, desired_forwarding)
                    except Exception:
                        continue
            except Exception as exc:
                logger.debug("Initial audio tap evaluation skipped: %s", exc)

        try:
            await self.page.bring_to_front()
        except Exception as exc:
            logger.debug("page.bring_to_front() skipped: %s", exc)

        logger.info("Headless browser ready at %s (%dx%d)", self.page.url, width, height)

    @staticmethod
    def _force_terminate_playwright_driver(pw: Any) -> None:
        """Last-resort fallback to terminate a hung Playwright Node.js driver transport/subprocess."""
        if pw is None:
            return
        candidates: list[Any] = []
        stop_fn = getattr(pw, "stop", None)
        stop_owner = getattr(stop_fn, "__self__", None)
        for root in (pw, getattr(pw, "_impl_obj", None), stop_owner):
            if root is None:
                continue
            for holder in (
                root,
                getattr(root, "_client", None),
                getattr(root, "_connection", None),
            ):
                if holder is None:
                    continue
                transport = getattr(holder, "_transport", None)
                if transport is not None and transport not in candidates:
                    candidates.append(transport)
                conn = getattr(holder, "_connection", None)
                if conn is not None:
                    tr = getattr(conn, "_transport", None)
                    if tr is not None and tr not in candidates:
                        candidates.append(tr)
        for transport in candidates:
            for method_name in ("request_stop", "dispose"):
                fn = getattr(transport, method_name, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
            proc = getattr(transport, "_proc", None)
            if proc is not None and getattr(proc, "returncode", None) is None:
                try:
                    proc.terminate()
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    async def _cancel_pending_tasks_async(self) -> None:
        current = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks(self.loop) if t is not current and not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=2.0)

    async def _close_async(self) -> None:
        try:
            cdp = self._cdp
            self._cdp = None
            script_ids = list(self._cdp_script_ids)
            self._cdp_script_ids = []
            if cdp is not None:
                for sid in script_ids:
                    try:
                        await asyncio.wait_for(
                            cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": sid}),
                            timeout=1.5,
                        )
                    except Exception:
                        pass
                if not self._owns_browser:
                    try:
                        await asyncio.wait_for(
                            cdp.send("Emulation.clearDeviceMetricsOverride"),
                            timeout=1.5,
                        )
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(cdp.detach(), timeout=1.5)
                except Exception:
                    pass

            old_page = self.page
            self.page = None
            self._audio_binding_page = None
            if old_page is not None:
                if self.audio_capture_enabled:
                    try:
                        from plugins.headless_cloud.browser_audio import AUDIO_TAP_STOP_JS

                        for frame in list(getattr(old_page, "frames", None) or []):
                            try:
                                await asyncio.wait_for(frame.evaluate(AUDIO_TAP_STOP_JS), timeout=0.8)
                            except Exception:
                                continue
                    except Exception:
                        pass
                try:
                    open_count = (
                        len([p for p in list(self.browser.pages) if not p.is_closed()])
                        if self.browser is not None
                        else 0
                    )
                    if not self._owns_browser and not self._owns_context and self.browser is not None and open_count <= 1:
                        # Clear beforeunload guards & close active WebRTC peers so tab teardown never hangs
                        try:
                            await asyncio.wait_for(
                                old_page.evaluate(
                                    "() => { try { window.onbeforeunload = null; } catch (e) {} "
                                    "try { if (window.__okWebRtcTap) window.__okWebRtcTap.close(); } catch (e) {} "
                                    "try { for (const pc of (window.__okPeerConnections || [])) { "
                                    "try { pc.close(); } catch (e) {} } } catch (e) {} }"
                                ),
                                timeout=1.5,
                            )
                        except Exception:
                            pass
                        # Prefer fresh-tab replacement so Chromium destroys old WebContents & renderer heap
                        # while preserving 1 open tab to keep external shared Chromium alive.
                        replaced = False
                        new_page_fn = getattr(self.browser, "new_page", None)
                        if callable(new_page_fn):
                            try:
                                blank = await asyncio.wait_for(new_page_fn(), timeout=2.0)
                                if blank is not None and blank is not old_page:
                                    try:
                                        await asyncio.wait_for(old_page.close(), timeout=2.0)
                                        replaced = True
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                        if not replaced:
                            try:
                                await asyncio.wait_for(old_page.goto("about:blank", timeout=2000), timeout=2.5)
                            except Exception:
                                try:
                                    await asyncio.wait_for(old_page.close(), timeout=1.5)
                                except Exception:
                                    pass
                    else:
                        await asyncio.wait_for(old_page.close(), timeout=2.0)
                except Exception:
                    pass

            browser = self.browser
            self.browser = None
            owns_browser = self._owns_browser
            owns_context = self._owns_context
            self._owns_context = False
            if browser is not None and (owns_browser or owns_context):
                try:
                    await asyncio.wait_for(browser.close(), timeout=2.5)
                except Exception:
                    pass

            cdp_browser = self._cdp_browser
            self._cdp_browser = None
            if cdp_browser is not None and callable(getattr(cdp_browser, "close", None)):
                try:
                    await asyncio.wait_for(cdp_browser.close(), timeout=2.0)
                except Exception:
                    pass
        finally:
            pw = self.playwright
            if pw is not None:
                try:
                    await asyncio.wait_for(pw.stop(), timeout=5.0)
                    self.playwright = None
                except BaseException:
                    self._force_terminate_playwright_driver(pw)
                    self.playwright = None

    def close(self) -> None:
        logger.info("Closing HeadlessBrowserCaptureMethod")
        with self._audio_lock:
            self._audio_listeners.clear()
            self._audio_binding_page = None
        webrtc = self._webrtc
        self._webrtc = None
        if webrtc is not None:
            try:
                webrtc.close()
            except Exception:
                pass

        if self.loop.is_running():
            try:
                self.run_in_loop(self._close_async(), timeout=20.0)
            except Exception as e:
                logger.debug("Error during _close_async: %s", e)
            if self.playwright is not None:
                self._force_terminate_playwright_driver(self.playwright)
                self.playwright = None
            try:
                self.run_in_loop(self._cancel_pending_tasks_async(), timeout=3.0)
            except Exception as e:
                logger.debug("Error cancelling pending event loop tasks: %s", e)
            try:
                self.loop.call_soon_threadsafe(self.loop.stop)
            except Exception:
                pass
        elif self.playwright is not None:
            self._force_terminate_playwright_driver(self.playwright)
            self.playwright = None
        if self.loop_thread.is_alive():
            self.loop_thread.join(timeout=3.0)
        if not self.loop.is_running() and not self.loop.is_closed():
            try:
                self.loop.close()
            except Exception:
                pass
        self.page = None
        self.browser = None
        self._cdp = None
        self._cdp_browser = None
        self.playwright = None
        self._owns_context = False
        self._frame_source = None
        self._video_color_space = None
        self._logged_video_cs_sig = None
        self._tap_installed = False
        self._tap_transport = None
        self._webrtc_no_frame_count = 0
        self._last_frame_ts = 0.0

    # ── Frame capture (OK-NTE BaseCaptureMethod interface) ──

    def do_get_frame(self):
        return self.do_get_frame_wait(0)

    def do_get_frame_wait(self, timeout: float):
        if self.exit_event is not None and self.exit_event.is_set():
            return None
        if not self.connected():
            return None

        acquired = self._frame_lock.acquire(timeout=timeout) if timeout > 0 else self._frame_lock.acquire(False)
        if not acquired:
            raise CaptureBusyException("Headless browser capture is busy")
        try:
            if self.capture_mode == "webrtc":
                frame = self._webrtc_frame()
                if frame is not None:
                    self._set_frame_source("WebRTC video")
                    return frame
            frame = self._screenshot_frame()
            if frame is not None:
                self._set_frame_source("Playwright screenshot")
            return frame
        finally:
            self._frame_lock.release()

    def _set_frame_source(self, source: str) -> None:
        if source != self._frame_source:
            logger.info("HeadlessBrowserCaptureMethod capturing from %s", source)
            self._frame_source = source

    @property
    def video_color_space(self) -> dict[str, Any] | None:
        return dict(self._video_color_space) if isinstance(self._video_color_space, dict) else None

    def _record_video_color_space(self, info: dict[str, Any] | None, cs_flags: int | None = None) -> None:
        if isinstance(info, dict):
            self._video_color_space = dict(info)
            sig = (
                f"fmt={info.get('format')}|primaries={info.get('primaries')}|"
                f"transfer={info.get('transfer')}|matrix={info.get('matrix')}|"
                f"fullRange={info.get('fullRange')}|size={info.get('width')}x{info.get('height')}"
            )
        elif cs_flags is not None and self._video_color_space is None:
            matrix_code = int(cs_flags) & 0x0F
            matrix_name = {
                CS_MATRIX_UNSPECIFIED: "unspecified",
                CS_MATRIX_BT709: "bt709",
                CS_MATRIX_BT601: "bt601",
                CS_MATRIX_RGB: "rgb",
            }.get(matrix_code, f"code:{matrix_code}")
            full_range = bool(int(cs_flags) & CS_FLAG_FULL_RANGE)
            self._video_color_space = {
                "format": None,
                "primaries": None,
                "transfer": None,
                "matrix": matrix_name,
                "fullRange": full_range,
                "cs_flags": int(cs_flags),
            }
            sig = f"matrix={matrix_name}|fullRange={full_range}|flags={int(cs_flags)}"
        else:
            return

        if sig != self._logged_video_cs_sig:
            self._logged_video_cs_sig = sig
            cs = self._video_color_space or {}
            logger.info(
                "WebRTC VideoFrame colorSpace: format=%s primaries=%s transfer=%s matrix=%s fullRange=%s",
                cs.get("format"),
                cs.get("primaries"),
                cs.get("transfer"),
                cs.get("matrix"),
                cs.get("fullRange"),
            )

    def _webrtc_frame(self):
        try:
            from ok.device.capture_methods.browser_webrtc import (
                STATUS_ENDED,
                WebRtcFrameReceiver,
                place_in_viewport,
            )
        except ImportError:
            return None

        if (self.exit_event is not None and self.exit_event.is_set()) or not self.connected():
            return None

        webrtc = self._webrtc
        if webrtc is None:
            webrtc = WebRtcFrameReceiver()
            self._webrtc = webrtc

        now = time.monotonic()
        # Once the WebRTC loopback socket is live and the tap has been installed, do NOT
        # periodically call frame.evaluate(WEBRTC_COLOR_AWARE_TAP_JS) on the Playwright loop:
        # synchronous CDP evaluate calls stall next_frame() for 4-7.5s under load. Rely on
        # STATUS_ENDED, socket drops (request() -> None), and sustained STATUS_NO_FRAME to
        # trigger immediate re-installation.
        webrtc_live = getattr(webrtc, "sock", None) is not None and bool(getattr(self, "_tap_installed", False))
        if not webrtc_live and now >= self._next_tap_check:
            self._next_tap_check = now + TAP_CHECK_INTERVAL
            result, offset = self._run_quietly(self._install_tap_async(webrtc)) or ("error", None)
            webrtc = self._webrtc
            if webrtc is None or (self.exit_event is not None and self.exit_event.is_set()) or not self.connected():
                return None
            if result != "ok":
                if result == "ws-failed":
                    logger.warning(
                        "WebRTC tap loopback connection failed; retrying in %.0fs",
                        TAP_RETRY_AFTER_FAILURE,
                    )
                    self._next_tap_check = time.monotonic() + TAP_RETRY_AFTER_FAILURE
                self._tap_installed = False
                webrtc.disconnect()
                return None
            self._tap_offset = offset or (0.0, 0.0)
            self._tap_installed = True
            self._webrtc_no_frame_count = 0

        webrtc = self._webrtc
        if webrtc is None or (self.exit_event is not None and self.exit_event.is_set()) or not self.connected():
            return None

        # Input priority gate: briefly wait if a browser input action is active so capture
        # does not race Chromium renderer input ACKs.
        idle_ev = getattr(self, "_input_idle_event", None)
        if idle_ev is not None and not idle_ev.is_set():
            idle_ev.wait(timeout=INPUT_PRIORITY_WAIT_SEC)
            if (self.exit_event is not None and self.exit_event.is_set()) or not self.connected():
                return None

        # Cap WebRTC capture FPS so tight wait_until loops never saturate Chromium's renderer
        # main thread with back-to-back 3MB VideoFrame.copyTo() + WebSocket transfers.
        max_fps = float(getattr(self, "_max_capture_fps", DEFAULT_MAX_CAPTURE_FPS) or 0.0)
        if max_fps > 0.0:
            last_ts = float(getattr(self, "_last_frame_ts", 0.0) or 0.0)
            if last_ts > 0.0:
                min_interval = 1.0 / max_fps
                remaining = min_interval - (time.monotonic() - last_ts)
                if remaining > 0.0:
                    if self.exit_event is not None:
                        if self.exit_event.wait(timeout=remaining):
                            return None
                    else:
                        time.sleep(remaining)

        input_seq_before = int(getattr(self, "_input_seq", 0) or 0)
        message = webrtc.request()
        if message is None:
            if getattr(webrtc, "sock", None) is None:
                self._tap_installed = False
                self._next_tap_check = 0.0
                self._webrtc_no_frame_count = 0
            return None
        status, frame, content_rect, element_rect, cs_flags = parse_webrtc_message(message)
        if status == STATUS_ENDED:
            webrtc.disconnect()
            self._tap_installed = False
            self._tap_transport = None
            self._next_tap_check = 0.0
            self._webrtc_no_frame_count = 0
            self._logged_video_cs_sig = None
            return None
        if frame is None:
            no_frame_count = int(getattr(self, "_webrtc_no_frame_count", 0) or 0) + 1
            self._webrtc_no_frame_count = no_frame_count
            if no_frame_count >= WEBRTC_MAX_CONSECUTIVE_NO_FRAME:
                webrtc.disconnect()
                self._tap_installed = False
                self._next_tap_check = 0.0
                self._webrtc_no_frame_count = 0
            return None
        self._webrtc_no_frame_count = 0
        # Only stamp _last_frame_ts if no input action finished while request() was in flight.
        if int(getattr(self, "_input_seq", 0) or 0) == input_seq_before:
            self._last_frame_ts = time.monotonic()
        if self._logged_video_cs_sig is None:
            self._record_video_color_space(None, cs_flags=cs_flags)
        return place_in_viewport(frame, content_rect, element_rect, self._size, self._tap_offset)

    async def _install_tap_async(self, webrtc: Any = None):
        page = self.page
        receiver = webrtc if webrtc is not None else self._webrtc
        if page is None or receiver is None or (self.exit_event is not None and self.exit_event.is_set()):
            return "no-video", None
        ws_url = getattr(receiver, "url", None)
        if not ws_url:
            return "no-video", None
        frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
        result = "no-video"
        for frame in frames:
            if self._webrtc is None or (self.exit_event is not None and self.exit_event.is_set()):
                return "closed", None
            try:
                await self._allow_loopback_async(frame.url)
                eval_res = await frame.evaluate(WEBRTC_COLOR_AWARE_TAP_JS, {"wsUrl": ws_url})
                if isinstance(eval_res, dict):
                    status = str(eval_res.get("status") or "no-video")
                    cs_info = eval_res.get("videoColorSpace")
                    transport = eval_res.get("transport")
                else:
                    status = str(eval_res or "no-video")
                    cs_info = None
                    transport = None
                if status == "ws-failed":
                    result = status
                if status != "ok":
                    continue
                if isinstance(cs_info, dict):
                    self._record_video_color_space(cs_info)
                if transport and transport != getattr(self, "_tap_transport", None):
                    self._tap_transport = str(transport)
                    logger.info("WebRTC frame tap connected via %s", self._tap_transport)
                if frame == page.main_frame:
                    return "ok", (0.0, 0.0)
                box = await (await frame.frame_element()).bounding_box()
                if box is not None:
                    return "ok", (box["x"], box["y"])
            except Exception as e:
                logger.debug("WebRTC tap skipped in %s: %s", frame.url, e)
        return result, None

    async def _allow_loopback_async(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin in self._loopback_origins:
            return
        self._loopback_origins.add(origin)
        browser = self.browser
        if browser is None:
            return
        try:
            await browser.grant_permissions(["local-network-access"], origin=origin)
        except Exception:
            pass

    def _screenshot_frame(self):
        page = self.page
        if page is None or (self.exit_event is not None and self.exit_event.is_set()):
            return None
        data = self._run_quietly(page.screenshot(type="png", timeout=SCREENSHOT_TIMEOUT_MS))
        if not data:
            return None
        import cv2
        import numpy as np

        return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

    # ── Fast Web preview & raw screenshot helpers ──

    def capture_jpeg(self, quality: int = 75, width: int | None = None) -> bytes | None:
        """Capture viewport JPEG directly from Chromium compositor via CDP (fast & low CPU)."""
        if not self.connected():
            return None
        vw, vh = self._size
        scale = min(1.0, max(0.2, width / vw)) if (width and vw > 0) else 1.0
        q = max(10, min(95, int(quality)))

        async def _cdp_shot() -> bytes | None:
            if self._cdp is not None:
                try:
                    res = await self._cdp.send(
                        "Page.captureScreenshot",
                        {
                            "format": "jpeg",
                            "quality": q,
                            "clip": {"x": 0, "y": 0, "width": vw, "height": vh, "scale": scale},
                        },
                    )
                    return base64.b64decode(res["data"])
                except Exception as e:
                    logger.debug("CDP captureScreenshot failed, falling back to Playwright JPEG: %s", e)
            return await self.page.screenshot(type="jpeg", quality=q, timeout=SCREENSHOT_TIMEOUT_MS)

        return self._run_quietly(_cdp_shot(), timeout=10.0)

    def capture_png(self) -> bytes | None:
        if not self.connected():
            return None
        return self._run_quietly(self.page.screenshot(type="png", timeout=SCREENSHOT_TIMEOUT_MS), timeout=10.0)

    def has_live_webrtc_video(self) -> bool:
        """Return True when the cloud game WebRTC video stream is actively playing.

        Checks both the active ``ok-script`` WebRTC tap (if already started) and
        live browser DOM/RTCPeerConnection state across all frames so ``enter_game()``
        can reliably detect stream startup before ``do_get_frame()`` is ever invoked.
        Static lobby background ``<video>`` elements (which lack a live ``MediaStream``
        ``srcObject``) are explicitly ignored.
        """
        webrtc = self._webrtc
        if self._frame_source == "WebRTC video" and webrtc is not None and webrtc.connected:
            return True
        if not self.connected():
            return False
        return bool(self._run_quietly(self._detect_live_game_stream_async(), timeout=5.0))

    async def _detect_live_game_stream_async(self) -> bool:
        page = self.page
        if page is None:
            return False
        script = r"""() => {
          const isLargeVisible = (el, minW, minH) => {
            if (!el) return false;
            try {
              const st = window.getComputedStyle(el);
              if (!st || st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
              const r = el.getBoundingClientRect();
              return r.width >= minW && r.height >= minH;
            } catch (e) {
              return false;
            }
          };

          // 0. Welink priority signal: #gameVideo #WelinkGameVideo / #game-video #WelinkGameVideo
          // Supports both <video> (WebRTC / WL_RTC MediaStreamTrackGenerator) and <canvas> (WL_RTC OffscreenCanvas / SRS)
          const gameWrap = document.getElementById('gameVideo') || document.getElementById('game-video');
          if (gameWrap) {
            const wv = gameWrap.querySelector('video#WelinkGameVideo') || gameWrap.querySelector('video');
            if (wv && isLargeVisible(wv, 320, 180) && wv.readyState >= 2 && wv.videoWidth >= 320 && !wv.ended) {
              const srcObj = wv.srcObject;
              if (srcObj && typeof srcObj.getVideoTracks === 'function') {
                const tracks = srcObj.getVideoTracks();
                if (tracks.some((t) => t && t.readyState === 'live')) return true;
              }
            }
            const wc = gameWrap.querySelector('canvas#WelinkGameVideo') || gameWrap.querySelector('canvas');
            const loadingLayer = document.querySelector('.game-loading-layer');
            const loadingHidden = !loadingLayer || !isLargeVisible(loadingLayer, 10, 10);
            if (wc && loadingHidden && isLargeVisible(wc, 320, 180) && wc.width >= 320 && wc.height >= 180) {
              return true;
            }
          }

          // 1. Primary signal: visible <video> bound to a live MediaStream (skipping silent keepalive mp4)
          const videos = Array.from(document.querySelectorAll('video')).filter(
            (v) => !String(v.currentSrc || v.src || '').includes('silent.')
          );
          for (const v of videos) {
            if (!isLargeVisible(v, 320, 180)) continue;
            const srcObj = v.srcObject;
            if (srcObj && typeof srcObj.getVideoTracks === 'function') {
              const tracks = srcObj.getVideoTracks();
              const hasLiveTrack = tracks.some((t) => t && t.readyState === 'live');
              if (hasLiveTrack && v.readyState >= 2 && v.videoWidth > 0 && v.videoHeight > 0 && !v.ended) {
                return true;
              }
            }
          }

          // 2. Secondary signal: connected RTCPeerConnection with live remote video receiver + large video/canvas
          const pcs = Array.isArray(window.__okPeerConnections) ? window.__okPeerConnections : [];
          let pcVideoLive = false;
          for (const pc of pcs) {
            if (!pc) continue;
            const cs = String(pc.connectionState || '').toLowerCase();
            const ice = String(pc.iceConnectionState || '').toLowerCase();
            if (cs !== 'connected' && ice !== 'connected' && ice !== 'completed') continue;
            try {
              const receivers = typeof pc.getReceivers === 'function' ? pc.getReceivers() : [];
              if (receivers.some((r) => r && r.track && r.track.kind === 'video' && r.track.readyState === 'live')) {
                pcVideoLive = true;
                break;
              }
            } catch (e) {}
          }
          if (pcVideoLive) {
            for (const v of videos) {
              if (isLargeVisible(v, 640, 360) && v.readyState >= 2 && v.videoWidth > 0 && !v.ended) {
                return true;
              }
            }
            const canvases = Array.from(document.querySelectorAll('canvas'));
            for (const c of canvases) {
              if (isLargeVisible(c, 640, 360) && c.width >= 320 && c.height >= 180) {
                return true;
              }
            }
          }
          return false;
        }"""
        frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
        for frame in frames:
            try:
                if await frame.evaluate(script):
                    return True
            except Exception:
                continue
        return False

    # ── Remote interaction & DOM inspection helpers (for Web UI, Operator API & KuroCloud) ──

    def focus_game_surface(self) -> bool:
        """Non-destructively focus the active cloud-game <video>/<canvas> element for keyboard/mouse input."""
        if not self.connected():
            return False

        async def _act() -> bool:
            page = self.page
            if page is None:
                return False
            try:
                await page.bring_to_front()
            except Exception:
                pass
            script = """() => {
              try { window.focus(); } catch (e) {}
              const isLarge = (el) => {
                if (!el || !el.getBoundingClientRect) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 200 && r.height >= 120;
              };
              let best = null;
              const preferred = document.querySelector(
                '#gameVideo #WelinkGameVideo, #game-video #WelinkGameVideo, #WelinkGameVideo'
              );
              if (isLarge(preferred)) {
                best = preferred;
              } else {
                const candidates = Array.from(document.querySelectorAll('video, canvas'));
                let bestArea = 0;
                for (const el of candidates) {
                  if (!isLarge(el)) continue;
                  const r = el.getBoundingClientRect();
                  const area = r.width * r.height;
                  if (area > bestArea) {
                    bestArea = area;
                    best = el;
                  }
                }
              }
              if (best) {
                try {
                  if (!best.hasAttribute('tabindex')) best.setAttribute('tabindex', '-1');
                  best.focus({ preventScroll: true });
                } catch (e) {}
                try {
                  const r = best.getBoundingClientRect();
                  const cx = Math.round(r.left + r.width / 2);
                  const cy = Math.round(r.top + r.height / 2);
                  const focusEv = typeof FocusEvent === 'function'
                    ? new FocusEvent('focus', { bubbles: false })
                    : new Event('focus');
                  const enterEv = new MouseEvent('mouseenter', {
                    bubbles: false,
                    cancelable: false,
                    view: window,
                    clientX: cx,
                    clientY: cy,
                  });
                  best.dispatchEvent(focusEv);
                  best.dispatchEvent(enterEv);
                  const parent = best.parentElement;
                  if (parent && (parent.id === 'gameVideo' || parent.id === 'game-video')) {
                    parent.dispatchEvent(new MouseEvent('mouseenter', {
                      bubbles: false,
                      cancelable: false,
                      view: window,
                      clientX: cx,
                      clientY: cy,
                    }));
                  }
                } catch (e) {}
                return true;
              }
              if (document.body && typeof document.body.focus === 'function') {
                try { document.body.focus({ preventScroll: true }); } catch (e) {}
              }
              return false;
            }"""
            frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
            for frame in frames:
                try:
                    if await frame.evaluate(script):
                        return True
                except Exception:
                    continue
            return False

        return bool(self._run_quietly(_act(), timeout=3.0))

    def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            fx, fy = float(x), float(y)
            vw, vh = self._size
            dx = -1.0 if fx > 0 else 1.0
            dy = -1.0 if fy > 0 else 1.0
            pre_x = max(0.0, min(float(vw - 1), fx + dx)) if vw > 1 else max(0.0, fx + dx)
            pre_y = max(0.0, min(float(vh - 1), fy + dy)) if vh > 1 else max(0.0, fy + dy)
            mouse = self.page.mouse
            await mouse.move(pre_x, pre_y)
            await mouse.move(fx, fy)
            await asyncio.sleep(0.04)
            hold_sec = max(0.05, float(max(0, int(delay_ms))) / 1000.0)
            await mouse.down(button=button)
            try:
                await asyncio.sleep(hold_sec)
            finally:
                await mouse.up(button=button)
            return True

        return bool(self._run_quietly(_act(), timeout=10.0))

    def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            fx, fy = float(x), float(y)
            if action == "down":
                if fx >= 0 and fy >= 0:
                    await self.page.mouse.move(fx, fy)
                await self.page.mouse.down(button=button)
            elif action == "move":
                await self.page.mouse.move(fx, fy)
            elif action == "up":
                if fx >= 0 and fy >= 0:
                    await self.page.mouse.move(fx, fy)
                await self.page.mouse.up(button=button)
            else:
                raise ValueError(f"Unsupported pointer action: {action}")
            return True

        return bool(self._run_quietly(_act(), timeout=10.0))

    def remote_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 350,
        steps: int = 16,
        button: str = "left",
        human_like: bool = False,
    ) -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            import random

            sx, sy = float(x1), float(y1)
            ex, ey = float(x2), float(y2)
            dx, dy = ex - sx, ey - sy
            n = max(4, min(60, int(steps)))
            await self.page.mouse.move(sx, sy)
            await self.page.mouse.down(button=button)
            if human_like and (abs(dx) >= 10.0 or abs(dy) >= 10.0):
                # Smooth ease-out deceleration with subtle natural overshoot & settle
                # strictly targeting the human-chosen (ex, ey) destination.
                overshoot_x = random.uniform(2.0, 5.5) * (1.0 if dx >= 0 else -1.0) if abs(dx) >= 24.0 else 0.0
                total_s = max(0.28, float(duration_ms) / 1000.0)
                main_steps = max(8, min(32, n))
                settle_steps = 3 if overshoot_x else 0
                step_sleep = total_s / max(1, main_steps + settle_steps)
                for i in range(1, main_steps + 1):
                    t = i / main_steps
                    ease = 1.0 - (1.0 - t) ** 2.4
                    jitter_x = random.uniform(-0.6, 0.6) if i < main_steps else 0.0
                    jitter_y = random.uniform(-1.1, 1.1) if i < main_steps else 0.0
                    cx = sx + (dx + overshoot_x) * ease + jitter_x
                    cy = sy + dy * ease + jitter_y
                    await self.page.mouse.move(cx, cy)
                    await asyncio.sleep(max(0.008, step_sleep * random.uniform(0.75, 1.3)))
                if settle_steps:
                    start_back_x = sx + dx + overshoot_x
                    for j in range(1, settle_steps + 1):
                        r = j / settle_steps
                        cx = start_back_x + (ex - start_back_x) * r
                        cy = ey + (random.uniform(-0.5, 0.5) if j < settle_steps else 0.0)
                        await self.page.mouse.move(cx, cy)
                        await asyncio.sleep(max(0.012, step_sleep * random.uniform(0.9, 1.4)))
                await self.page.mouse.move(ex, ey)
                await asyncio.sleep(random.uniform(0.04, 0.09))
            else:
                sleep_s = max(0.005, (duration_ms / 1000.0) / n)
                for i in range(1, n + 1):
                    ratio = i / n
                    await self.page.mouse.move(sx + dx * ratio, sy + dy * ratio)
                    await asyncio.sleep(sleep_s)
            await self.page.mouse.up(button=button)
            return True

        return bool(self._run_quietly(_act(), timeout=15.0))

    def remote_wheel(self, x: float, y: float, delta_y: float = 0, delta_x: float = 0) -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            if x >= 0 and y >= 0:
                await self.page.mouse.move(float(x), float(y))
            await self.page.mouse.wheel(float(delta_x), float(delta_y))
            return True

        return bool(self._run_quietly(_act(), timeout=10.0))

    def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            if action == "down":
                await self.page.keyboard.down(key)
            elif action == "up":
                await self.page.keyboard.up(key)
            else:
                await self.page.keyboard.press(key, delay=max(0, int(delay_ms)))
            return True

        return bool(self._run_quietly(_act(), timeout=10.0))

    def remote_type_text(self, text: str, delay_ms: int = 20) -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            await self.page.keyboard.type(str(text), delay=max(0, int(delay_ms)))
            return True

        return bool(self._run_quietly(_act(), timeout=15.0))

    def remote_mouse_delta(
        self,
        dx: int,
        dy: int,
        *,
        steps: int = 5,
        delay: float = 0.005,
    ) -> bool:
        """Dispatch relative mouse movement (movementX/movementY) for 3D camera rotation in cloud games."""
        if not self.connected():
            return False

        async def _act() -> bool:
            abs_steps = max(1, int(steps))
            base_dx = int(dx) // abs_steps
            rem_dx = int(dx) - base_dx * abs_steps
            base_dy = int(dy) // abs_steps
            rem_dy = int(dy) - base_dy * abs_steps

            for _ in range(abs_steps):
                step_dx = base_dx + (1 if rem_dx > 0 else (-1 if rem_dx < 0 else 0))
                step_dy = base_dy + (1 if rem_dy > 0 else (-1 if rem_dy < 0 else 0))
                if rem_dx > 0:
                    rem_dx -= 1
                elif rem_dx < 0:
                    rem_dx += 1
                if rem_dy > 0:
                    rem_dy -= 1
                elif rem_dy < 0:
                    rem_dy += 1
                if step_dx == 0 and step_dy == 0:
                    continue
                await self.page.evaluate(
                    """([mx, my]) => {
                        const target =
                            document.pointerLockElement ||
                            document.querySelector('#gameVideo #WelinkGameVideo') ||
                            document.querySelector('#gameVideo video') ||
                            document.querySelector('#game-video #WelinkGameVideo') ||
                            document.querySelector('#game-video video') ||
                            document.querySelector('video, canvas') ||
                            document.body ||
                            document;
                        const rect = target && target.getBoundingClientRect ? target.getBoundingClientRect() : null;
                        const cx = rect ? Math.round(rect.left + rect.width / 2) : Math.round(window.innerWidth / 2);
                        const cy = rect ? Math.round(rect.top + rect.height / 2) : Math.round(window.innerHeight / 2);
                        const evInit = {
                            bubbles: true,
                            cancelable: true,
                            view: window,
                            clientX: cx,
                            clientY: cy,
                            movementX: mx,
                            movementY: my,
                        };
                        try { target.dispatchEvent(new PointerEvent('pointermove', evInit)); } catch (e) {}
                        try { target.dispatchEvent(new MouseEvent('mousemove', evInit)); } catch (e) {}
                    }""",
                    [step_dx, step_dy],
                )
                if delay > 0:
                    await asyncio.sleep(float(delay))
            return True

        return bool(self._run_quietly(_act(), timeout=15.0))

    def capture_bgr(self) -> Any:
        """Capture current browser frame as an OpenCV BGR numpy ndarray."""
        frame = None
        try:
            frame = self.do_get_frame()
        except Exception:
            frame = None
        if frame is not None:
            return frame
        png = self.capture_png()
        if not png:
            return None
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(png, dtype=np.uint8)
            return cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception:
            return None

    def reload_page(self) -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            await self.page.reload(wait_until="domcontentloaded", timeout=30000)
            self._last_navigated_at = time.monotonic()
            return True

        return bool(self._run_quietly(_act(), timeout=35.0))

    def goto_url(self, url: str) -> bool:
        if not self.connected():
            return False

        async def _act() -> bool:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
            self._last_navigated_at = time.monotonic()
            return True

        return bool(self._run_quietly(_act(), timeout=35.0))

    def get_current_url(self) -> str:
        if not self.connected():
            return ""
        try:
            return str(self.page.url)
        except Exception:
            return ""

    def evaluate_js(self, script: str, arg: Any = None) -> Any:
        if not self.connected():
            return None

        async def _act() -> Any:
            if arg is None:
                return await self.page.evaluate(script)
            return await self.page.evaluate(script, arg)

        return self._run_quietly(_act(), timeout=10.0)

    def get_visible_text(self) -> str:
        text = self.evaluate_js("() => (document.body && document.body.innerText) ? document.body.innerText : ''")
        return str(text or "")

    def export_storage_state(self) -> dict[str, Any] | None:
        if self.browser is None:
            return None
        return self._run_quietly(self.browser.storage_state(), timeout=10.0)

    def evaluate_all_frames(self, script: str, arg: Any = None) -> list[dict[str, Any]]:
        if not self.connected():
            return []

        async def _act() -> list[dict[str, Any]]:
            main_frame = self.page.main_frame
            frames = [main_frame] + [f for f in self.page.frames if f != main_frame]
            results: list[dict[str, Any]] = []
            for frame in frames:
                is_main = frame == main_frame
                offset = [0.0, 0.0]
                if not is_main:
                    try:
                        el = await frame.frame_element()
                        box = await el.bounding_box()
                        if box is None:
                            raise ValueError("frame has no bounding box")
                        offset = [float(box["x"]), float(box["y"])]
                    except Exception:
                        offset = [0.0, 0.0]
                try:
                    if arg is not None:
                        res = await frame.evaluate(script, arg)
                    else:
                        res = await frame.evaluate(script)
                except Exception as e:
                    logger.debug("Frame evaluate failed for %s: %s", frame.url, e)
                    continue
                results.append({
                    "url": frame.url,
                    "is_main": is_main,
                    "offset": offset,
                    "result": res,
                })
            return results

        result = self._run_quietly(_act(), timeout=15.0)
        return result if isinstance(result, list) else []

    def capture_clip_png(self, x: float, y: float, width: float, height: float) -> bytes | None:
        if not self.connected():
            return None

        async def _act() -> bytes | None:
            vw, vh = self._size
            left = max(0.0, min(float(vw), float(x)))
            top = max(0.0, min(float(vh), float(y)))
            right = max(0.0, min(float(vw), float(x) + float(width)))
            bottom = max(0.0, min(float(vh), float(y) + float(height)))
            cw = right - left
            ch = bottom - top
            if cw < 4 or ch < 4:
                return None
            data = await self.page.screenshot(
                type="png",
                clip={"x": left, "y": top, "width": cw, "height": ch},
                timeout=SCREENSHOT_TIMEOUT_MS,
            )
            return bytes(data)

        result = self._run_quietly(_act(), timeout=10.0)
        return result if isinstance(result, bytes) else None

    def get_auth_signals(self) -> dict[str, Any]:
        empty = {
            "has_token": False,
            "has_sdk_token": False,
            "has_wanmei_cookie": False,
            "cuid": "",
            "cookie_keys": [],
            "storage_keys": [],
        }
        if not self.connected():
            return empty

        async def _act() -> dict[str, Any]:
            auth_hints = (
                "token",
                "auth",
                "jwt",
                "oauth",
                "showlogon",
                "logon",
                "wm_token",
                "hg_token",
                "u8_token",
                "uid",
                "userid",
                "user_id",
                "userinfo",
                "user_info",
                "account",
                "session",
            )
            non_auth_hints = (
                "welink_cloud_game_uuid",
                "deviceid",
                "device_id",
                "trackingcode",
                "fingerprint",
                "uuid",
                "distinct_id",
                "hm_lvt",
                "hm_lpvt",
                "sensors",
                "lang",
                "theme",
                "setting",
                "config",
                "guide",
                "agree",
                "history",
                "last_login",
                "login_type",
                "startup_diagnostics",
                "webp_support",
                "debug-resize",
                "jsessionid",
                "phpsessid",
                "sessionid",
                "csrf",
                "xsrf",
                "captcha",
            )

            def _is_auth_key(key: Any) -> bool:
                name = str(key).lower()
                if name == "fp" or any(hint in name for hint in non_auth_hints):
                    return False
                if name in ("logon", "showlogon"):
                    return True
                return any(hint in name for hint in auth_hints)

            cookie_keys: list[str] = []
            has_wanmei_cookie = False
            try:
                cookies = await self.browser.cookies()
            except Exception as e:
                logger.debug("Reading cookies for auth signals failed: %s", e)
                cookies = []
            for cookie in cookies or []:
                try:
                    name = cookie.get("name")
                    value = cookie.get("value")
                    domain = str(cookie.get("domain") or "").strip().lstrip(".").lower()
                except Exception:
                    continue
                if not name or value is None or str(value) == "":
                    continue
                key = str(name)
                if key.lower() in ("showlogon", "logon") and (domain == "wanmei.com" or domain.endswith(".wanmei.com")):
                    has_wanmei_cookie = True
                if _is_auth_key(key) and key not in cookie_keys:
                    cookie_keys.append(key)

            storage_keys: list[str] = []
            has_sdk_token = False
            cuid = ""
            try:
                store_info = await self.page.evaluate(
                    """() => {
                        const out = { keys: [], has_sdk_token: false, cuid: '' };
                        try {
                            const store = window.localStorage;
                            if (!store) return out;
                            for (let i = 0; i < store.length; i++) {
                                const key = store.key(i);
                                if (key === null) continue;
                                const value = store.getItem(key);
                                if (value !== null && value !== '') out.keys.push(key);
                            }
                        } catch (e) {}
                        return out;
                    }"""
                )
            except Exception as e:
                logger.debug("Reading localStorage for auth signals failed: %s", e)
                store_info = None
            if isinstance(store_info, dict):
                has_sdk_token = bool(store_info.get("has_sdk_token"))
                cuid = str(store_info.get("cuid") or "")
                for raw_key in store_info.get("keys") or []:
                    key = str(raw_key)
                    if _is_auth_key(key) and key not in storage_keys:
                        storage_keys.append(key)

            has_wm_auth = bool(has_sdk_token or has_wanmei_cookie or cookie_keys or storage_keys)
            return {
                "has_token": bool(has_wm_auth),
                "has_sdk_token": bool(has_sdk_token),
                "has_wanmei_cookie": bool(has_wanmei_cookie),
                "cuid": cuid,
                "cookie_keys": cookie_keys,
                "storage_keys": storage_keys,
            }

        result = self._run_quietly(_act(), timeout=10.0)
        return result if isinstance(result, dict) else dict(empty)

    def _ordered_frames_in_page(self, prefer_url_substr: str | None = "wanmei.com") -> list[Any]:
        """Return Playwright frames prioritizing ``prefer_url_substr``, then other iframes, then main frame."""
        if self.page is None:
            return []
        main_frame = self.page.main_frame
        preferred: list[Any] = []
        others: list[Any] = []
        needle = (prefer_url_substr or "").lower()
        for frame in self.page.frames:
            if frame == main_frame:
                continue
            url = str(getattr(frame, "url", "") or "").lower()
            if needle and needle in url:
                preferred.append(frame)
            else:
                others.append(frame)
        return preferred + others + [main_frame]

    def has_visible_selector_in_frames(
        self,
        selectors: str | list[str],
        *,
        prefer_url_substr: str | None = "wanmei.com",
        timeout_ms: int = 400,
    ) -> dict[str, Any]:
        """Check whether any CSS selector is visible across frames (preferring Kuro H5 SDK iframe)."""
        empty = {"found": False, "selector": "", "frame_url": ""}
        if not self.connected():
            return empty
        sel_list = [selectors] if isinstance(selectors, str) else [str(s) for s in selectors if s]
        if not sel_list:
            return empty

        async def _act() -> dict[str, Any]:
            for frame in self._ordered_frames_in_page(prefer_url_substr):
                for sel in sel_list:
                    try:
                        loc = frame.locator(sel).first
                        if await loc.count() <= 0:
                            continue
                        if await loc.is_visible(timeout=max(100, int(timeout_ms))):
                            return {"found": True, "selector": sel, "frame_url": str(frame.url)}
                    except Exception:
                        continue
            return dict(empty)

        res = self._run_quietly(_act(), timeout=8.0)
        return res if isinstance(res, dict) else dict(empty)

    def find_frame_and_fill(
        self,
        selectors: str | list[str],
        value: str,
        *,
        prefer_url_substr: str | None = "wanmei.com",
        timeout_ms: int = 2000,
    ) -> dict[str, Any]:
        """Locate a visible input across frames and fill it with Playwright's native ``.fill()``."""
        empty = {"ok": False, "selector": "", "frame_url": ""}
        if not self.connected():
            return empty
        sel_list = [selectors] if isinstance(selectors, str) else [str(s) for s in selectors if s]
        if not sel_list:
            return empty

        async def _act() -> dict[str, Any]:
            for frame in self._ordered_frames_in_page(prefer_url_substr):
                for sel in sel_list:
                    try:
                        loc = frame.locator(sel).first
                        if await loc.count() <= 0:
                            continue
                        if not await loc.is_visible(timeout=min(500, max(150, int(timeout_ms)))):
                            continue
                        await loc.fill(str(value), timeout=max(500, int(timeout_ms)))
                        return {"ok": True, "selector": sel, "frame_url": str(frame.url)}
                    except Exception as e:
                        logger.debug("find_frame_and_fill failed on %s (%s): %s", sel, getattr(frame, "url", ""), e)
                        continue
            return dict(empty)

        res = self._run_quietly(_act(), timeout=12.0)
        return res if isinstance(res, dict) else dict(empty)

    def find_frame_and_click(
        self,
        selectors: str | list[str],
        *,
        prefer_url_substr: str | None = "wanmei.com",
        only_if_unchecked: bool = False,
        timeout_ms: int = 2000,
    ) -> dict[str, Any]:
        """Locate a visible element across frames and click it with Playwright's native ``.click()``."""
        empty = {"ok": False, "clicked": False, "already_checked": False, "selector": "", "frame_url": ""}
        if not self.connected():
            return empty
        sel_list = [selectors] if isinstance(selectors, str) else [str(s) for s in selectors if s]
        if not sel_list:
            return empty

        async def _act() -> dict[str, Any]:
            for frame in self._ordered_frames_in_page(prefer_url_substr):
                for sel in sel_list:
                    try:
                        loc = frame.locator(sel).first
                        if await loc.count() <= 0:
                            continue
                        if not await loc.is_visible(timeout=min(500, max(150, int(timeout_ms)))):
                            continue
                        if only_if_unchecked:
                            aria = await loc.get_attribute("aria-checked")
                            is_checked = str(aria or "").lower() == "true"
                            if not is_checked:
                                try:
                                    is_checked = bool(
                                        await loc.evaluate(
                                            "(el) => el.checked === true || el.getAttribute('aria-checked') === 'true' || "
                                            "String(el.className || '').toLowerCase().includes('checked')"
                                        )
                                    )
                                except Exception:
                                    is_checked = False
                            if is_checked:
                                return {
                                    "ok": True,
                                    "clicked": False,
                                    "already_checked": True,
                                    "selector": sel,
                                    "frame_url": str(frame.url),
                                }
                        await loc.click(timeout=max(500, int(timeout_ms)))
                        return {
                            "ok": True,
                            "clicked": True,
                            "already_checked": False,
                            "selector": sel,
                            "frame_url": str(frame.url),
                        }
                    except Exception as e:
                        logger.debug("find_frame_and_click failed on %s (%s): %s", sel, getattr(frame, "url", ""), e)
                        continue
            return dict(empty)

        res = self._run_quietly(_act(), timeout=12.0)
        return res if isinstance(res, dict) else dict(empty)

    def promote_session_cookies(
        self,
        *,
        domains: tuple[str, ...] = ("wanmei.com",),
        ttl_days: int = 30,
        normalize_sso_names: tuple[str, ...] = ("showlogon", "logon"),
        settle_seconds: float = 0.15,
    ) -> dict[str, Any]:
        """Promote non-persistent session cookies (``expires <= 0``) to persistent cookies.

        Wanmei Passport (``id.wanmei.com/shortMessageLogon``) issues ``showLogon`` / ``logon``
        without an ``Expires``/``Max-Age`` attribute, so Chromium discards them when the login
        browser process exits and a fresh task Chromium launches on the same user-data-dir.
        Re-writing them with an explicit future ``expires`` causes Chromium to persist them in
        the profile's ``Cookies`` SQLite DB across restarts.
        """
        empty = {"ok": False, "promoted": 0, "names": []}
        if self.browser is None or not self.connected():
            return empty

        norm_domains = tuple(str(d).strip().lstrip(".").lower() for d in (domains or ()) if str(d).strip())
        norm_sso = {str(n).strip().lower() for n in (normalize_sso_names or ()) if str(n).strip()}
        ttl_sec = max(86400.0, float(max(1, int(ttl_days))) * 86400.0)
        settle = max(0.0, min(2.0, float(settle_seconds)))

        async def _act() -> dict[str, Any]:
            try:
                cookies = await self.browser.cookies()
            except Exception as exc:
                logger.debug("Reading cookies for session promotion failed: %s", exc)
                return dict(empty)

            now = time.time()
            target_exp = now + ttl_sec
            to_promote: list[dict[str, Any]] = []
            seen: set[tuple[str, str, str]] = set()

            for c in cookies or []:
                if not isinstance(c, dict):
                    continue
                name = str(c.get("name") or "").strip()
                value = c.get("value")
                domain = str(c.get("domain") or "").strip()
                if not name or value is None or str(value) == "" or not domain:
                    continue
                host = domain.lstrip(".").lower()
                if norm_domains and not any(host == d or host.endswith("." + d) for d in norm_domains):
                    continue

                raw_exp = c.get("expires")
                try:
                    exp_val = float(raw_exp) if raw_exp is not None else -1.0
                except (TypeError, ValueError):
                    exp_val = -1.0

                is_session = exp_val <= 0
                is_host_only_sso = name.lower() in norm_sso and host != "wanmei.com" and host.endswith(".wanmei.com")
                if not is_session and not is_host_only_sso:
                    continue

                eff_domain = ".wanmei.com" if (name.lower() in norm_sso and (host == "wanmei.com" or host.endswith(".wanmei.com"))) else domain
                path = str(c.get("path") or "/") or "/"
                dedup_key = (name, eff_domain, path)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                secure = bool(c.get("secure", False))
                entry: dict[str, Any] = {
                    "name": name,
                    "value": str(value),
                    "domain": eff_domain,
                    "path": path,
                    "expires": exp_val if exp_val > now else target_exp,
                    "httpOnly": bool(c.get("httpOnly", False)),
                    "secure": secure,
                }
                same_site = c.get("sameSite")
                if same_site in ("Strict", "Lax", "None"):
                    if same_site == "None" and not secure:
                        same_site = "Lax"
                    entry["sameSite"] = same_site
                to_promote.append(entry)

            if not to_promote:
                return {"ok": True, "promoted": 0, "names": []}

            promoted_names: list[str] = []
            try:
                await self.browser.add_cookies(to_promote)
                promoted_names = [c["name"] for c in to_promote]
            except Exception as batch_err:
                logger.debug("Batch add_cookies promotion failed (%s); falling back per-cookie", batch_err)
                for item in to_promote:
                    try:
                        await self.browser.add_cookies([item])
                        promoted_names.append(item["name"])
                    except Exception as item_err:
                        logger.debug("Promoting cookie %s failed: %s", item.get("name"), item_err)

            if promoted_names:
                try:
                    await self.browser.cookies()
                except Exception:
                    pass
                if settle > 0:
                    await asyncio.sleep(settle)
                logger.info(
                    "Promoted %d Wanmei session cookie(s) to persistent (%dd): %s",
                    len(promoted_names),
                    int(ttl_days),
                    ", ".join(promoted_names),
                )
            return {"ok": bool(promoted_names), "promoted": len(promoted_names), "names": promoted_names}

        res = self._run_quietly(_act(), timeout=10.0)
        return res if isinstance(res, dict) else dict(empty)

    def inject_storage_session(
        self,
        local_storage: dict[str, Any] | None = None,
        cookies: list[dict[str, Any]] | None = None,
        *,
        reload: bool = True,
        persist_session_cookies: bool = False,
        persist_ttl_days: int = 30,
    ) -> dict[str, Any]:
        """Inject cookies and/or localStorage entries into the cloud game browser context."""
        if not self.connected():
            return {"ok": False, "reloaded": False}

        prepared_cookies: list[dict[str, Any]] = []
        if cookies:
            target_exp = time.time() + max(1, int(persist_ttl_days)) * 86400.0
            for raw_c in cookies:
                if not isinstance(raw_c, dict):
                    continue
                item = dict(raw_c)
                if persist_session_cookies:
                    raw_exp = item.get("expires")
                    try:
                        exp_val = float(raw_exp) if raw_exp is not None else -1.0
                    except (TypeError, ValueError):
                        exp_val = -1.0
                    if exp_val <= 0:
                        item["expires"] = target_exp
                prepared_cookies.append(item)

        async def _act() -> dict[str, Any]:
            if prepared_cookies and self.browser is not None:
                await self.browser.add_cookies(prepared_cookies)
            if local_storage:
                await self.page.evaluate(
                    """(entries) => {
                        for (const [k, v] of Object.entries(entries || {})) {
                            window.localStorage.setItem(String(k), typeof v === 'string' ? v : JSON.stringify(v));
                        }
                    }""",
                    dict(local_storage),
                )
            reloaded = False
            if reload:
                await self.page.reload(wait_until="domcontentloaded", timeout=30000)
                self._last_navigated_at = time.monotonic()
                reloaded = True
            return {"ok": True, "reloaded": reloaded}

        res = self._run_quietly(_act(), timeout=35.0)
        return res if isinstance(res, dict) else {"ok": False, "reloaded": False}
