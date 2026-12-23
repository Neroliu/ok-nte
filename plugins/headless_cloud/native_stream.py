"""Browserless Native Protocol Mode (cgm-webrtc Go sidecar) for OK-NTE (《异环云游戏》).

Provides drop-in replacements for the Playwright browser stack when
``transport_mode == "native"`` (``OKNTE_TRANSPORT_MODE=native`` / ``CGM_TRANSPORT_MODE=native``):

- ``WanmeiCloudHttpClient``: Pure-HTTP Wanmei Cloud Gaming control plane using persisted
  ``.wanmei.com`` cookies (``id.wanmei.com/cloud/game/{initConfig,login,getUserInfo,query/nodeList,start,queue/quit}``),
  with quota / ``no_playtime`` early abort, node selection, queue polling + clean cancel,
  and WeLink ``schedule`` parsing.
- ``NativeStreamCaptureMethod``: ``_OkBaseCaptureMethod`` subclass communicating with
  CloudGameManager's Go ``cgm-webrtc`` sidecar over HTTP & WebSocket (``CGMF`` BGR24 video,
  JPEG preview, ``/input`` / ``input_ws``, ``DELETE /api/sessions/{id}``).
- ``NativeStreamInteraction``: Drop-in replacement for ``NteBrowserInteraction`` translating
  all OK-NTE keyboard/mouse/relative/scroll/drag/``release_and_press`` calls directly to the sidecar.
- ``NativeStreamAudioCaptureSource``: ``AudioCaptureSource`` subclass connecting to
  ``WS /api/sessions/{id}/audio`` ONLY when audio forwarding is enabled (e.g. during
  ``SoundCombatContext`` combat) and unpacking ``CGMA`` 48kHz ``float32`` PCM into ``SoundListener``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import re
import secrets
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit, urlunsplit

import numpy as np
import requests

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    ServerMaintenanceError,
)
from plugins.headless_cloud.browser_audio import (
    CAPTURE_SAMPLE_RATE,
    _BaseAudioCaptureSource,
    resample_pcm_mono_float32,
)
from plugins.headless_cloud.browser_interaction import (
    MIN_CLICK_HOLD_SEC,
    MIN_KEY_HOLD_SEC,
    SCROLL_MAX_TICKS,
    SCROLL_TICK_DELTA_PX,
    _OkBrowserInteraction,
)
from plugins.headless_cloud.config_overlay import DEFAULT_CLOUD_URL, DEFAULT_MAINTENANCE_KEYWORDS
from plugins.headless_cloud.headless_browser import (
    _OkBaseCaptureMethod,
    _resolve_max_capture_fps,
    sanitize_account_tag,
)
from plugins.headless_cloud.wanmei_auth import (
    DEFAULT_USER_AGENT,
    WANMEI_CLOUD_ORIGIN,
    WANMEI_CLOUD_REFERER,
    WANMEI_ID_ORIGIN,
    WanmeiPassportClient,
)
from plugins.headless_cloud.wanmei_cloud import (
    CLOUD_NO_PLAYTIME_MESSAGE,
    _format_minutes_cn,
    default_cloud_quota,
)

logger = logging.getLogger("headless_cloud.native_stream")

# Wanmei Cloud Gaming (异环) control-plane constants (verified against live yh.wanmei.com/cloud/js/index-min.js)
WANMEI_APP_ID = 10607
WANMEI_ONE_APP_ID = 1289
WANMEI_ONE_PLATFORM_ID_PC = 22
WANMEI_CHANNEL_ID = 6800
WANMEI_PROVIDER = 0
WANMEI_BID = "com.pwrd.cloud.yh.laohuweb"
WANMEI_APP_VERSION = "1.1.5"
WANMEI_SDK_VERSION = "5.15.3.260622023945-wlweb-release"
WANMEI_DEVICE_SYS = 6
WANMEI_DEVICE_TYPE = "Windows"
WANMEI_DEVICE_MODEL = "Chrome/131.0.0.0 Safari/537.36"
WANMEI_DEVICE_NAME = "Chrome/131.0.0.0"
WANMEI_QUEUE_STATUS_CODES = frozenset({9001, 9002})
WANMEI_AUTH_ERROR_CODES = frozenset({-1, 401, 403, 1001, 10001, 10004})

WELINK_DEFAULT_WS_URL = "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy"
WELINK_DEFAULT_ISP_URL = "https://paas-sdk.vlinkcloud.cn"
WELINK_CODEC_H264 = 18
WELINK_DEFAULT_FPS = 60
WELINK_DEFAULT_BITRATE = 9000
ONESDK_DEFAULT_AES_KEY = "mrdyqnlcx2n87iy9"
ONESDK_DEFAULT_AES_IV = "PwrdCloudGame000"

# Chromium epoch offset: seconds between 1601-01-01 and 1970-01-01
_CHROMIUM_EPOCH_OFFSET_SEC = 11644473600.0
_CHROMIUM_LINUX_V10_KEY = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, dklen=16)
_CHROMIUM_LINUX_V10_IV = b" " * 16

# cgm-webrtc binary frame / audio wire protocol
CGMF_MAGIC_BE = b"CGMF"  # 0x43474D46 big-endian / ASCII
CGMF_MAGIC_LE = b"FMGC"  # 0x43474D46 little-endian
CGMF_HEADER_SIZE = 20
CGMF_FORMAT_BGR24 = 1

CGMA_MAGIC_BE = b"CGMA"  # 0x43474D41 big-endian / ASCII
CGMA_MAGIC_LE = b"AMGC"  # 0x43474D41 little-endian
CGMA_HEADER_SIZE = 12

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_AUTH_ERROR_MARKERS = (
    "未登录",
    "登录失效",
    "登录态失效",
    "登录态已失效",
    "登录状态失效",
    "登录已过期",
    "请先登录",
    "请重新登录",
    "unauthorized",
    "not login",
    "not logged in",
    "token invalid",
    "token expired",
)
_NO_PLAYTIME_ERROR_MARKERS = (
    "时长不足",
    "游戏时长不足",
    "云游戏时长不足",
    "可用时长不足",
    "剩余时长不足",
    "时长已用完",
    "时长已耗尽",
    "无可用时长",
    "请购买时长",
)


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").strip().lower()
    except Exception:
        return False
    return host in _LOOPBACK_HOSTS


def build_sidecar_headers(token: str = "") -> dict[str, str]:
    tok = str(token or "").strip()
    if tok:
        return {"Authorization": f"Bearer {tok}"}
    return {}


def build_sidecar_ws_url(base_url: str, path: str, token: str = "") -> str:
    """Convert an HTTP(S) sidecar base URL + path into a WS(S) URL with optional ``?token=``."""
    raw = str(base_url or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        ws_scheme = "wss"
    elif scheme == "http":
        ws_scheme = "ws"
    elif scheme in ("ws", "wss"):
        ws_scheme = scheme
    else:
        ws_scheme = "ws"

    base_path = parsed.path.rstrip("/")
    rel_path = "/" + str(path or "").lstrip("/")
    full_path = f"{base_path}{rel_path}"

    query = parsed.query
    tok = str(token or "").strip()
    if tok:
        tok_q = urlencode({"token": tok})
        query = f"{query}&{tok_q}" if query else tok_q

    return urlunsplit((ws_scheme, parsed.netloc, full_path, query, ""))


def _make_sidecar_session(base_url: str, token: str = "") -> requests.Session:
    sess = requests.Session()
    if _is_loopback_url(base_url):
        sess.trust_env = False
    headers = build_sidecar_headers(token)
    if headers:
        sess.headers.update(headers)
    return sess


def check_sidecar_health(
    sidecar_url: str,
    token: str = "",
    *,
    timeout: float = 2.0,
    required_protocol: str = "welink",
) -> tuple[bool, dict[str, Any]]:
    """Probe ``GET /health`` on the Go ``cgm-webrtc`` sidecar."""
    base = str(sidecar_url or "").strip().rstrip("/")
    if not base:
        return False, {"error": "empty sidecar url"}
    sess = _make_sidecar_session(base, token)
    try:
        resp = sess.get(f"{base}/health", timeout=max(0.2, float(timeout)))
        if resp.status_code != 200:
            return False, {"error": f"HTTP {resp.status_code}", "status_code": resp.status_code}
        payload = resp.json()
        if not isinstance(payload, dict):
            return False, {"error": "invalid health JSON"}
        if str(payload.get("status") or "").lower() != "ok":
            return False, {"error": f"unhealthy status: {payload.get('status')}", "payload": payload}
        protocols = payload.get("protocols")
        if required_protocol and isinstance(protocols, list) and required_protocol not in protocols:
            return False, {
                "error": f"sidecar missing protocol '{required_protocol}' (has {protocols})",
                "payload": payload,
            }
        return True, payload
    except Exception as exc:
        return False, {"error": str(exc)}
    finally:
        try:
            sess.close()
        except Exception:
            pass


def parse_cgmf_frame(raw: bytes) -> tuple[np.ndarray, int, int, int]:
    """Unpack a binary ``CGMF`` video frame into ``(bgr_ndarray, width, height, seq)``."""
    if not isinstance(raw, (bytes, bytearray, memoryview)) or len(raw) < CGMF_HEADER_SIZE:
        raise ValueError(f"CGMF packet too short ({len(raw) if raw is not None else 0} bytes)")
    buf = memoryview(raw)
    magic = bytes(buf[:4])
    if magic not in (CGMF_MAGIC_BE, CGMF_MAGIC_LE):
        raise ValueError(f"Invalid CGMF magic: {magic!r}")
    width, height, seq, fmt = struct.unpack("<IIII", buf[4:20])
    if fmt != CGMF_FORMAT_BGR24:
        raise ValueError(f"Unsupported CGMF pixel format: {fmt}")
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid CGMF frame dimensions: {width}x{height}")
    expected = int(width) * int(height) * 3
    payload = buf[CGMF_HEADER_SIZE:]
    if len(payload) < expected:
        raise ValueError(f"Truncated CGMF payload: got {len(payload)}, expected {expected}")
    frame = np.frombuffer(payload[:expected], dtype=np.uint8).reshape((int(height), int(width), 3)).copy()
    return frame, int(width), int(height), int(seq)


def parse_cgma_audio(raw: bytes) -> tuple[np.ndarray, int]:
    """Unpack a binary ``CGMA`` audio chunk into ``(float32_mono_pcm, sample_rate)``."""
    if not isinstance(raw, (bytes, bytearray, memoryview)) or len(raw) < CGMA_HEADER_SIZE:
        raise ValueError(f"CGMA packet too short ({len(raw) if raw is not None else 0} bytes)")
    buf = memoryview(raw)
    magic = bytes(buf[:4])
    if magic not in (CGMA_MAGIC_BE, CGMA_MAGIC_LE):
        raise ValueError(f"Invalid CGMA magic: {magic!r}")
    sample_rate, num_samples = struct.unpack("<II", buf[4:12])
    if sample_rate <= 0:
        raise ValueError(f"Invalid CGMA sample_rate: {sample_rate}")
    expected = int(num_samples) * 4
    payload = buf[CGMA_HEADER_SIZE:]
    if len(payload) < expected:
        raise ValueError(f"Truncated CGMA payload: got {len(payload)}, expected {expected}")
    if num_samples == 0:
        return np.empty(0, dtype=np.float32), int(sample_rate)
    samples = np.frombuffer(payload[:expected], dtype="<f4").astype(np.float32, copy=True)
    return samples, int(sample_rate)


def _match_maintenance_text(text: str, keywords: list[str] | tuple[str, ...] | None = None) -> str | None:
    if not text:
        return None
    lower = text.lower()
    for kw in (keywords or DEFAULT_MAINTENANCE_KEYWORDS):
        k = str(kw or "").strip()
        if k and (k in text or k.lower() in lower):
            return k
    return None


def _coerce_nonneg_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num < 0:
        return None
    return int(round(num))


def _seconds_to_minutes(val: Any) -> int | None:
    sec = _coerce_nonneg_int(val)
    if sec is None:
        return None
    return 0 if sec == 0 else (sec + 59) // 60


def _first_present(d: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _strip_pkcs7_padding(data: bytes, block_size: int = 16) -> bytes:
    if not data or len(data) % block_size != 0:
        return data
    pad_len = data[-1]
    if 1 <= pad_len <= block_size and all(b == pad_len for b in data[-pad_len:]):
        return data[:-pad_len]
    return data


def _decrypt_chromium_linux_v10(ciphertext: bytes, host_key: str, *, meta_version: int = 0) -> str | None:
    """Decrypt Chromium Linux ``v10``/``v11`` AES-128-CBC (PBKDF2 ``peanuts``) cookie value."""
    if not ciphertext or len(ciphertext) % 16 != 0:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        decryptor = Cipher(
            algorithms.AES(_CHROMIUM_LINUX_V10_KEY),
            modes.CBC(_CHROMIUM_LINUX_V10_IV),
        ).decryptor()
        plain = decryptor.update(ciphertext) + decryptor.finalize()
        plain = _strip_pkcs7_padding(plain, 16)
    except Exception:
        return None

    # Chromium >= 130 (cookie DB meta version >= 24) prepends SHA-256(host_key) before the value.
    if len(plain) >= 32 and host_key:
        expected_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
        if plain[:32] == expected_hash:
            plain = plain[32:]
        elif meta_version >= 24:
            # Some Chromium builds hash the stripped domain without leading dot; check that too.
            alt_hash = hashlib.sha256(host_key.lstrip(".").encode("utf-8")).digest()
            if plain[:32] == alt_hash:
                plain = plain[32:]

    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _decrypt_chromium_windows_cookie(
    encrypted_value: bytes,
    local_state_path: Path | None,
    host_key: str,
    *,
    meta_version: int = 0,
) -> str | None:
    """Best-effort Windows Chromium DPAPI / AES-256-GCM cookie decryption."""
    if sys.platform != "win32" or not encrypted_value:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        def _dpapi_unprotect(blob_bytes: bytes) -> bytes | None:
            buf = ctypes.create_string_buffer(blob_bytes, len(blob_bytes))
            in_blob = _DATA_BLOB(len(blob_bytes), buf)
            out_blob = _DATA_BLOB()
            if not ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
            ):
                return None
            try:
                return ctypes.string_at(out_blob.pbData, out_blob.cbData)
            finally:
                ctypes.windll.kernel32.LocalFree(out_blob.pbData)

        if encrypted_value[:3] in (b"v10", b"v11") and local_state_path and local_state_path.is_file():
            raw_state = json.loads(local_state_path.read_text(encoding="utf-8"))
            enc_key_b64 = ((raw_state.get("os_crypt") or {}).get("encrypted_key") or "").strip()
            if enc_key_b64:
                enc_key = base64.b64decode(enc_key_b64)
                if enc_key.startswith(b"DPAPI"):
                    enc_key = enc_key[5:]
                master_key = _dpapi_unprotect(enc_key)
                if master_key and len(encrypted_value) > 15:
                    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

                    nonce = encrypted_value[3:15]
                    ct_and_tag = encrypted_value[15:]
                    plain = AESGCM(master_key).decrypt(nonce, ct_and_tag, None)
                    if len(plain) >= 32 and host_key:
                        expected_hash = hashlib.sha256(host_key.encode("utf-8")).digest()
                        if plain[:32] == expected_hash or (
                            meta_version >= 24
                            and plain[:32] == hashlib.sha256(host_key.lstrip(".").encode("utf-8")).digest()
                        ):
                            plain = plain[32:]
                    return plain.decode("utf-8")
        else:
            plain = _dpapi_unprotect(encrypted_value)
            if plain is not None:
                return plain.decode("utf-8")
    except Exception:
        return None
    return None


def _decrypt_chromium_cookie_value(
    plain_value: Any,
    encrypted_value: Any,
    host_key: str,
    *,
    meta_version: int = 0,
    local_state_path: Path | None = None,
) -> str:
    if isinstance(plain_value, str) and plain_value:
        return plain_value
    if not encrypted_value:
        return ""
    if isinstance(encrypted_value, memoryview):
        raw = encrypted_value.tobytes()
    elif isinstance(encrypted_value, (bytes, bytearray)):
        raw = bytes(encrypted_value)
    elif isinstance(encrypted_value, str):
        return encrypted_value
    else:
        return ""

    if not raw:
        return ""
    prefix = raw[:3]
    if prefix in (b"v10", b"v11"):
        if sys.platform == "win32":
            dec_win = _decrypt_chromium_windows_cookie(
                raw, local_state_path, host_key, meta_version=meta_version
            )
            if dec_win is not None:
                return dec_win
        dec_linux = _decrypt_chromium_linux_v10(raw[3:], host_key, meta_version=meta_version)
        if dec_linux is not None:
            return dec_linux
        return ""
    # Plaintext bytes stored in encrypted_value (or Windows legacy DPAPI)
    if sys.platform == "win32":
        dec_win = _decrypt_chromium_windows_cookie(
            raw, local_state_path, host_key, meta_version=meta_version
        )
        if dec_win is not None:
            return dec_win
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _find_chromium_cookies_db(profile_dir: str | Path) -> Path | None:
    root = Path(profile_dir)
    if not root.exists():
        return None
    if root.is_file():
        return root
    for rel in (
        Path("Default") / "Cookies",
        Path("Default") / "Network" / "Cookies",
        Path("Network") / "Cookies",
        Path("Cookies"),
    ):
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def load_cookies_from_chromium_profile(
    profile_dir: str | Path,
    *,
    domains: tuple[str, ...] = ("wanmei.com",),
) -> list[dict[str, Any]]:
    """Read cookies for ``domains`` from a Chromium profile SQLite ``Cookies`` database.

    Safely copies the SQLite file (plus ``-wal`` / ``-shm`` if present) into a temporary
    directory so reading never blocks or corrupts a running Chromium instance. Supports
    plaintext values, Linux Chromium headless ``v10``/``v11`` AES-128-CBC (``peanuts``
    PBKDF2-SHA1 1-iter) with Chromium >=130 (meta v24+) SHA-256 host-key prefix stripping,
    and best-effort Windows DPAPI/AES-GCM decryption.
    """
    db_path = _find_chromium_cookies_db(profile_dir)
    if db_path is None:
        return []

    root = Path(profile_dir)
    local_state_path = (root / "Local State") if (root / "Local State").is_file() else None
    domain_filters = tuple(d.lstrip(".").lower() for d in domains if d)
    now = time.time()
    out: list[dict[str, Any]] = []

    try:
        with tempfile.TemporaryDirectory(prefix="oknte_cookies_") as tmp_dir:
            tmp_db = Path(tmp_dir) / "Cookies"
            shutil.copy2(db_path, tmp_db)
            for suffix in ("-wal", "-shm", "-journal"):
                side = db_path.parent / (db_path.name + suffix)
                if side.is_file():
                    try:
                        shutil.copy2(side, Path(tmp_dir) / (tmp_db.name + suffix))
                    except OSError:
                        pass

            conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True, timeout=2.0)
            try:
                cur = conn.cursor()
                meta_version = 0
                try:
                    row = cur.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
                    if row and row[0] is not None:
                        meta_version = int(row[0])
                except Exception:
                    meta_version = 0

                rows = cur.execute(
                    "SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly "
                    "FROM cookies"
                ).fetchall()
            finally:
                conn.close()
    except Exception as exc:
        logger.debug("Reading Chromium cookies DB %s failed: %s", db_path, exc)
        return []

    for host_key, name, plain_val, enc_val, path, expires_utc, is_secure, is_httponly in rows:
        host = str(host_key or "").strip()
        cname = str(name or "").strip()
        if not host or not cname:
            continue
        host_clean = host.lstrip(".").lower()
        if domain_filters and not any(
            host_clean == dom or host_clean.endswith("." + dom) for dom in domain_filters
        ):
            continue

        exp_unix = -1.0
        if expires_utc:
            try:
                raw_exp = int(expires_utc)
                if raw_exp > 0:
                    exp_unix = (raw_exp / 1_000_000.0) - _CHROMIUM_EPOCH_OFFSET_SEC
                    if exp_unix > 0 and exp_unix < now:
                        continue
            except (TypeError, ValueError):
                exp_unix = -1.0

        val = _decrypt_chromium_cookie_value(
            plain_val,
            enc_val,
            host,
            meta_version=meta_version,
            local_state_path=local_state_path,
        )
        if not val:
            continue

        entry: dict[str, Any] = {
            "name": cname,
            "value": val,
            "domain": host,
            "path": str(path or "/"),
            "secure": bool(is_secure),
            "httpOnly": bool(is_httponly),
        }
        if exp_unix > 0:
            entry["expires"] = exp_unix
        out.append(entry)

    return out


def _extract_device_model_from_ua(user_agent: str) -> str:
    ua = str(user_agent or "").strip()
    if not ua:
        return WANMEI_DEVICE_MODEL
    m = re.search(r"\)(?!.*\))\s*(.+)$", ua)
    val = m.group(1).strip() if m and m.group(1) else ua
    return val[-63:] if len(val) > 63 else val


def _extract_device_name_from_ua(user_agent: str) -> str:
    ua = str(user_agent or "").strip()
    if not ua:
        return WANMEI_DEVICE_NAME
    for pat in (r"Edg/[\d.]+", r"Chrome/[\d.]+", r"Chromium/[\d.]+", r"Firefox/[\d.]+"):
        m = re.search(pat, ua, re.IGNORECASE)
        if m:
            return m.group(0)
    return WANMEI_DEVICE_NAME


def _extract_device_id_from_snapshot(raw_snapshot: Any) -> str:
    """Extract persisted ``10607-cyh-deviceid`` from Playwright storage_state origins if present."""
    if not isinstance(raw_snapshot, dict):
        return ""
    origins = raw_snapshot.get("origins")
    if not isinstance(origins, list):
        return ""
    target_key = f"{WANMEI_APP_ID}-cyh-deviceid"
    for origin in origins:
        if not isinstance(origin, dict):
            continue
        ls = origin.get("localStorage")
        if not isinstance(ls, list):
            continue
        for item in ls:
            if isinstance(item, dict) and item.get("name") == target_key:
                val = str(item.get("value") or "").strip().strip('"')
                if val:
                    return val
    return ""


def parse_wanmei_user_info_quota(info: dict[str, Any]) -> dict[str, Any]:
    """Convert a ``cloud/game/getUserInfo`` JSON result into the unified ``cloud_quota`` schema."""
    quota = default_cloud_quota(supported=True)
    if not isinstance(info, dict):
        return quota

    # Unwrap nested containers like {"userInfo": {...}} or {"quota": {...}}
    merged: dict[str, Any] = dict(info)
    for nested_key in ("userInfo", "user_info", "quota", "timeInfo", "playTimeInfo", "cardInfo", "vipInfo"):
        sub = info.get(nested_key)
        if isinstance(sub, dict):
            for k, v in sub.items():
                merged.setdefault(k, v)

    # 1. Pass / VIP detection
    # Live yh.wanmei.com/cloud/js/index-min.js uses ``remainedVipDuration`` (remaining VIP pass days, > 0 => active).
    has_pass: bool | None = None
    pass_name = str(_first_present(merged, ("passName", "pass_name", "cardName", "vipName")) or "").strip()
    pass_days_left = _coerce_nonneg_int(
        _first_present(
            merged,
            (
                "remainedVipDuration",
                "passDaysLeft",
                "pass_days_left",
                "cardRemainDays",
                "passDays",
                "vipDays",
                "remainDays",
            ),
        )
    )
    pass_expire_text = str(
        _first_present(merged, ("passExpireText", "pass_expire_text", "cardExpireTime", "vipEndTime", "passExpireTime"))
        or ""
    ).strip()

    raw_has_pass = _first_present(
        merged,
        ("hasPass", "has_pass", "isPass", "isVip", "vip", "isCard", "unlimited", "isUnlimited"),
    )
    if isinstance(raw_has_pass, bool):
        has_pass = raw_has_pass
    elif isinstance(raw_has_pass, (int, float)) and not isinstance(raw_has_pass, bool):
        has_pass = raw_has_pass > 0
    elif isinstance(raw_has_pass, str) and raw_has_pass.strip().lower() in ("true", "1", "yes", "active"):
        has_pass = True
    elif isinstance(raw_has_pass, str) and raw_has_pass.strip().lower() in ("false", "0", "no", "inactive", "none"):
        has_pass = False

    if has_pass is None:
        card_status = _first_present(merged, ("cardStatus", "passStatus", "vipStatus", "memberStatus"))
        if isinstance(card_status, bool):
            has_pass = card_status
        elif isinstance(card_status, (int, float)):
            has_pass = int(card_status) > 0
        elif isinstance(card_status, str):
            cs = card_status.strip().lower()
            if cs in ("1", "active", "valid", "open", "true", "yes"):
                has_pass = True
            elif cs in ("0", "inactive", "expired", "none", "false", "no"):
                has_pass = False

    if has_pass is None and pass_days_left is not None:
        has_pass = pass_days_left > 0

    if has_pass and not pass_name:
        pass_name = "畅玩卡"
    if pass_days_left is not None and pass_days_left > 0 and not pass_expire_text:
        pass_expire_text = f"剩余{pass_days_left}天"

    # 2. Playtime extraction
    # Live yh.wanmei.com/cloud/js/index-min.js returns minutes in:
    #   ``remainedFreeDuration``, ``remainedRechargeDuration``, ``remainedDuration``
    time_unit = str(merged.get("timeUnit") or merged.get("time_unit") or "").strip().lower()
    generic_is_seconds = time_unit in ("s", "sec", "secs", "second", "seconds")

    free_minutes = _coerce_nonneg_int(
        _first_present(merged, ("remainedFreeDuration", "freeMinutes", "free_minutes", "freeMin"))
    )
    if free_minutes is None:
        free_minutes = _seconds_to_minutes(_first_present(merged, ("freeSeconds", "free_seconds", "freeSec")))
    if free_minutes is None:
        raw_free = _first_present(merged, ("freeTime", "freeDuration", "dailyFreeTime", "giftTime"))
        free_minutes = _seconds_to_minutes(raw_free) if generic_is_seconds else _coerce_nonneg_int(raw_free)

    paid_minutes = _coerce_nonneg_int(
        _first_present(
            merged,
            ("remainedRechargeDuration", "paidMinutes", "paid_minutes", "payMinutes", "paidMin"),
        )
    )
    if paid_minutes is None:
        paid_minutes = _seconds_to_minutes(_first_present(merged, ("paidSeconds", "paid_seconds", "paySeconds", "paidSec")))
    if paid_minutes is None:
        raw_paid = _first_present(merged, ("payTime", "paidTime", "paidDuration", "buyTime", "coinTime"))
        paid_minutes = _seconds_to_minutes(raw_paid) if generic_is_seconds else _coerce_nonneg_int(raw_paid)

    remaining_minutes = _coerce_nonneg_int(
        _first_present(
            merged,
            (
                "remainedDuration",
                "remainingMinutes",
                "remaining_minutes",
                "remainMinutes",
                "totalMinutes",
                "leftMinutes",
            ),
        )
    )
    if remaining_minutes is None:
        remaining_minutes = _seconds_to_minutes(
            _first_present(merged, ("remainingSeconds", "remaining_seconds", "remainSeconds", "totalSeconds", "leftSeconds"))
        )
    if remaining_minutes is None:
        raw_rem = _first_present(merged, ("remainTime", "remainingTime", "totalTime", "leftTime", "availableTime", "duration"))
        remaining_minutes = _seconds_to_minutes(raw_rem) if generic_is_seconds else _coerce_nonneg_int(raw_rem)

    if free_minutes is not None or paid_minutes is not None:
        part_sum = (free_minutes or 0) + (paid_minutes or 0)
        remaining_minutes = part_sum if remaining_minutes is None else max(remaining_minutes, part_sum)

    checked = any(
        (
            has_pass is not None,
            remaining_minutes is not None,
            free_minutes is not None,
            paid_minutes is not None,
        )
    )

    exhausted = False
    if checked and has_pass is not True and remaining_minutes is not None and remaining_minutes == 0:
        exhausted = True

    can_play: bool | None = None
    if checked:
        if has_pass is True:
            can_play = True
        elif exhausted:
            can_play = False
        elif remaining_minutes is not None and remaining_minutes > 0:
            can_play = True

    remaining_text = _format_minutes_cn(remaining_minutes) if remaining_minutes is not None else ""
    summary_parts: list[str] = []
    if has_pass is True:
        summary_parts.append(f"{pass_name or '畅玩卡'}({pass_expire_text or '生效中'})")
    elif has_pass is False:
        summary_parts.append(f"{pass_name or '畅玩卡'}(未开通)")
    if free_minutes is not None:
        summary_parts.append(f"免费{_format_minutes_cn(free_minutes)}")
    if paid_minutes is not None:
        summary_parts.append(f"付费{_format_minutes_cn(paid_minutes)}")
    if remaining_minutes is not None and free_minutes is None and paid_minutes is None:
        summary_parts.append(f"剩余{remaining_text}")

    quota.update(
        {
            "supported": True,
            "checked": checked,
            "has_pass": has_pass,
            "pass_name": pass_name,
            "pass_days_left": pass_days_left,
            "pass_expire_text": pass_expire_text,
            "remaining_minutes": remaining_minutes,
            "free_minutes": free_minutes,
            "paid_minutes": paid_minutes,
            "remaining_text": remaining_text,
            "can_play": can_play,
            "exhausted": exhausted,
            "raw_summary": " | ".join(summary_parts),
        }
    )
    return quota


class WanmeiCloudHttpClient:
    """Pure-HTTP Wanmei Cloud Gaming control plane client using persisted ``.wanmei.com`` cookies."""

    def __init__(
        self,
        *,
        base_url: str = WANMEI_ID_ORIGIN,
        cookies: list[dict[str, Any]] | dict[str, Any] | None = None,
        app_id: int = WANMEI_APP_ID,
        one_app_id: int = WANMEI_ONE_APP_ID,
        one_platform_id: int = WANMEI_ONE_PLATFORM_ID_PC,
        channel_id: int = WANMEI_CHANNEL_ID,
        provider: int = WANMEI_PROVIDER,
        bid: str = WANMEI_BID,
        app_version: str = WANMEI_APP_VERSION,
        sdk_version: str = WANMEI_SDK_VERSION,
        device_id: str = "",
        timeout: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
        maintenance_keywords: list[str] | tuple[str, ...] | None = None,
    ):
        self.base_url = str(base_url or WANMEI_ID_ORIGIN).strip().rstrip("/")
        self.app_id = int(app_id)
        self.one_app_id = int(one_app_id)
        self.one_platform_id = int(one_platform_id)
        self.channel_id = int(channel_id)
        self.provider = int(provider)
        self.bid = str(bid or WANMEI_BID)
        self.app_version = str(app_version or WANMEI_APP_VERSION)
        self.sdk_version = str(sdk_version or WANMEI_SDK_VERSION)
        self.device_sys = WANMEI_DEVICE_SYS
        self.device_type = WANMEI_DEVICE_TYPE
        self.device_model = _extract_device_model_from_ua(user_agent)
        self.device_name = _extract_device_name_from_ua(user_agent)
        self.device_id = str(device_id or "").strip() or f"yhweb_{secrets.token_hex(4)}"
        self.timeout = max(1.0, float(timeout))
        self.maintenance_keywords = list(maintenance_keywords or DEFAULT_MAINTENANCE_KEYWORDS)

        self.session = requests.Session()
        if _is_loopback_url(self.base_url):
            self.session.trust_env = False
        self.session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Origin": WANMEI_CLOUD_ORIGIN,
                "Referer": WANMEI_CLOUD_REFERER,
                "X-Requested-With": "XMLHttpRequest",
            }
        )

        # Runtime state populated during control-plane handshake
        self.uid: str = ""
        self.one_token: str = ""
        self.one_uid: str = ""
        self.client_ip: str = ""
        self.tenant_key: str = ""
        self.ws_url: str = WELINK_DEFAULT_WS_URL
        self.isp_url: str = WELINK_DEFAULT_ISP_URL
        self.aes_key: str = ONESDK_DEFAULT_AES_KEY
        self.aes_iv: str = ONESDK_DEFAULT_AES_IV
        self.last_quota: dict[str, Any] = default_cloud_quota(supported=True)
        self.last_queue_info: dict[str, Any] | None = None
        self.last_node: dict[str, Any] | None = None

        if cookies is not None:
            self.load_cookies(cookies)

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    @classmethod
    def from_session_snapshot(
        cls,
        snapshot_path: str | Path,
        *,
        profile_dir: str | Path | None = None,
        **kwargs: Any,
    ) -> "WanmeiCloudHttpClient":
        path = Path(snapshot_path)
        snapshot_err: str | None = None
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                cookies: Any = raw.get("cookies") if isinstance(raw, dict) else raw
                if isinstance(cookies, list) and cookies:
                    dev_id = kwargs.get("device_id") or _extract_device_id_from_snapshot(raw)
                    kw = dict(kwargs)
                    if dev_id:
                        kw["device_id"] = dev_id
                    client = cls(cookies=cookies, **kw)
                    if client.has_auth_cookies():
                        return client
                    client.close()
                    snapshot_err = "完美云游戏会话快照缺少有效登录 Cookie（showLogon / logon）"
                else:
                    snapshot_err = "完美云游戏会话快照缺少有效 Cookie"
            except Exception as exc:
                snapshot_err = f"读取完美云游戏会话快照失败: {exc}"
        else:
            snapshot_err = f"未找到已保存的完美云游戏会话快照 ({path.name})"

        if profile_dir is not None:
            chrome_cookies = load_cookies_from_chromium_profile(profile_dir, domains=("wanmei.com",))
            if chrome_cookies:
                client = cls(cookies=chrome_cookies, **kwargs)
                if client.has_auth_cookies():
                    logger.info(
                        "Loaded %d persisted Wanmei cookie(s) from Chromium profile %s",
                        len(chrome_cookies),
                        profile_dir,
                    )
                    return client
                client.close()

        raise CloudLoginRequiredError(f"{snapshot_err}，请先登录账号")

    @classmethod
    def from_persisted_auth(
        cls,
        snapshot_path: str | Path,
        *,
        profile_dir: str | Path | None = None,
        **kwargs: Any,
    ) -> "WanmeiCloudHttpClient":
        """Load persisted ``.wanmei.com`` cookies from snapshot JSON with Chromium SQLite fallback."""
        return cls.from_session_snapshot(snapshot_path, profile_dir=profile_dir, **kwargs)

    def load_cookies(self, cookies: list[dict[str, Any]] | dict[str, Any]) -> int:
        """Load Playwright cookie dicts, storage_state dict, or ``{name: value}`` mapping."""
        items: list[dict[str, Any]] = []
        if isinstance(cookies, dict):
            if isinstance(cookies.get("cookies"), list):
                items = [c for c in cookies["cookies"] if isinstance(c, dict)]
            else:
                items = [
                    {"name": str(k), "value": str(v), "domain": ".wanmei.com", "path": "/"}
                    for k, v in cookies.items()
                ]
        elif isinstance(cookies, list):
            items = [c for c in cookies if isinstance(c, dict)]

        target_host = (urlsplit(self.base_url).hostname or "").strip().lower()
        is_loopback = target_host in _LOOPBACK_HOSTS
        now = time.time()
        count = 0
        for item in items:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            val = str(item.get("value") or "")
            domain = str(item.get("domain") or ".wanmei.com").strip()
            # Filter non-wanmei cookies unless targeting a loopback mock server
            if not is_loopback and domain and "wanmei.com" not in domain.lower():
                continue
            raw_exp = item.get("expires")
            if raw_exp is not None:
                try:
                    exp_val = float(raw_exp)
                    if exp_val > 0 and exp_val < now:
                        continue
                except (TypeError, ValueError):
                    pass
            path = str(item.get("path") or "/")
            cookie_domain = target_host if is_loopback else (
                ".wanmei.com"
                if name.lower() in ("showlogon", "logon") and domain.lstrip(".").lower().endswith("wanmei.com")
                else domain
            )
            self.session.cookies.set(name, val, domain=cookie_domain, path=path)
            count += 1

        if not self.uid:
            extracted_uid = WanmeiPassportClient._extract_uid_from_cookies(items)
            if extracted_uid:
                self.uid = extracted_uid
        return count

    def has_auth_cookies(self) -> bool:
        names = {str(c.name).lower() for c in self.session.cookies}
        return bool(names & {"showlogon", "logon"})

    def _effective_uid(self) -> str:
        return str(self.uid or self.one_uid or "").strip()

    def _build_device_info(self) -> dict[str, Any]:
        """Build the ``_t`` deviceInfo payload returned by ``yh.wanmei.com/cloud`` for ``onesdkGetDeviceInfo``."""
        return {
            "deviceId": self.device_id,
            "deviceModel": self.device_model,
            "deviceSys": self.device_sys,
            "platformOS": self.one_platform_id,
            "deviceRAM": 8192,
            "channelMediaId": f"9_{self.channel_id}",
            "channelPlatform": "laohu_9",
            "gameDeviceModel": self.device_model,
        }

    def _common_params(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """Assemble the common ``Ce()`` parameters sent by live ``yh.wanmei.com/cloud/js/index-min.js``."""
        params: dict[str, Any] = {
            "appId": self.app_id,
            "deviceId": self.device_id,
            "bid": self.bid,
            "provider": self.provider,
            "channelId": self.channel_id,
            "version": self.app_version,
            "sdkVersion": self.sdk_version,
            "env": 0,
            "deviceModel": self.device_model,
            "deviceSys": self.device_sys,
            "deviceType": self.device_type,
            "deviceName": self.device_name,
            "t": int(time.time() * 1000),
        }
        if extra:
            for k, v in extra.items():
                if v is not None:
                    params[k] = v
        return params

    def _raise_for_api_error(self, path: str, code: Any, message: str, payload: dict[str, Any]) -> None:
        msg = str(message or "").strip()
        maint_hit = _match_maintenance_text(msg, self.maintenance_keywords)
        if maint_hit:
            raise ServerMaintenanceError(f"检测到服务器维护: {maint_hit}", detail=msg)
        msg_lower = msg.lower()
        if any(m in msg or m in msg_lower for m in _NO_PLAYTIME_ERROR_MARKERS):
            raise CloudPlaytimeExhaustedError(msg or CLOUD_NO_PLAYTIME_MESSAGE, cloud_quota=self.last_quota)
        try:
            code_int: int | None = int(code)
        except (TypeError, ValueError):
            code_int = None
        if (code_int is not None and code_int in WANMEI_AUTH_ERROR_CODES) or any(
            m in msg or m in msg_lower for m in _AUTH_ERROR_MARKERS
        ):
            raise CloudLoginRequiredError(msg or f"完美云游戏登录态已失效 ({path}, code={code})")
        raise RuntimeError(f"完美云游戏接口 {path} 失败 (code={code}): {msg or payload}")

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_status_codes: frozenset[int] = frozenset(),
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.request(
                method.upper(),
                url,
                params=params,
                data=data,
                json=json_body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"请求完美云游戏接口 {path} 失败: {exc}") from exc

        if resp.status_code in (401, 403):
            raise CloudLoginRequiredError(f"完美云游戏登录态已失效 ({path}, HTTP {resp.status_code})")
        if not (200 <= resp.status_code < 300):
            raise RuntimeError(f"完美云游戏接口 {path} 返回 HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"完美云游戏接口 {path} 响应非合法 JSON") from exc

        if not isinstance(payload, dict):
            raise RuntimeError(f"完美云游戏接口 {path} 响应格式异常")

        code = payload.get("code")
        status = payload.get("status")
        msg = str(payload.get("message") or payload.get("msg") or "").strip()

        # Queued status codes (9001/9002) are valid non-error control responses for cloud/game/start
        if (isinstance(code, int) and code in allow_status_codes) or (
            isinstance(status, int) and status in allow_status_codes
        ):
            return payload

        if code is not None and code not in (0, 200, "0", "200"):
            self._raise_for_api_error(path, code, msg, payload)
        if status is not None and status not in (0, 200, "0", "200", "ok", "OK"):
            # Only treat numeric non-zero status as error if not explicitly allowed
            if isinstance(status, int) and status not in allow_status_codes:
                self._raise_for_api_error(path, status, msg, payload)

        return payload

    @staticmethod
    def _unwrap_result(payload: dict[str, Any]) -> Any:
        if "result" in payload and payload["result"] is not None:
            return payload["result"]
        if "data" in payload and payload["data"] is not None:
            return payload["data"]
        return payload

    def init_config(self) -> dict[str, Any]:
        """Fetch ``GET /cloud/game/initConfig`` for WeLink tenant/ISP domain & maintenance check."""
        payload = self._request_json(
            "GET",
            "/cloud/game/initConfig",
            params=self._common_params(),
        )
        res = self._unwrap_result(payload)
        cfg = res if isinstance(res, dict) else {}

        if cfg.get("isMaintain") or cfg.get("maintain") or cfg.get("maintenance"):
            detail = str(cfg.get("maintainNotice") or cfg.get("notice") or cfg.get("message") or "云游戏服务器维护中")
            raise ServerMaintenanceError("云游戏服务器维护中", detail=detail)
        notice = str(cfg.get("notice") or cfg.get("maintainNotice") or "")
        maint_hit = _match_maintenance_text(notice, self.maintenance_keywords)
        if maint_hit:
            raise ServerMaintenanceError(f"检测到服务器维护: {maint_hit}", detail=notice)

        tenant_key = str(_first_present(cfg, ("appTenantKey", "tenantKey", "tenant_key")) or "").strip()
        if tenant_key:
            self.tenant_key = tenant_key
        isp_domain = str(_first_present(cfg, ("appAccessDomain", "ispUrl", "isp_url")) or "").strip()
        if isp_domain:
            self.isp_url = isp_domain.rstrip("/")
        if cfg.get("wsUrl") or cfg.get("ws_url"):
            self.ws_url = str(cfg.get("wsUrl") or cfg.get("ws_url")).strip()
        if cfg.get("aesKey") or cfg.get("aes_key"):
            self.aes_key = str(cfg.get("aesKey") or cfg.get("aes_key")).strip()
        if cfg.get("aesIv") or cfg.get("aes_iv"):
            self.aes_iv = str(cfg.get("aesIv") or cfg.get("aes_iv")).strip()
        return cfg

    def login(self) -> dict[str, Any]:
        """Authenticate cloud gaming session via ``POST /cloud/game/login``."""
        extra: dict[str, Any] = {
            "oneAppId": self.one_app_id,
            "onePlatformId": self.one_platform_id,
        }
        uid = self._effective_uid()
        if uid:
            extra["userId"] = uid
        payload = self._request_json(
            "POST",
            "/cloud/game/login",
            data=self._common_params(extra),
        )
        res = self._unwrap_result(payload)
        data = res if isinstance(res, dict) else {}

        one_token = str(
            _first_present(data, ("oneToken", "one_token", "token", "accessToken", "sdkToken")) or ""
        ).strip()
        one_uid = str(
            _first_present(data, ("oneUid", "one_uid", "uid", "userId", "user_id")) or ""
        ).strip()
        client_ip = str(
            _first_present(data, ("clientIp", "client_ip", "userIp", "user_ip", "ip")) or ""
        ).strip()

        if one_token:
            self.one_token = one_token
        if one_uid:
            self.one_uid = one_uid
            if not self.uid:
                self.uid = one_uid
        if client_ip:
            self.client_ip = client_ip
        return data

    def get_user_info(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Query ``GET /cloud/game/getUserInfo`` and parse unified ``cloud_quota``."""
        extra: dict[str, Any] = {}
        uid = self._effective_uid()
        if uid:
            extra["userId"] = uid
        payload = self._request_json(
            "GET",
            "/cloud/game/getUserInfo",
            params=self._common_params(extra),
        )
        res = self._unwrap_result(payload)
        info = res if isinstance(res, dict) else {}

        if not self.one_token and info.get("oneToken"):
            self.one_token = str(info["oneToken"]).strip()
        if not self.one_uid and (info.get("oneUid") or info.get("uid")):
            self.one_uid = str(info.get("oneUid") or info.get("uid")).strip()
        if not self.uid and (info.get("uid") or info.get("oneUid")):
            self.uid = str(info.get("uid") or info.get("oneUid")).strip()
        if not self.client_ip and (info.get("clientIp") or info.get("userIp") or info.get("ip")):
            self.client_ip = str(info.get("clientIp") or info.get("userIp") or info.get("ip")).strip()

        quota = parse_wanmei_user_info_quota(info)
        self.last_quota = dict(quota)
        return info, quota

    def query_node_list(self) -> list[dict[str, Any]]:
        """Fetch available cloud gaming server nodes from ``GET /cloud/game/query/nodeList``."""
        extra: dict[str, Any] = {}
        uid = self._effective_uid()
        if uid:
            extra["userId"] = uid
        payload = self._request_json(
            "GET",
            "/cloud/game/query/nodeList",
            params=self._common_params(extra),
        )
        res = self._unwrap_result(payload)
        raw_list: Any = res
        if isinstance(res, dict):
            for k in ("nodeList", "nodes", "list", "items"):
                if isinstance(res.get(k), list):
                    raw_list = res[k]
                    break
        if not isinstance(raw_list, list):
            return []
        return [item for item in raw_list if isinstance(item, dict)]

    @staticmethod
    def pick_node(nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Select the best available cloud gaming node.

        Live ``id.wanmei.com/cloud/game/query/nodeList`` returns ``nodeStatus`` where:
        ``0`` = 空闲 (best), ``1`` = 良好, ``2`` = 拥挤, ``3`` = 爆满.
        """
        if not nodes:
            return None

        def _is_available(node: dict[str, Any]) -> bool:
            if "nodeStatus" in node and node["nodeStatus"] is not None:
                # 0..3 are all valid selectable load levels; only negative values would mean disabled
                ns = _coerce_nonneg_int(node["nodeStatus"])
                return ns is not None
            st = node.get("status")
            if st is None:
                return True
            if isinstance(st, bool):
                return st
            if isinstance(st, (int, float)):
                return int(st) != 0
            return str(st).strip().lower() not in ("offline", "disabled", "maintenance", "full", "0", "false")

        candidates = [n for n in nodes if _is_available(n)] or list(nodes)

        def _score(node: dict[str, Any]) -> tuple[int, int, int, int]:
            raw_ns = node.get("nodeStatus")
            ns = _coerce_nonneg_int(raw_ns) if raw_ns is not None else None
            ns_rank = ns if ns is not None else 99
            is_rec = 0 if (node.get("recommend") or node.get("isDefault") or node.get("default")) else 1
            q_cnt = _coerce_nonneg_int(_first_present(node, ("queueCount", "queueSize", "waitNum", "queue")))
            ping = _coerce_nonneg_int(_first_present(node, ("pingResult", "ping", "latency", "rtt")))
            return (ns_rank, is_rec, q_cnt if q_cnt is not None else 999999, ping if ping is not None else 999999)

        return min(candidates, key=_score)

    @staticmethod
    def _extract_node_id(node: dict[str, Any] | None) -> Any:
        if not isinstance(node, dict):
            return None
        return _first_present(node, ("node", "nodeId", "id", "regionId", "areaId", "code", "nodeCode"))

    def _resolve_welink_gs_ip(
        self,
        raw_gs_ip: Any,
        *,
        isp_url: str = "",
        tenant_key: str = "",
    ) -> tuple[str, list[dict[str, Any]]]:
        """Resolve single-IP or multi-ISP JSON array ``gsIp`` (``[{"type":"CTCC","lineIp":"..."}]``)."""
        ip_list: list[dict[str, Any]] = []
        if isinstance(raw_gs_ip, list):
            ip_list = [item for item in raw_gs_ip if isinstance(item, dict)]
        elif isinstance(raw_gs_ip, dict):
            ip = str(_first_present(raw_gs_ip, ("lineIp", "ip", "host")) or "").strip()
            return ip, [raw_gs_ip] if ip else []
        elif isinstance(raw_gs_ip, str):
            text = raw_gs_ip.strip()
            if not text:
                return "", []
            if text.startswith("[") or ("type" in text and "lineIp" in text):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        ip_list = [item for item in parsed if isinstance(item, dict)]
                    elif isinstance(parsed, dict):
                        ip = str(_first_present(parsed, ("lineIp", "ip", "host")) or "").strip()
                        return ip, [parsed] if ip else []
                except ValueError:
                    return text, []
            else:
                return text, []
        else:
            return "", []

        if not ip_list:
            return "", []

        # If multiple ISP lines exist and isp_url is configured, query /sdk_api/web/getIsp (matching WelinkCloudGame.min.js)
        matched_ip = ""
        base_isp = str(isp_url or "").strip().rstrip("/")
        if len(ip_list) > 1 and base_isp:
            try:
                isp_sess = self.session
                if _is_loopback_url(base_isp) and isp_sess.trust_env:
                    isp_sess = requests.Session()
                    isp_sess.trust_env = False
                resp = isp_sess.post(
                    f"{base_isp}/sdk_api/web/getIsp",
                    files={
                        "requestId": (None, uuid.uuid4().hex),
                        "tenantKey": (None, str(tenant_key or self.tenant_key or "12346579916134")),
                    },
                    timeout=2.0,
                )
                if resp.status_code == 200:
                    j = resp.json()
                    if isinstance(j, dict) and j.get("code") == 200 and isinstance(j.get("data"), dict):
                        client_isp = str(j["data"].get("type") or "").strip()
                        if client_isp:
                            for entry in ip_list:
                                if str(entry.get("type") or "").strip() == client_isp:
                                    cand = str(_first_present(entry, ("lineIp", "ip")) or "").strip()
                                    if cand:
                                        matched_ip = cand
                                        break
            except Exception as exc:
                logger.debug("WeLink getIsp lookup failed (falling back to first lineIp): %s", exc)

        if matched_ip:
            return matched_ip, ip_list
        for entry in ip_list:
            cand = str(_first_present(entry, ("lineIp", "ip")) or "").strip()
            if cand:
                return cand, ip_list
        return "", ip_list

    def _build_client_sdp_info(
        self,
        schedule: dict[str, Any],
        *,
        width: int = 1920,
        height: int = 1080,
    ) -> dict[str, Any]:
        """Build the client-side ``sdpInfo`` JSON matching ``WelinkCloudGame.5.15.3.getSDPInfo()``."""
        raw_codec = _first_present(schedule, ("codecType", "codec_type"))
        try:
            codec_num = int(raw_codec) if raw_codec is not None else WELINK_CODEC_H264
        except (TypeError, ValueError):
            codec_num = WELINK_CODEC_H264

        player_role: Any = schedule.get("playerRole")
        if player_role is None:
            player_role = ""

        return {
            "local": {
                "v": self.sdk_version,
                "os": self.device_type,
                "t": "h5",
                "dpi": 0,
                "decode": codec_num,
                "sample_rate": 48000,
                "channel": 2,
                "audio_format": "opus",
                "screen_width": int(width),
                "screen_height": int(height),
            },
            "user": {
                "u": str(_first_present(schedule, ("userId", "user_id")) or self._effective_uid()),
                "t": str(_first_present(schedule, ("gsmToken", "gsm_token")) or ""),
                "p": str(_first_present(schedule, ("playerId", "player_id")) or ""),
                "r": player_role,
            },
            "function": {
                "tr_file_pb": 0,
                "tr_json_pb": 0,
                "input_ver": [1, 2, 3],
                "support_cmd_v2": True,
            },
            "net": {
                "t": "connected",
            },
        }

    def _parse_schedule_to_welink(
        self,
        raw_schedule: Any,
        outer_data: dict[str, Any],
        *,
        width: int = 1920,
        height: int = 1080,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        if isinstance(raw_schedule, str):
            text = raw_schedule.strip()
            if not text:
                raise RuntimeError("cloud/game/start 返回空的 schedule 字段")
            try:
                schedule = json.loads(text)
            except ValueError as exc:
                raise RuntimeError(f"解析 schedule JSON 失败: {exc}") from exc
        elif isinstance(raw_schedule, dict):
            schedule = dict(raw_schedule)
        else:
            raise RuntimeError("cloud/game/start 响应缺少有效的 schedule 字段")

        if not isinstance(schedule, dict):
            raise RuntimeError("schedule 解析结果不是 JSON 对象")

        isp_url = str(
            _first_present(schedule, ("ispUrl", "isp_url", "appAccessDomain"))
            or _first_present(outer_data, ("ispUrl", "isp_url", "appAccessDomain"))
            or self.isp_url
            or WELINK_DEFAULT_ISP_URL
        ).strip().rstrip("/")

        raw_gs_ip = _first_present(schedule, ("gsIp", "gs_ip", "ip", "host"))
        gs_ip, _ = self._resolve_welink_gs_ip(raw_gs_ip, isp_url=isp_url, tenant_key=self.tenant_key)

        gs_ver = str(_first_present(schedule, ("gsVer", "gs_ver")) or "").strip()
        try:
            gs_ver_major = int(gs_ver.split(".", 1)[0]) if gs_ver else 0
        except (TypeError, ValueError):
            gs_ver_major = 0

        raw_port = _first_present(schedule, ("webRtcPort", "webrtc_port", "rtcPort", "port"))
        try:
            webrtc_port = int(raw_port) if raw_port is not None else 0
        except (TypeError, ValueError):
            webrtc_port = 0

        raw_gs_port = _first_present(schedule, ("gsPort", "gs_port"))
        try:
            gs_port = int(raw_gs_port) if raw_gs_port is not None else 0
        except (TypeError, ValueError):
            gs_port = 0

        # Live WelinkCloudGame 5.15.3: when gsVer >= 5.x and gsPort is provided, webRtcPort = gsPort
        effective_port = gs_port if (gs_ver_major >= 5 and gs_port > 0) else (webrtc_port or gs_port)

        gs_url = str(_first_present(schedule, ("gsUrl", "gs_url")) or "").strip()
        if not gs_url and gs_ip and effective_port > 0:
            gs_url = f"ws://{gs_ip}:{effective_port}"

        ws_url = str(
            _first_present(schedule, ("wsUrl", "ws_url", "signalingUrl"))
            or _first_present(outer_data, ("wsUrl", "ws_url"))
            or self.ws_url
            or WELINK_DEFAULT_WS_URL
        ).strip()

        raw_packed = _first_present(schedule, ("packedData", "packed_data"))
        if isinstance(raw_packed, (dict, list)):
            packed_data = json.dumps(raw_packed, ensure_ascii=False)
        else:
            packed_data = str(raw_packed or "")

        raw_sdp = _first_present(schedule, ("sdpInfo", "sdp_info"))
        sdp_info: dict[str, Any]
        if isinstance(raw_sdp, str) and raw_sdp.strip():
            try:
                parsed_sdp = json.loads(raw_sdp)
                sdp_info = parsed_sdp if isinstance(parsed_sdp, dict) and parsed_sdp else self._build_client_sdp_info(
                    schedule, width=width, height=height
                )
            except ValueError:
                sdp_info = self._build_client_sdp_info(schedule, width=width, height=height)
        elif isinstance(raw_sdp, dict) and raw_sdp:
            sdp_info = dict(raw_sdp)
        else:
            sdp_info = self._build_client_sdp_info(schedule, width=width, height=height)

        auth = str(_first_present(schedule, ("auth", "authToken")) or "")
        verify = str(_first_present(schedule, ("verify", "verifyToken")) or "")

        one_token = str(
            _first_present(outer_data, ("oneToken", "one_token"))
            or _first_present(schedule, ("oneToken", "one_token"))
            or self.one_token
            or ""
        ).strip()
        one_uid = str(
            _first_present(outer_data, ("oneUid", "one_uid", "uid"))
            or _first_present(schedule, ("oneUid", "one_uid", "uid"))
            or self.one_uid
            or self.uid
            or ""
        ).strip()
        client_ip = str(
            _first_present(outer_data, ("clientIp", "client_ip", "userIp"))
            or _first_present(schedule, ("clientIp", "client_ip", "userIp"))
            or self.client_ip
            or ""
        ).strip()

        welink: dict[str, Any] = {
            "ws_url": ws_url,
            "gs_url": gs_url,
            "gs_ip": gs_ip,
            "webrtc_port": effective_port,
            "isp_url": isp_url,
            "packed_data": packed_data,
            "sdp_info": sdp_info,
            "auth": auth,
            "verify": verify,
            "onesdk_login": {
                "aes_key": self.aes_key,
                "aes_iv": self.aes_iv,
                "token": one_token,
                "user_id": one_uid,
                "user_ip": client_ip,
                "device_info": self._build_device_info(),
            },
        }
        if gs_ver:
            welink["gs_ver"] = gs_ver
        if gs_port > 0:
            welink["gs_port"] = gs_port
        if self.tenant_key:
            welink["tenant_key"] = self.tenant_key
        return welink, schedule

    def _build_biz_data(self) -> str:
        """Build WeLink ``getBizData()`` JSON string sent inside ``clientSubmit.bizData``."""
        return json.dumps(
            {
                "btype": "",
                "os": self.device_type,
                "osVer": self.device_model,
                "clientVer": self.sdk_version,
                "osCategory": "H5",
                "isOneLine": 1,
                "extSDK": json.dumps({"certHash": True}, separators=(",", ":")),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @staticmethod
    def _resolve_native_bitrate(bit_rate: int | None = None) -> int:
        if bit_rate is not None:
            return int(bit_rate)
        raw = str(os.environ.get("OKNTE_NATIVE_BITRATE", "") or "").strip()
        if raw:
            try:
                val = int(raw)
                if 1000 <= val <= 30000:
                    return val
            except ValueError:
                pass
        return int(WELINK_DEFAULT_BITRATE)

    def start_game(
        self,
        *,
        node_id: Any = None,
        width: int = 1920,
        height: int = 1080,
        fps: int = WELINK_DEFAULT_FPS,
        bit_rate: int | None = None,
        codec_type: int = WELINK_CODEC_H264,
    ) -> dict[str, Any]:
        """Invoke ``GET /cloud/game/start`` (returns queued state on 9001/9002 or WeLink dispatch)."""
        w, h = int(width), int(height)
        effective_bitrate = self._resolve_native_bitrate(bit_rate)
        client_submit = json.dumps(
            {
                "fps": int(fps),
                "resolution": f"{w}x{h}",
                "codecType": int(codec_type),
                "bizData": self._build_biz_data(),
                "bitRate": effective_bitrate,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        client_ext = json.dumps(
            {
                "cmdLine": f"-windowed  -ResX={w} -ResY={h}",
                "extData": "",
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        extra: dict[str, Any] = {
            "userId": self._effective_uid() or None,
            "node": node_id,
            "clientSubmit": client_submit,
            "clientExt": client_ext,
        }
        payload = self._request_json(
            "GET",
            "/cloud/game/start",
            params=self._common_params(extra),
            allow_status_codes=WANMEI_QUEUE_STATUS_CODES,
        )
        res = self._unwrap_result(payload)
        data = res if isinstance(res, dict) else {}

        raw_status = _first_present(data, ("status",))
        if raw_status is None:
            raw_status = _first_present(payload, ("status", "code"))
        try:
            status_int = int(raw_status) if raw_status is not None else 0
        except (TypeError, ValueError):
            status_int = 0

        if status_int in WANMEI_QUEUE_STATUS_CODES:
            pos = _coerce_nonneg_int(_first_present(data, ("rank", "position", "queuePos", "index")))
            total = _coerce_nonneg_int(_first_present(data, ("queueSize", "queuesize", "total", "waitNum")))
            eta_raw = _first_present(data, ("estimate", "waitTime", "eta"))
            eta_str = ""
            if eta_raw is not None and str(eta_raw).strip() and str(eta_raw).strip() != "--":
                s_eta = str(eta_raw).strip()
                eta_str = s_eta if ("分" in s_eta or "秒" in s_eta or "min" in s_eta.lower()) else f"{s_eta}分钟"
            queue_info = {
                "in_queue": True,
                "ready_to_enter": False,
                "status": status_int,
                "position": pos,
                "total": total,
                "eta": eta_str,
                "queue_id": str(_first_present(data, ("queueId", "ticketId", "taskId")) or ""),
                "node": str((self.last_node or {}).get("nodeName") or (self.last_node or {}).get("name") or ""),
            }
            self.last_queue_info = queue_info
            return {
                "queued": True,
                "dispatched": False,
                "status": status_int,
                "queue_info": queue_info,
                "raw": payload,
            }

        raw_schedule = _first_present(data, ("schedule",))
        if raw_schedule is None:
            raw_schedule = payload.get("schedule")
        if raw_schedule is None and any(k in data for k in ("gsIp", "packedData", "webRtcPort", "gsPort")):
            raw_schedule = data

        welink, schedule = self._parse_schedule_to_welink(raw_schedule, data, width=w, height=h)
        self.last_queue_info = None
        return {
            "queued": False,
            "dispatched": True,
            "status": status_int,
            "welink": welink,
            "schedule": schedule,
            "raw": payload,
        }

    def quit_queue(self, *, node_id: Any = None, queue_id: str = "") -> dict[str, Any]:
        """Cancel an active cloud queue via ``GET /cloud/game/queue/quit``."""
        _ = queue_id
        params = self._common_params(
            {
                "node": node_id,
                "userId": self._effective_uid() or None,
            }
        )
        try:
            return self._request_json("GET", "/cloud/game/queue/quit", params=params)
        except Exception as exc:
            logger.debug("cloud/game/queue/quit ignored error: %s", exc)
            return {"ok": False, "error": str(exc)}

    def acquire_session_dispatch(
        self,
        *,
        width: int = 1920,
        height: int = 1080,
        queue_timeout: float = 3600.0,
        poll_interval: float = 5.0,
        stop_event: threading.Event | None = None,
        on_quota: Callable[[dict[str, Any]], None] | None = None,
        on_queue: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Run full Wanmei HTTP control-plane handshake -> quota guard -> queue poll -> WeLink dispatch."""
        # 1. initConfig (enforces maintenance and auth-expired checks; continues on transient non-auth errors)
        try:
            self.init_config()
        except (ServerMaintenanceError, CloudLoginRequiredError):
            raise
        except Exception as exc:
            logger.debug("cloud/game/initConfig skipped/failed (continuing with defaults): %s", exc)

        if stop_event is not None and stop_event.is_set():
            return {"ok": False, "stopped": True, "message": "任务已停止"}

        # 2. cloud/game/login
        self.login()

        if stop_event is not None and stop_event.is_set():
            return {"ok": False, "stopped": True, "message": "任务已停止"}

        # 3. cloud/game/getUserInfo -> cloud_quota + no_playtime early abort!
        _, quota = self.get_user_info()
        if callable(on_quota):
            try:
                on_quota(dict(quota))
            except Exception:
                pass
        if quota.get("exhausted"):
            raise CloudPlaytimeExhaustedError(CLOUD_NO_PLAYTIME_MESSAGE, cloud_quota=quota)

        if stop_event is not None and stop_event.is_set():
            return {"ok": False, "stopped": True, "message": "任务已停止"}

        # 4. cloud/game/query/nodeList -> select node
        nodes = self.query_node_list()
        picked = self.pick_node(nodes)
        self.last_node = picked
        node_id = self._extract_node_id(picked)

        # 5. Poll cloud/game/start every poll_interval seconds while queued (9001/9002)
        deadline = time.monotonic() + max(5.0, float(queue_timeout))
        step_sec = max(0.05, float(poll_interval))
        last_queue_id = ""
        in_queue = False

        while True:
            if stop_event is not None and stop_event.is_set():
                if in_queue:
                    self.quit_queue(node_id=node_id, queue_id=last_queue_id)
                return {"ok": False, "stopped": True, "message": "任务已停止"}

            res = self.start_game(node_id=node_id, width=width, height=height)
            if res.get("dispatched"):
                return {
                    "ok": True,
                    "stopped": False,
                    "welink": res["welink"],
                    "schedule": res.get("schedule"),
                    "quota": dict(self.last_quota),
                    "uid": self.uid or self.one_uid,
                    "node": picked,
                }

            if res.get("queued"):
                in_queue = True
                qinfo = dict(res.get("queue_info") or {})
                last_queue_id = str(qinfo.get("queue_id") or last_queue_id)
                if callable(on_queue):
                    try:
                        on_queue(qinfo)
                    except Exception:
                        pass
                logger.info(
                    "Wanmei cloud queued (status=%s pos=%s/%s eta=%s)",
                    qinfo.get("status"),
                    qinfo.get("position"),
                    qinfo.get("total"),
                    qinfo.get("eta") or "-",
                )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.quit_queue(node_id=node_id, queue_id=last_queue_id)
                    raise RuntimeError(f"《异环云游戏》原生协议排队超时 ({int(queue_timeout)}s)")
                wait_s = min(step_sec, remaining)
                if stop_event is not None:
                    if stop_event.wait(wait_s):
                        self.quit_queue(node_id=node_id, queue_id=last_queue_id)
                        return {"ok": False, "stopped": True, "message": "已退出云游戏排队并停止任务"}
                else:
                    time.sleep(wait_s)
                continue

            raise RuntimeError(f"cloud/game/start 未返回有效调度信息: {res.get('raw')}")


class NativeStreamCaptureMethod(_OkBaseCaptureMethod):
    """Browserless capture method backed by CloudGameManager's Go ``cgm-webrtc`` sidecar."""

    name = "Native WebRTC Sidecar Capture"
    description = "Browserless Go cgm-webrtc sidecar capture (BGR24 + Opus PCM)"
    is_native_capture = True

    def __init__(
        self,
        config: dict[str, Any],
        exit_event: Any,
        global_config: Any = None,
    ):
        super().__init__()
        self.config = dict(config or {})
        self.exit_event = exit_event
        self.global_config = global_config

        res = self.config.get("resolution", (1920, 1080))
        self._size = (int(res[0]), int(res[1]))
        self.account_tag = sanitize_account_tag(self.config.get("account_tag", "default"))
        self.audio_capture_enabled = bool(self.config.get("audio_capture", True))
        self.sidecar_url = str(
            self.config.get("native_sidecar_url")
            or self.config.get("sidecar_url")
            or os.environ.get("CGM_NATIVE_SIDECAR_URL")
            or ""
        ).strip().rstrip("/")
        self.sidecar_token = str(
            self.config.get("native_sidecar_token")
            or self.config.get("sidecar_token")
            or os.environ.get("CGM_NATIVE_SIDECAR_TOKEN")
            or ""
        ).strip()
        self.video_transport = str(self.config.get("video_transport") or "auto").strip().lower()
        self.input_transport = str(self.config.get("input_transport") or "http").strip().lower()
        self.request_timeout = max(0.5, float(self.config.get("request_timeout", 10.0)))
        self.frame_timeout_ms = max(50, int(self.config.get("frame_timeout_ms", 2000)))
        self._max_capture_fps: float = _resolve_max_capture_fps(self.config)

        # Compatibility attributes expected by ok-script / HeadlessRuntime
        self.cdp_url = ""
        self.hwnd = 0
        self.x_offset = 0
        self.y_offset = 0
        self.exe_full_path = ""

        self._http = _make_sidecar_session(self.sidecar_url, self.sidecar_token)
        self._http_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._frame_lock = threading.Lock()
        self._video_ws_lock = threading.Lock()
        self._input_ws_lock = threading.Lock()

        self.session_id: str = ""
        self._session_state: str = "idle"
        self._closed: bool = False
        self._video_ws: Any = None
        self._video_ws_cm: Any = None
        self._video_ws_failed_at: float = 0.0
        self._input_ws: Any = None
        self._input_ws_cm: Any = None
        self._input_ws_failed_at: float = 0.0

        self._frame_source: str = "Native WebRTC"
        self._video_color_space: dict[str, Any] | None = None
        self._last_frame: np.ndarray | None = None
        self._last_frame_seq: int = 0
        self._last_frame_ts: float = 0.0
        self._last_status: dict[str, Any] = {}
        self._last_http_error: tuple[int, str, float] | None = None

        self._input_active_lock = threading.Lock()
        self._input_active_count: int = 0
        self._input_seq: int = 0
        self._input_idle_event = threading.Event()
        self._input_idle_event.set()

        self._audio_lock = threading.Lock()
        self._audio_listeners: list[Any] = []
        self._audio_forwarding: bool = False
        self._audio_forwarding_event = threading.Event()
        self._audio_chunks_received: int = 0

    def get_auth_headers(self) -> dict[str, str]:
        return build_sidecar_headers(self.sidecar_token)

    def get_audio_ws_url(self) -> str | None:
        sid = self.session_id
        if not sid or not self.sidecar_url:
            return None
        return build_sidecar_ws_url(self.sidecar_url, f"/api/sessions/{sid}/audio", self.sidecar_token)

    def get_video_ws_url(self) -> str | None:
        sid = self.session_id
        if not sid or not self.sidecar_url:
            return None
        return build_sidecar_ws_url(self.sidecar_url, f"/api/sessions/{sid}/video", self.sidecar_token)

    def get_input_ws_url(self) -> str | None:
        sid = self.session_id
        if not sid or not self.sidecar_url:
            return None
        return build_sidecar_ws_url(self.sidecar_url, f"/api/sessions/{sid}/input_ws", self.sidecar_token)

    @property
    def width(self) -> int:
        return int(self._size[0])

    @property
    def height(self) -> int:
        return int(self._size[1])

    @property
    def frame_source(self) -> str:
        return self._frame_source or "Native WebRTC"

    @property
    def video_color_space(self) -> dict[str, Any] | None:
        return dict(self._video_color_space) if isinstance(self._video_color_space, dict) else None

    @property
    def last_http_error(self) -> tuple[int, str, float] | None:
        return self._last_http_error

    @property
    def audio_forwarding(self) -> bool:
        with self._audio_lock:
            return self._audio_forwarding

    def get_recent_console_errors(self, limit: int = 5) -> list[str]:
        _ = limit
        return []

    def get_current_url(self) -> str:
        return str(self.config.get("url") or DEFAULT_CLOUD_URL)

    def get_abs_cords(self, x: int, y: int) -> tuple[int, int]:
        return int(x), int(y)

    def clickable(self) -> bool:
        return self.connected()

    def connected(self) -> bool:
        with self._state_lock:
            return (
                bool(self.session_id)
                and not self._closed
                and self._session_state not in ("ended", "error", "closed")
            )

    def has_live_webrtc_video(self) -> bool:
        return self.connected()

    def focus_game_surface(self) -> bool:
        return self.connected()

    def begin_input_action(self) -> None:
        with self._input_active_lock:
            self._input_active_count += 1
            self._input_idle_event.clear()

    def end_input_action(self) -> None:
        with self._input_active_lock:
            self._input_active_count = max(0, self._input_active_count - 1)
            if self._input_active_count == 0:
                self._input_idle_event.set()
        self._input_seq += 1
        self._last_frame_ts = 0.0

    def invalidate_capture_throttle(self) -> None:
        self._last_frame_ts = 0.0

    # ── Audio bridge ──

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

    def set_audio_forwarding(self, enabled: bool, *, sync: bool = False) -> bool:
        _ = sync
        flag = bool(enabled)
        with self._audio_lock:
            self._audio_forwarding = flag
            if flag:
                self._audio_forwarding_event.set()
            else:
                self._audio_forwarding_event.clear()
        return flag

    def dispatch_audio_samples(self, samples: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> bool:
        if samples is None or samples.size == 0:
            return False
        with self._audio_lock:
            self._audio_chunks_received += 1
            listeners = list(self._audio_listeners)
        for cb in listeners:
            try:
                cb(samples, int(sample_rate))
            except Exception as exc:
                logger.debug("Native audio listener raised: %s", exc)
        return bool(listeners)

    def get_audio_tap_status(self) -> dict[str, Any]:
        with self._audio_lock:
            return {
                "enabled": bool(self.audio_capture_enabled),
                "forwarding": bool(self._audio_forwarding),
                "connected": self.connected(),
                "listeners": len(self._audio_listeners),
                "chunks_received": self._audio_chunks_received,
                "transport": "native-sidecar-ws",
            }

    # ── Session lifecycle ──

    def start_browser(self) -> None:
        """Compatibility shim for ok-script/hooks: native sessions start via ``start_session``."""
        if self.connected():
            return
        raise RuntimeError("NativeStreamCaptureMethod 尚未建立原生协议会话，请先调用 start_session()")

    def start_session(
        self,
        welink_payload: dict[str, Any],
        *,
        game_id: str = "oknte",
        wait_streaming_timeout: float = 30.0,
        poll_interval: float = 0.25,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Call ``POST /api/sessions`` on ``cgm-webrtc`` and wait until ``state == 'streaming'``."""
        if not self.sidecar_url:
            raise RuntimeError("未配置 CGM_NATIVE_SIDECAR_URL")

        w, h = self._size
        req_body = {
            "game_id": str(game_id or "oknte"),
            "account_tag": self.account_tag,
            "protocol": "welink",
            "width": int(w),
            "height": int(h),
            "enable_audio": bool(self.audio_capture_enabled),
            "welink": dict(welink_payload),
        }
        with self._http_lock:
            resp = self._http.post(
                f"{self.sidecar_url}/api/sessions",
                json=req_body,
                timeout=self.request_timeout,
            )
        if not (200 <= resp.status_code < 300):
            self._last_http_error = (resp.status_code, f"{self.sidecar_url}/api/sessions", time.time())
            raise RuntimeError(f"cgm-webrtc 创建会话失败 (HTTP {resp.status_code}): {resp.text[:300]}")

        created = resp.json()
        sid = str(created.get("session_id") or "").strip()
        if not sid:
            raise RuntimeError(f"cgm-webrtc 创建会话响应缺少 session_id: {created}")

        with self._state_lock:
            self.session_id = sid
            self._session_state = str(created.get("state") or "connecting").lower()
            self._closed = False
            self._last_status = dict(created)

        if self._session_state == "streaming":
            return dict(created)

        deadline = time.monotonic() + max(1.0, float(wait_streaming_timeout))
        while time.monotonic() < deadline:
            if (stop_event is not None and stop_event.is_set()) or (
                self.exit_event is not None and self.exit_event.is_set()
            ):
                self.close()
                raise RuntimeError("原生云游戏连接已取消")
            st = self.get_status()
            state = str(st.get("state") or "").lower()
            if state == "streaming":
                return st
            if state in ("ended", "error"):
                reason = st.get("last_error") or st.get("ended_reason") or state
                self.close()
                raise RuntimeError(f"cgm-webrtc 会话连接失败 ({state}): {reason}")
            time.sleep(max(0.05, float(poll_interval)))

        self.close()
        raise RuntimeError(f"等待 cgm-webrtc 会话进入 streaming 超时 ({wait_streaming_timeout:.1f}s)")

    def get_status(self) -> dict[str, Any]:
        sid = self.session_id
        if not sid or self._closed:
            return {
                "session_id": sid,
                "state": "closed" if self._closed else "idle",
                "connected": False,
            }
        try:
            with self._http_lock:
                resp = self._http.get(
                    f"{self.sidecar_url}/api/sessions/{sid}/status",
                    timeout=min(5.0, self.request_timeout),
                )
            if resp.status_code in (404, 410):
                with self._state_lock:
                    self._session_state = "ended"
                return {"session_id": sid, "state": "ended", "connected": False}
            if not (200 <= resp.status_code < 300):
                self._last_http_error = (resp.status_code, f"/api/sessions/{sid}/status", time.time())
                return dict(self._last_status)
            st = resp.json()
            if isinstance(st, dict):
                with self._state_lock:
                    self._last_status = dict(st)
                    state = str(st.get("state") or self._session_state).lower()
                    self._session_state = state
                    sw = int(st.get("width") or 0)
                    sh = int(st.get("height") or 0)
                    if sw > 0 and sh > 0:
                        self._size = (sw, sh)
                    cs = st.get("color_space")
                    if cs:
                        self._video_color_space = {"color_space": cs} if isinstance(cs, str) else dict(cs)
                return dict(st)
        except Exception as exc:
            logger.debug("cgm-webrtc status poll failed: %s", exc)
        return dict(self._last_status)

    def _close_video_ws(self) -> None:
        with self._video_ws_lock:
            ws = self._video_ws
            cm = self._video_ws_cm
            self._video_ws = None
            self._video_ws_cm = None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass
        elif ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _close_input_ws(self) -> None:
        with self._input_ws_lock:
            ws = self._input_ws
            cm = self._input_ws_cm
            self._input_ws = None
            self._input_ws_cm = None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass
        elif ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._state_lock:
            sid = self.session_id
            already_closed = self._closed and not sid
            self._closed = True
            self._session_state = "closed"
            self.session_id = ""

        self.set_audio_forwarding(False)
        self._close_video_ws()
        self._close_input_ws()

        if sid and self.sidecar_url and not already_closed:
            try:
                with self._http_lock:
                    self._http.delete(
                        f"{self.sidecar_url}/api/sessions/{sid}",
                        timeout=3.0,
                    )
            except Exception as exc:
                logger.debug("DELETE /api/sessions/%s failed during close: %s", sid, exc)

        try:
            self._http.close()
        except Exception:
            pass

    # ── Video capture (WS CGMF + HTTP /frame.bgr + JPEG/PNG preview) ──

    def _fetch_frame_via_ws(self) -> np.ndarray | None:
        ws_url = self.get_video_ws_url()
        if not ws_url:
            return None
        from websockets.sync.client import connect as ws_connect

        headers = self.get_auth_headers()
        with self._video_ws_lock:
            if self._video_ws is None:
                cm = ws_connect(
                    ws_url,
                    additional_headers=headers or None,
                    open_timeout=2.5,
                    close_timeout=1.0,
                    max_size=32 * 1024 * 1024,
                )
                ws_obj = cm.__enter__()
                self._video_ws_cm = cm
                self._video_ws = ws_obj
            ws = self._video_ws
            ws.send("REQ")
            timeout_s = max(0.25, self.frame_timeout_ms / 1000.0)
            raw = ws.recv(timeout=timeout_s)
            if not isinstance(raw, (bytes, bytearray)):
                return None
            frame, w, h, seq = parse_cgmf_frame(bytes(raw))
            self._size = (w, h)
            self._last_frame = frame
            self._last_frame_seq = seq
            self._frame_source = "Native WebRTC WS"
            return frame.copy()

    def _fetch_frame_via_http(self) -> np.ndarray | None:
        sid = self.session_id
        if not sid or not self.sidecar_url:
            return None
        has_cached = self._last_frame is not None
        wait_seq = self._last_frame_seq if has_cached else 0
        timeout_ms = min(300, self.frame_timeout_ms) if has_cached else self.frame_timeout_ms
        with self._http_lock:
            resp = self._http.get(
                f"{self.sidecar_url}/api/sessions/{sid}/frame.bgr",
                params={"wait_seq": wait_seq, "timeout_ms": timeout_ms},
                timeout=max(2.0, (timeout_ms / 1000.0) + 2.0),
            )
        if resp.status_code == 204:
            return self._last_frame.copy() if self._last_frame is not None else None
        if resp.status_code in (404, 410):
            with self._state_lock:
                self._session_state = "ended"
            return None
        if resp.status_code != 200:
            self._last_http_error = (resp.status_code, f"/api/sessions/{sid}/frame.bgr", time.time())
            return self._last_frame.copy() if self._last_frame is not None else None

        w = int(resp.headers.get("X-Frame-Width") or self._size[0] or 1920)
        h = int(resp.headers.get("X-Frame-Height") or self._size[1] or 1080)
        seq = int(resp.headers.get("X-Frame-Seq") or (self._last_frame_seq + 1))
        cs = resp.headers.get("X-Frame-ColorSpace")
        if cs:
            self._video_color_space = {"color_space": cs}

        expected = w * h * 3
        raw = resp.content
        if len(raw) < expected:
            logger.warning("Short BGR24 frame from sidecar: got %d, expected %d (%dx%d)", len(raw), expected, w, h)
            return self._last_frame.copy() if self._last_frame is not None else None

        frame = np.frombuffer(raw[:expected], dtype=np.uint8).reshape((h, w, 3)).copy()
        self._size = (w, h)
        self._last_frame = frame
        self._last_frame_seq = seq
        self._frame_source = "Native WebRTC HTTP"
        return frame.copy()

    def do_get_frame(self) -> np.ndarray | None:
        if not self.connected():
            return None
        with self._frame_lock:
            now = time.monotonic()
            if self._max_capture_fps > 0 and self._last_frame is not None and self._last_frame_ts > 0:
                min_interval = 1.0 / self._max_capture_fps
                if (now - self._last_frame_ts) < min_interval:
                    return self._last_frame.copy()

            frame: np.ndarray | None = None
            use_ws = self.video_transport in ("ws", "auto")
            if use_ws and (now - self._video_ws_failed_at) >= 10.0:
                try:
                    frame = self._fetch_frame_via_ws()
                except Exception as exc:
                    logger.debug("Native video WS failed (%s); falling back to HTTP /frame.bgr", exc)
                    self._close_video_ws()
                    self._video_ws_failed_at = time.monotonic()
                    if self.video_transport == "ws":
                        frame = None

            if frame is None and self.video_transport in ("http", "auto"):
                try:
                    frame = self._fetch_frame_via_http()
                except Exception as exc:
                    logger.debug("Native HTTP /frame.bgr failed: %s", exc)
                    frame = self._last_frame.copy() if self._last_frame is not None else None

            if frame is not None:
                self._last_frame_ts = time.monotonic()
            return frame

    def do_get_frame_wait(self, timeout: float) -> np.ndarray | None:
        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline:
            frame = self.do_get_frame()
            if frame is not None:
                return frame
            time.sleep(0.03)
        return None

    def capture_bgr(self) -> np.ndarray | None:
        return self.do_get_frame()

    def capture_jpeg(self, quality: int = 75, width: int | None = None) -> bytes | None:
        if not self.connected():
            return None
        sid = self.session_id
        q = max(10, min(95, int(quality)))
        params: dict[str, Any] = {"quality": q}
        if width is not None and int(width) > 0:
            params["width"] = int(width)
        try:
            with self._http_lock:
                resp = self._http.get(
                    f"{self.sidecar_url}/api/sessions/{sid}/frame.jpg",
                    params=params,
                    timeout=min(5.0, self.request_timeout),
                )
            if resp.status_code == 200 and resp.content:
                return resp.content
        except Exception as exc:
            logger.debug("Sidecar /frame.jpg failed, falling back to local BGR encode: %s", exc)

        frame = self.capture_bgr()
        if frame is None:
            return None
        import cv2

        if width is not None and int(width) > 0 and frame.shape[1] > int(width):
            scale = int(width) / float(frame.shape[1])
            new_h = max(1, int(round(frame.shape[0] * scale)))
            frame = cv2.resize(frame, (int(width), new_h), interpolation=cv2.INTER_AREA)
        ok, enc = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), q])
        return enc.tobytes() if ok else None

    def capture_png(self) -> bytes | None:
        frame = self.capture_bgr()
        if frame is None:
            return None
        import cv2

        ok, enc = cv2.imencode(".png", frame)
        return enc.tobytes() if ok else None

    # ── Sidecar input forwarding & remote_* operator API ──

    def send_input(self, payload: dict[str, Any]) -> bool:
        if not self.connected():
            return False
        sid = self.session_id

        if self.input_transport in ("ws", "auto") and (time.monotonic() - self._input_ws_failed_at) >= 10.0:
            ws_url = self.get_input_ws_url()
            if ws_url:
                try:
                    from websockets.sync.client import connect as ws_connect

                    with self._input_ws_lock:
                        if self._input_ws is None:
                            cm = ws_connect(
                                ws_url,
                                additional_headers=self.get_auth_headers() or None,
                                open_timeout=2.0,
                                close_timeout=1.0,
                            )
                            ws_obj = cm.__enter__()
                            self._input_ws_cm = cm
                            self._input_ws = ws_obj
                        self._input_ws.send(json.dumps(payload, separators=(",", ":")))
                    self.invalidate_capture_throttle()
                    return True
                except Exception as exc:
                    logger.debug("Native input_ws failed (%s); falling back to HTTP /input", exc)
                    self._close_input_ws()
                    self._input_ws_failed_at = time.monotonic()

        try:
            with self._http_lock:
                resp = self._http.post(
                    f"{self.sidecar_url}/api/sessions/{sid}/input",
                    json=payload,
                    timeout=min(5.0, self.request_timeout),
                )
            if 200 <= resp.status_code < 300:
                self.invalidate_capture_throttle()
                return True
            self._last_http_error = (resp.status_code, f"/api/sessions/{sid}/input", time.time())
            return False
        except Exception as exc:
            logger.debug("Native POST /input failed: %s", exc)
            return False

    def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        btn = "right" if button == "right" else ("middle" if button == "middle" else "left")
        return self.send_input(
            {
                "op": "mouse_click",
                "button": btn,
                "x": int(round(x)),
                "y": int(round(y)),
                "hold_ms": max(1, int(delay_ms)),
            }
        )

    def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
        act = str(action or "").strip().lower()
        btn = "right" if button == "right" else ("middle" if button == "middle" else "left")
        ix, iy = int(round(x)), int(round(y))
        if act == "move":
            return self.send_input({"op": "mouse_move", "x": ix, "y": iy})
        if act == "down":
            return self.send_input({"op": "mouse_down", "button": btn, "x": ix, "y": iy})
        if act == "up":
            return self.send_input({"op": "mouse_up", "button": btn, "x": ix, "y": iy})
        return False

    def remote_mouse_delta(self, dx: int, dy: int, *, steps: int = 5, delay: float = 0.005) -> bool:
        if not self.connected():
            return False
        total_dx = int(dx)
        total_dy = int(dy)
        if total_dx == 0 and total_dy == 0:
            return True
        n = max(1, int(steps or 1))
        if abs(total_dx) <= 1 and abs(total_dy) <= 1:
            n = 1
        sent_x = 0
        sent_y = 0
        ok = True
        for i in range(1, n + 1):
            target_x = int(round(total_dx * i / n))
            target_y = int(round(total_dy * i / n))
            step_x = target_x - sent_x
            step_y = target_y - sent_y
            sent_x = target_x
            sent_y = target_y
            if step_x == 0 and step_y == 0:
                continue
            if not self.send_input({"op": "mouse_move_rel", "dx": step_x, "dy": step_y}):
                ok = False
            if i < n and delay > 0:
                time.sleep(float(delay))
        return ok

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
        _ = human_like
        if not self.connected():
            return False
        btn = "right" if button == "right" else ("middle" if button == "middle" else "left")
        n = max(2, int(steps or 10))
        step_delay = max(0.0, float(duration_ms) / 1000.0 / n)
        if not self.send_input({"op": "mouse_move", "x": int(round(x1)), "y": int(round(y1))}):
            return False
        if not self.send_input({"op": "mouse_down", "button": btn, "x": int(round(x1)), "y": int(round(y1))}):
            return False
        ok = True
        try:
            for i in range(1, n + 1):
                t = i / n
                cx = int(round(x1 + (x2 - x1) * t))
                cy = int(round(y1 + (y2 - y1) * t))
                if not self.send_input({"op": "mouse_move", "x": cx, "y": cy}):
                    ok = False
                if step_delay > 0:
                    time.sleep(step_delay)
        finally:
            if not self.send_input({"op": "mouse_up", "button": btn, "x": int(round(x2)), "y": int(round(y2))}):
                ok = False
        return ok

    def remote_wheel(self, x: float = -1, y: float = -1, delta_y: float = 0, delta_x: float = 0) -> bool:
        _ = delta_x
        # Browser/DOM delta_y < 0 scrolls UP; Win32/WeLink WHEEL_DELTA > 0 (+120) scrolls UP.
        dy = float(delta_y or 0.0)
        if dy == 0.0:
            return True
        step_delta = SCROLL_TICK_DELTA_PX if dy < 0 else -SCROLL_TICK_DELTA_PX
        ticks = max(1, min(SCROLL_MAX_TICKS, int(round(abs(dy) / float(SCROLL_TICK_DELTA_PX)))))
        ix = int(round(x)) if x >= 0 else self.width // 2
        iy = int(round(y)) if y >= 0 else self.height // 2
        return self.send_input(
            {
                "op": "mouse_wheel",
                "delta": step_delta,
                "ticks": ticks,
                "x": ix,
                "y": iy,
            }
        )

    def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
        act = str(action or "press").strip().lower()
        k = str(key)
        if act == "down":
            return self.send_input({"op": "key_down", "key": k})
        if act == "up":
            return self.send_input({"op": "key_up", "key": k})
        return self.send_input({"op": "key_press", "key": k, "hold_ms": max(1, int(delay_ms))})

    def remote_type_text(self, text: str, delay_ms: int = 20) -> bool:
        ok = True
        for ch in str(text or ""):
            if not self.send_input({"op": "key_press", "key": ch, "hold_ms": max(1, int(delay_ms))}):
                ok = False
        return ok


class NativeStreamInteraction(_OkBrowserInteraction):
    """Drop-in replacement for ``NteBrowserInteraction`` targeting ``NativeStreamCaptureMethod``."""

    def __init__(self, capture: NativeStreamCaptureMethod):
        super().__init__(capture)
        self.cursor_position = None
        self._operating = False
        self._input_lock = threading.RLock()
        self.activated = True
        self._pressed_keys: dict[str, int] = {}
        self._mouse_button_down = False
        self._last_pointer_pos: tuple[int, int] | None = None
        # Canonical key names matching cgm-webrtc's internal/input/vk.go table
        self.key_map = {
            "escape": "escape",
            "esc": "escape",
            "return": "enter",
            "enter": "enter",
            "space": "space",
            "backspace": "backspace",
            "tab": "tab",
            "left": "left",
            "arrowleft": "left",
            "right": "right",
            "arrowright": "right",
            "up": "up",
            "arrowup": "up",
            "down": "down",
            "arrowdown": "down",
            "shift": "lshift",
            "lshift": "lshift",
            "shift_l": "lshift",
            "shiftleft": "lshift",
            "rshift": "rshift",
            "shift_r": "rshift",
            "shiftright": "rshift",
            "ctrl": "lctrl",
            "control": "lctrl",
            "lctrl": "lctrl",
            "lcontrol": "lctrl",
            "ctrl_l": "lctrl",
            "controlleft": "lctrl",
            "rctrl": "rctrl",
            "rcontrol": "rctrl",
            "ctrl_r": "rctrl",
            "controlright": "rctrl",
            "alt": "lalt",
            "lalt": "lalt",
            "alt_l": "lalt",
            "altleft": "lalt",
            "ralt": "ralt",
            "alt_r": "ralt",
            "alt_gr": "ralt",
            "altright": "ralt",
            "backquote": "backquote",
            "`": "backquote",
            "~": "backquote",
            **{f"f{i}": f"f{i}" for i in range(1, 13)},
        }

    def _map_key(self, key: Any) -> str:
        key_str = str(key).strip().lower()
        if key_str in self.key_map:
            return self.key_map[key_str]
        if len(key_str) == 1:
            return key_str
        return key_str

    def activate(self, hwnd: Any = None) -> None:
        _ = hwnd
        self.activated = True

    def try_activate(self, force: bool = False) -> None:
        _ = force
        self.activated = True

    def block_input(self) -> None:
        pass

    def unblock_input(self) -> None:
        pass

    def on_destroy(self) -> None:
        pass

    def post(self, message: Any, wParam: Any = 0, lParam: Any = 0, hwnd: Any = None) -> bool:
        _ = (message, wParam, lParam, hwnd)
        return True

    def operate(self, fun: Callable[[], Any], block: bool = False, restore_cursor: bool = True) -> Any:
        _ = (block, restore_cursor)
        with self._input_lock:
            was_operating = self._operating
            self._operating = True
            try:
                return fun()
            finally:
                self._operating = was_operating

    def _normalize_key(self, key: Any) -> str:
        k = str(key).lower()
        return "esc" if k in ("esc", "escape") else k

    def _resolve_xy(self, x: int, y: int) -> tuple[int, int]:
        if x != -1 and y != -1:
            pos = (int(round(x)), int(round(y)))
            self._last_pointer_pos = pos
            return pos
        if self._last_pointer_pos is not None:
            return self._last_pointer_pos
        vw = int(getattr(self.capture, "width", 1920) or 1920)
        vh = int(getattr(self.capture, "height", 1080) or 1080)
        pos = (max(1, vw // 2), max(1, vh // 2))
        self._last_pointer_pos = pos
        return pos

    def _send(self, payload: dict[str, Any]) -> bool:
        cap = self.capture
        if cap is None:
            return False
        begin_fn = getattr(cap, "begin_input_action", None)
        end_fn = getattr(cap, "end_input_action", None)
        if callable(begin_fn):
            begin_fn()
        try:
            return bool(cap.send_input(payload))
        finally:
            if callable(end_fn):
                end_fn()

    def send_key(self, key: Any, down_time: float = 0.02) -> None:
        mapped_key = self._map_key(key)
        hold_ms = max(int(round(MIN_KEY_HOLD_SEC * 1000)), int(round(float(down_time or 0.0) * 1000)))
        self._send({"op": "key_press", "key": mapped_key, "hold_ms": hold_ms})

    def send_key_down(self, key: Any, activate: bool = True) -> bool:
        _ = activate
        mapped_key = self._map_key(key)
        ok = self._send({"op": "key_down", "key": mapped_key})
        norm = self._normalize_key(key)
        self._pressed_keys[norm] = self._pressed_keys.get(norm, 0) + 1
        return ok

    def send_key_up(self, key: Any) -> None:
        norm = self._normalize_key(key)
        if norm in self._pressed_keys:
            self._pressed_keys[norm] -= 1
            if self._pressed_keys[norm] <= 0:
                del self._pressed_keys[norm]
        mapped_key = self._map_key(key)
        self._send({"op": "key_up", "key": mapped_key})

    def release_and_press(
        self,
        release_key: Any,
        press_key: Any,
        press_delay: float = MIN_KEY_HOLD_SEC,
    ) -> None:
        hold_ms = max(int(round(MIN_KEY_HOLD_SEC * 1000)), int(round(float(press_delay or 0.0) * 1000)))
        mapped_press = self._map_key(press_key)
        if release_key is not None and str(release_key):
            norm = self._normalize_key(release_key)
            if norm in self._pressed_keys:
                self._pressed_keys[norm] -= 1
                if self._pressed_keys[norm] <= 0:
                    del self._pressed_keys[norm]
            mapped_release = self._map_key(release_key)
            self._send(
                {
                    "op": "release_and_press",
                    "release_key": mapped_release,
                    "press_key": mapped_press,
                    "hold_ms": hold_ms,
                }
            )
        else:
            self._send({"op": "key_press", "key": mapped_press, "hold_ms": hold_ms})

    def move(self, x: int, y: int) -> None:
        fx, fy = self._resolve_xy(x, y)
        self._send({"op": "mouse_move", "x": fx, "y": fy})

    def scroll(self, x: int, y: int, scroll_amount: int) -> None:
        raw_amount = int(scroll_amount)
        ticks = min(abs(raw_amount), SCROLL_MAX_TICKS)
        if ticks <= 0:
            return
        # Win32/WeLink WHEEL_DELTA convention: +120 = scroll UP (scroll_amount > 0), -120 = scroll DOWN (< 0).
        step_delta = SCROLL_TICK_DELTA_PX if raw_amount > 0 else -SCROLL_TICK_DELTA_PX
        fx, fy = self._resolve_xy(x, y)
        self._send(
            {
                "op": "mouse_wheel",
                "delta": step_delta,
                "ticks": ticks,
                "x": fx,
                "y": fy,
            }
        )

    def _compute_pre_move(self, fx: int, fy: int) -> tuple[int, int]:
        dx = -1 if fx > 0 else 1
        dy = -1 if fy > 0 else 1
        vw = int(getattr(self.capture, "width", 1920) or 1920)
        vh = int(getattr(self.capture, "height", 1080) or 1080)
        pre_x = max(0, min(max(0, vw - 1), fx + dx))
        pre_y = max(0, min(max(0, vh - 1), fy + dy))
        return pre_x, pre_y

    def mouse_down(self, x: int = -1, y: int = -1, name: Any = None, key: str = "left") -> None:
        _ = name
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")
        prev = self._last_pointer_pos
        fx, fy = self._resolve_xy(x, y)
        if x != -1 and y != -1 and (prev is None or prev == (fx, fy)):
            pre_x, pre_y = self._compute_pre_move(fx, fy)
            self._send({"op": "mouse_move", "x": pre_x, "y": pre_y})
        self._send({"op": "mouse_down", "button": button, "x": fx, "y": fy})
        self._mouse_button_down = True

    def mouse_up(self, name: Any = None, key: str = "left") -> None:
        if name in ("left", "right", "middle") and key == "left":
            key = str(name)
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")
        fx, fy = self._resolve_xy(-1, -1)
        self._send({"op": "mouse_up", "button": button, "x": fx, "y": fy})
        self._mouse_button_down = False

    def click(
        self,
        x: int = -1,
        y: int = -1,
        move_back: bool = False,
        name: Any = None,
        down_time: float = 0.01,
        move: bool = True,
        key: str = "left",
    ) -> None:
        _ = (move_back, name, move)
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")
        hold_ms = max(int(round(MIN_CLICK_HOLD_SEC * 1000)), int(round(float(down_time or 0.0) * 1000)))
        prev = self._last_pointer_pos
        if x == -1 and y == -1 and button == "middle":
            vw = int(getattr(self.capture, "width", 1920) or 1920)
            vh = int(getattr(self.capture, "height", 1080) or 1080)
            fx, fy = vw // 2, vh // 2
        else:
            fx, fy = self._resolve_xy(x, y)
        if x != -1 and y != -1 and (prev is None or prev == (fx, fy)):
            pre_x, pre_y = self._compute_pre_move(fx, fy)
            self._send({"op": "mouse_move", "x": pre_x, "y": pre_y})
        self._send(
            {
                "op": "mouse_click",
                "button": button,
                "x": fx,
                "y": fy,
                "hold_ms": hold_ms,
            }
        )

    def move_mouse_relative(self, dx: int, dy: int, *, steps: int = 5, delay: float = 0.005) -> bool:
        cap = self.capture
        if cap is not None and hasattr(cap, "remote_mouse_delta"):
            return bool(cap.remote_mouse_delta(int(dx), int(dy), steps=steps, delay=delay))
        return False

    def smooth_drag(self, start: tuple[int, int], end: tuple[int, int], duration: float = 0.12) -> bool:
        cap = self.capture
        if cap is not None and hasattr(cap, "remote_drag"):
            ok = bool(
                cap.remote_drag(
                    start[0],
                    start[1],
                    end[0],
                    end[1],
                    duration_ms=max(30, int(duration * 1000)),
                    steps=max(4, int(duration * 60)),
                )
            )
            if ok:
                self._last_pointer_pos = (int(end[0]), int(end[1]))
            return ok
        time.sleep(max(0.0, duration))
        return False


class NativeStreamAudioCaptureSource(_BaseAudioCaptureSource):
    """AudioCaptureSource pulling ``CGMA`` 48kHz ``float32`` PCM from ``WS /api/sessions/{id}/audio``.

    Connects ONLY while the active ``NativeStreamCaptureMethod`` has audio forwarding enabled
    (e.g. when ``SoundCombatContext`` enters combat) and immediately closes the WebSocket when
    forwarding turns off so the sidecar stops decoding Opus audio when idle.
    """

    def __init__(
        self,
        capture_getter: Callable[[], Any] | None = None,
        *,
        queue_max: int = 4,
        process_name: str | None = None,
        hwnd: int | None = None,
        poll_interval: float = 0.12,
        recv_timeout: float = 0.15,
    ):
        super().__init__(queue_max=queue_max)
        self._capture_getter = capture_getter
        self._process_name = process_name
        self._hwnd = hwnd
        self._poll_interval = max(0.03, float(poll_interval))
        self._recv_timeout = max(0.05, float(recv_timeout))
        self._stats_lock = threading.Lock()
        self._chunks_received: int = 0
        self._samples_received: int = 0
        self._last_sample_rate: int = CAPTURE_SAMPLE_RATE
        self._ws_connections_opened: int = 0
        self._ws_connected: bool = False

    @property
    def name(self) -> str:
        return "native-webrtc"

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

    @property
    def ws_connections_opened(self) -> int:
        with self._stats_lock:
            return self._ws_connections_opened

    @property
    def ws_connected(self) -> bool:
        with self._stats_lock:
            return self._ws_connected

    def _get_active_native_capture(self) -> NativeStreamCaptureMethod | None:
        getter = self._capture_getter
        if not callable(getter):
            return None
        try:
            cap = getter()
        except Exception:
            return None
        if isinstance(cap, NativeStreamCaptureMethod):
            return cap
        return None

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _stream_audio_session(self, cap: NativeStreamCaptureMethod) -> None:
        ws_url = cap.get_audio_ws_url()
        if not ws_url:
            return
        from websockets.sync.client import connect as ws_connect

        headers = cap.get_auth_headers()
        try:
            with ws_connect(
                ws_url,
                additional_headers=headers or None,
                open_timeout=3.0,
                close_timeout=1.0,
                max_size=4 * 1024 * 1024,
            ) as ws:
                with self._stats_lock:
                    self._ws_connections_opened += 1
                    self._ws_connected = True
                logger.debug("Connected to native sidecar audio stream: %s", ws_url.split("?", 1)[0])

                while not self._stop.is_set():
                    cur = self._get_active_native_capture()
                    if cur is not cap or not cap.connected() or not cap.audio_forwarding or not cap.audio_capture_enabled:
                        break
                    try:
                        raw = ws.recv(timeout=self._recv_timeout)
                    except TimeoutError:
                        continue
                    if not isinstance(raw, (bytes, bytearray)):
                        continue
                    try:
                        samples, sr = parse_cgma_audio(bytes(raw))
                    except ValueError as exc:
                        logger.debug("Skipping malformed CGMA audio chunk: %s", exc)
                        continue
                    if samples.size == 0:
                        continue
                    pcm = resample_pcm_mono_float32(samples, src_rate=sr, target_rate=self.sample_rate)
                    if pcm.size == 0:
                        continue
                    with self._stats_lock:
                        self._chunks_received += 1
                        self._samples_received += int(pcm.size)
                        self._last_sample_rate = int(sr)
                    self._push(pcm)
                    cap.dispatch_audio_samples(pcm, self.sample_rate)
        except Exception as exc:
            if not self._stop.is_set():
                logger.debug("Native sidecar audio WS disconnected: %s", exc)
        finally:
            with self._stats_lock:
                self._ws_connected = False

    def _produce(self, push: Any) -> None:
        _ = push
        self._mark_ready()
        try:
            while not self._stop.is_set():
                cap = self._get_active_native_capture()
                if (
                    cap is not None
                    and cap.connected()
                    and cap.audio_capture_enabled
                    and cap.audio_forwarding
                ):
                    self._stream_audio_session(cap)
                    if not self._stop.is_set():
                        self._stop.wait(self._poll_interval)
                else:
                    self._stop.wait(self._poll_interval)
        finally:
            self._drain_queue()

    def stop(self) -> None:
        self._stop.set()
        super().stop()
        self._drain_queue()
