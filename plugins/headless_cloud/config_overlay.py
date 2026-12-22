"""Plugin settings store and zero-invasion config overlay for OK-NTE (ok-nte / 异环).

Reads upstream ``src.config.config`` without modifying ``src/config.py``, applies runtime
headless cloud gaming settings (https://yh.wanmei.com/cloud/, 1920x1080), and
persists plugin-specific settings in ``configs/headless_cloud.json``.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DEFAULT_CLOUD_URL = "https://yh.wanmei.com/cloud/"
DEFAULT_SETTINGS_PATH = Path("configs") / "headless_cloud.json"
DEFAULT_KEY_FILE = Path("configs") / ".headless_cloud.key"

DEFAULT_MAINTENANCE_KEYWORDS = [
    "云·异环服务器维护中",
    "异环服务器维护",
    "服务器维护",
    "服务器正在维护",
    "系统维护",
    "停服维护",
    "停服更新",
    "云游戏维护",
    "维护公告",
    "维护期间暂无法",
    "维护期间无法登录",
    "服务维护升级中",
    "正在进行维护",
    "暂不可用",
    "server under maintenance",
    "under maintenance",
]

DEFAULT_PLUGIN_SETTINGS: dict[str, Any] = {
    "cloud": {
        "url": "",  # empty -> DEFAULT_CLOUD_URL
        "transport_mode": "browser",  # browser | native
        "native_sidecar_url": "",
        "native_sidecar_token": "",
        "headless": True,
        "mute_audio": True,
        "audio_capture": True,
        "resolution": [1920, 1080],
        "executable_path": "",
        "channels": ["msedge", "chrome", "chromium"],
        "capture": "webrtc",
        "fake_pointer_lock": True,
        "account_tag": "default",
        "profile_root": "cache/playwright_headless",
        "cdp_url": "",
        "login_cdp_url": "",
        "navigation_timeout": 120,
        "queue_timeout": 3600,
        "isolate_task_worker": True,
        "extra_args": [],
    },
    "maintenance": {
        "enabled": True,
        "auto_exit": True,
        "confirm_checks": 2,
        "confirm_interval": 2.0,
        "keywords": list(DEFAULT_MAINTENANCE_KEYWORDS),
        "save_screenshot": True,
    },
    "notify": {
        "enabled": True,
        "type": "webhook",  # webhook | feishu | dingtalk | wecom | bark | pushplus | serverchan | telegram
        "webhook_url": "",
        "headers": {},
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "cooldown_seconds": 300,
        "on_maintenance": True,
        "on_login_required": True,
        "on_task_finish": False,
        "on_task_error": True,
    },
    "llm_vision": {
        "enabled": False,
        "base_url": "",
        "api_key": "",
        "model": "",
        "timeout": 30.0,
        "max_side": 1280,
        "jpeg_quality": 85,
        "proxy_url": "",
        "response_format": {"type": "json_object"},
        "fallback_enabled": False,
        "min_confidence": 0.7,
        "cooldown_seconds": 5.0,
        "max_calls_per_task": 15,
        "save_debug_images": False,
    },
    "scheduler": {
        "enabled": False,
        "daily_time": "04:30",
        "tasks": ["DailyRoutineTask"],
        "exit_browser_after": True,
    },
    "server": {
        "host": "0.0.0.0",
        "port": 5077,
    },
}

_SECRET_PREFIX = "enc:v1:"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def _parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def normalize_transport_mode(val: Any) -> str:
    return "native" if str(val or "").strip().lower() == "native" else "browser"


def _get_cipher(key_path: Path = DEFAULT_KEY_FILE):
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        return None
    if key_path.is_file():
        key = key_path.read_bytes().strip()
    else:
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        try:
            key_path.write_bytes(key)
            os.chmod(key_path, 0o600)
        except OSError:
            pass
    try:
        return Fernet(key)
    except Exception:
        return None


def encrypt_secret(value: str, key_path: Path = DEFAULT_KEY_FILE) -> str:
    """Encrypt secret string for disk persistence; falls back to obfuscated base64 if cryptography is absent."""
    if not value:
        return ""
    if value.startswith(_SECRET_PREFIX):
        return value
    cipher = _get_cipher(key_path)
    if cipher is not None:
        token = cipher.encrypt(value.encode("utf-8")).decode("ascii")
        return _SECRET_PREFIX + token
    salt = hashlib.sha256(str(key_path).encode("utf-8")).digest()
    raw = value.encode("utf-8")
    masked = bytes(b ^ salt[i % len(salt)] for i, b in enumerate(raw))
    return "obf:v1:" + base64.urlsafe_b64encode(masked).decode("ascii")


def decrypt_secret(stored: str, key_path: Path = DEFAULT_KEY_FILE) -> str:
    """Decrypt a stored secret; plaintext values are returned as-is."""
    if not stored:
        return ""
    if stored.startswith(_SECRET_PREFIX):
        cipher = _get_cipher(key_path)
        if cipher is None:
            return ""
        try:
            return cipher.decrypt(stored[len(_SECRET_PREFIX):].encode("ascii")).decode("utf-8")
        except Exception:
            return ""
    if stored.startswith("obf:v1:"):
        try:
            salt = hashlib.sha256(str(key_path).encode("utf-8")).digest()
            raw = base64.urlsafe_b64decode(stored[len("obf:v1:"):].encode("ascii"))
            return bytes(b ^ salt[i % len(salt)] for i, b in enumerate(raw)).decode("utf-8")
        except Exception:
            return ""
    return stored


def mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "****"
    return secret[:3] + "****" + secret[-4:]


class PluginSettingsStore:
    """Manages plugin settings persisted in configs/headless_cloud.json + OKNTE_* env overrides.

    Orchestration environment overrides (CDP URL, host/port, profile root, browser path,
    isolate_task_worker, access token) are applied strictly as in-memory runtime overlays
    and are NEVER persisted back to disk on ``save()``.
    """

    def __init__(self, path: str | Path = DEFAULT_SETTINGS_PATH, key_path: str | Path | None = None):
        self.path = Path(path)
        self.key_path = Path(key_path) if key_path else self.path.parent / ".headless_cloud.key"
        self._disk_data: dict[str, Any] = copy.deepcopy(DEFAULT_PLUGIN_SETTINGS)
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_PLUGIN_SETTINGS)
        self.load()

    def load(self) -> dict[str, Any]:
        loaded: dict[str, Any] = {}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                loaded = {}
        merged = _deep_merge(DEFAULT_PLUGIN_SETTINGS, loaded if isinstance(loaded, dict) else {})
        llm_key = merged["llm_vision"].get("api_key", "")
        merged["llm_vision"]["api_key"] = decrypt_secret(llm_key, self.key_path)
        tg_tok = merged["notify"].get("telegram_bot_token", "")
        merged["notify"]["telegram_bot_token"] = decrypt_secret(tg_tok, self.key_path)
        sidecar_tok = merged["cloud"].get("native_sidecar_token", "")
        merged["cloud"]["native_sidecar_token"] = decrypt_secret(sidecar_tok, self.key_path)
        merged["cloud"]["transport_mode"] = normalize_transport_mode(merged["cloud"].get("transport_mode"))
        self._disk_data = copy.deepcopy(merged)
        effective = copy.deepcopy(self._disk_data)
        self._apply_env_overrides(effective)
        self._data = effective
        return self._data

    @staticmethod
    def _orchestration_env_keys() -> set[tuple[str, str]]:
        """Return (section, key) pairs currently controlled by orchestration env vars."""
        env = os.environ
        locked: set[tuple[str, str]] = set()
        if "OKNTE_CDP_URL" in env or "CGM_BROWSER_CDP_URL" in env:
            locked.add(("cloud", "cdp_url"))
        if "OKNTE_LOGIN_CDP_URL" in env or "CGM_LOGIN_BROWSER_CDP_URL" in env:
            locked.add(("cloud", "login_cdp_url"))
        if "OKNTE_TRANSPORT_MODE" in env or "CGM_TRANSPORT_MODE" in env:
            locked.add(("cloud", "transport_mode"))
        if "OKNTE_NATIVE_SIDECAR_URL" in env or "CGM_NATIVE_SIDECAR_URL" in env:
            locked.add(("cloud", "native_sidecar_url"))
        if "OKNTE_NATIVE_SIDECAR_TOKEN" in env or "CGM_NATIVE_SIDECAR_TOKEN" in env:
            locked.add(("cloud", "native_sidecar_token"))
        if "OKNTE_ISOLATE_TASK_WORKER" in env:
            locked.add(("cloud", "isolate_task_worker"))
        if env.get("OKNTE_PROFILE_ROOT"):
            locked.add(("cloud", "profile_root"))
        if "OKNTE_BROWSER_PATH" in env:
            locked.add(("cloud", "executable_path"))
        if env.get("OKNTE_HOST"):
            locked.add(("server", "host"))
        if env.get("OKNTE_PORT"):
            locked.add(("server", "port"))
        return locked

    @staticmethod
    def _apply_env_overrides(data: dict[str, Any]) -> None:
        env = os.environ
        if env.get("OKNTE_CLOUD_URL"):
            data["cloud"]["url"] = env["OKNTE_CLOUD_URL"].strip()
        if env.get("OKNTE_HEADLESS") is not None:
            data["cloud"]["headless"] = _parse_bool(env["OKNTE_HEADLESS"])
        if env.get("OKNTE_MUTE_AUDIO") is not None:
            data["cloud"]["mute_audio"] = _parse_bool(env["OKNTE_MUTE_AUDIO"])
        if env.get("OKNTE_AUDIO_CAPTURE") is not None:
            data["cloud"]["audio_capture"] = _parse_bool(env["OKNTE_AUDIO_CAPTURE"])
        if "OKNTE_BROWSER_PATH" in env:
            data["cloud"]["executable_path"] = env["OKNTE_BROWSER_PATH"].strip()
        if "OKNTE_CDP_URL" in env or "CGM_BROWSER_CDP_URL" in env:
            raw_cdp = env.get("OKNTE_CDP_URL")
            if raw_cdp is None:
                raw_cdp = env.get("CGM_BROWSER_CDP_URL")
            data["cloud"]["cdp_url"] = (raw_cdp or "").strip()
        if "OKNTE_LOGIN_CDP_URL" in env or "CGM_LOGIN_BROWSER_CDP_URL" in env:
            raw_login_cdp = env.get("OKNTE_LOGIN_CDP_URL")
            if raw_login_cdp is None:
                raw_login_cdp = env.get("CGM_LOGIN_BROWSER_CDP_URL")
            data["cloud"]["login_cdp_url"] = (raw_login_cdp or "").strip()
        if "OKNTE_TRANSPORT_MODE" in env or "CGM_TRANSPORT_MODE" in env:
            raw_mode = env.get("OKNTE_TRANSPORT_MODE")
            if raw_mode is None or not raw_mode.strip():
                raw_mode = env.get("CGM_TRANSPORT_MODE")
            data["cloud"]["transport_mode"] = normalize_transport_mode(raw_mode)
        if "OKNTE_NATIVE_SIDECAR_URL" in env or "CGM_NATIVE_SIDECAR_URL" in env:
            raw_sidecar_url = env.get("OKNTE_NATIVE_SIDECAR_URL")
            if raw_sidecar_url is None:
                raw_sidecar_url = env.get("CGM_NATIVE_SIDECAR_URL")
            data["cloud"]["native_sidecar_url"] = (raw_sidecar_url or "").strip()
        if "OKNTE_NATIVE_SIDECAR_TOKEN" in env or "CGM_NATIVE_SIDECAR_TOKEN" in env:
            raw_sidecar_tok = env.get("OKNTE_NATIVE_SIDECAR_TOKEN")
            if raw_sidecar_tok is None:
                raw_sidecar_tok = env.get("CGM_NATIVE_SIDECAR_TOKEN")
            data["cloud"]["native_sidecar_token"] = (raw_sidecar_tok or "").strip()
        if env.get("OKNTE_PROFILE_ROOT"):
            data["cloud"]["profile_root"] = env["OKNTE_PROFILE_ROOT"].strip()
        if env.get("OKNTE_ACCOUNT_TAG"):
            data["cloud"]["account_tag"] = env["OKNTE_ACCOUNT_TAG"].strip()
        if env.get("OKNTE_ISOLATE_TASK_WORKER") is not None:
            data["cloud"]["isolate_task_worker"] = _parse_bool(env["OKNTE_ISOLATE_TASK_WORKER"])
        if env.get("OKNTE_NOTIFY_WEBHOOK"):
            data["notify"]["webhook_url"] = env["OKNTE_NOTIFY_WEBHOOK"].strip()
            data["notify"]["enabled"] = True
        if env.get("OKNTE_NOTIFY_TYPE"):
            data["notify"]["type"] = env["OKNTE_NOTIFY_TYPE"].strip().lower()
        if env.get("OKNTE_TELEGRAM_BOT_TOKEN"):
            data["notify"]["telegram_bot_token"] = env["OKNTE_TELEGRAM_BOT_TOKEN"].strip()
        if env.get("OKNTE_TELEGRAM_CHAT_ID"):
            data["notify"]["telegram_chat_id"] = env["OKNTE_TELEGRAM_CHAT_ID"].strip()
        if env.get("OKNTE_LLM_VISION_ENABLED") is not None:
            data["llm_vision"]["enabled"] = _parse_bool(env["OKNTE_LLM_VISION_ENABLED"])
        if env.get("OKNTE_LLM_BASE_URL"):
            data["llm_vision"]["base_url"] = env["OKNTE_LLM_BASE_URL"].strip()
        if env.get("OKNTE_LLM_API_KEY"):
            data["llm_vision"]["api_key"] = env["OKNTE_LLM_API_KEY"].strip()
        if env.get("OKNTE_LLM_MODEL"):
            data["llm_vision"]["model"] = env["OKNTE_LLM_MODEL"].strip()
        if env.get("OKNTE_LLM_PROXY_URL"):
            data["llm_vision"]["proxy_url"] = env["OKNTE_LLM_PROXY_URL"].strip()
        if env.get("OKNTE_LLM_FALLBACK_ENABLED") is not None:
            data["llm_vision"]["fallback_enabled"] = _parse_bool(env["OKNTE_LLM_FALLBACK_ENABLED"])
        if env.get("OKNTE_HOST"):
            data["server"]["host"] = env["OKNTE_HOST"].strip()
        if env.get("OKNTE_PORT"):
            try:
                data["server"]["port"] = int(env["OKNTE_PORT"])
            except ValueError:
                pass
        if env.get("OKNTE_DAILY_TIME"):
            data["scheduler"]["daily_time"] = env["OKNTE_DAILY_TIME"].strip()
            data["scheduler"]["enabled"] = True

    def get(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def get_public(self) -> dict[str, Any]:
        """Return settings with sensitive keys masked for safe HTTP API display."""
        public = self.get()
        api_key = public["llm_vision"].get("api_key", "")
        public["llm_vision"]["api_key_set"] = bool(api_key)
        public["llm_vision"]["api_key"] = mask_secret(api_key)
        tg_tok = public["notify"].get("telegram_bot_token", "")
        public["notify"]["telegram_bot_token_set"] = bool(tg_tok)
        public["notify"]["telegram_bot_token"] = mask_secret(tg_tok)
        sidecar_tok = public["cloud"].get("native_sidecar_token", "")
        public["cloud"]["native_sidecar_token_set"] = bool(sidecar_tok)
        public["cloud"]["native_sidecar_token"] = mask_secret(sidecar_tok)
        return public

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Merge partial updates and persist with secrets encrypted (excluding env overlays)."""
        cleaned = copy.deepcopy(patch)
        if isinstance(cleaned.get("llm_vision"), dict):
            incoming_key = cleaned["llm_vision"].get("api_key")
            if isinstance(incoming_key, str) and "****" in incoming_key:
                cleaned["llm_vision"].pop("api_key", None)
            cleaned["llm_vision"].pop("api_key_set", None)
        if isinstance(cleaned.get("notify"), dict):
            incoming_tg = cleaned["notify"].get("telegram_bot_token")
            if isinstance(incoming_tg, str) and "****" in incoming_tg:
                cleaned["notify"].pop("telegram_bot_token", None)
            cleaned["notify"].pop("telegram_bot_token_set", None)
        if isinstance(cleaned.get("cloud"), dict):
            incoming_sc = cleaned["cloud"].get("native_sidecar_token")
            if isinstance(incoming_sc, str) and "****" in incoming_sc:
                cleaned["cloud"].pop("native_sidecar_token", None)
            cleaned["cloud"].pop("native_sidecar_token_set", None)
            if "transport_mode" in cleaned["cloud"]:
                cleaned["cloud"]["transport_mode"] = normalize_transport_mode(
                    cleaned["cloud"].get("transport_mode")
                )

        # Strip orchestration env-controlled keys before persisting to disk
        disk_patch = copy.deepcopy(cleaned)
        for sec, key in self._orchestration_env_keys():
            if isinstance(disk_patch.get(sec), dict):
                disk_patch[sec].pop(key, None)

        self._disk_data = _deep_merge(self._disk_data, disk_patch)
        self._data = _deep_merge(self._data, cleaned)
        self._apply_orchestration_env_overrides(self._data)
        self.save()
        return self.get_public()

    @staticmethod
    def _apply_orchestration_env_overrides(data: dict[str, Any]) -> None:
        env = os.environ
        if "OKNTE_BROWSER_PATH" in env:
            data["cloud"]["executable_path"] = env["OKNTE_BROWSER_PATH"].strip()
        if "OKNTE_CDP_URL" in env or "CGM_BROWSER_CDP_URL" in env:
            raw_cdp = env.get("OKNTE_CDP_URL")
            if raw_cdp is None:
                raw_cdp = env.get("CGM_BROWSER_CDP_URL")
            data["cloud"]["cdp_url"] = (raw_cdp or "").strip()
        if "OKNTE_LOGIN_CDP_URL" in env or "CGM_LOGIN_BROWSER_CDP_URL" in env:
            raw_login_cdp = env.get("OKNTE_LOGIN_CDP_URL")
            if raw_login_cdp is None:
                raw_login_cdp = env.get("CGM_LOGIN_BROWSER_CDP_URL")
            data["cloud"]["login_cdp_url"] = (raw_login_cdp or "").strip()
        if "OKNTE_TRANSPORT_MODE" in env or "CGM_TRANSPORT_MODE" in env:
            raw_mode = env.get("OKNTE_TRANSPORT_MODE")
            if raw_mode is None or not raw_mode.strip():
                raw_mode = env.get("CGM_TRANSPORT_MODE")
            data["cloud"]["transport_mode"] = normalize_transport_mode(raw_mode)
        if "OKNTE_NATIVE_SIDECAR_URL" in env or "CGM_NATIVE_SIDECAR_URL" in env:
            raw_sidecar_url = env.get("OKNTE_NATIVE_SIDECAR_URL")
            if raw_sidecar_url is None:
                raw_sidecar_url = env.get("CGM_NATIVE_SIDECAR_URL")
            data["cloud"]["native_sidecar_url"] = (raw_sidecar_url or "").strip()
        if "OKNTE_NATIVE_SIDECAR_TOKEN" in env or "CGM_NATIVE_SIDECAR_TOKEN" in env:
            raw_sidecar_tok = env.get("OKNTE_NATIVE_SIDECAR_TOKEN")
            if raw_sidecar_tok is None:
                raw_sidecar_tok = env.get("CGM_NATIVE_SIDECAR_TOKEN")
            data["cloud"]["native_sidecar_token"] = (raw_sidecar_tok or "").strip()
        if env.get("OKNTE_PROFILE_ROOT"):
            data["cloud"]["profile_root"] = env["OKNTE_PROFILE_ROOT"].strip()
        if env.get("OKNTE_ISOLATE_TASK_WORKER") is not None:
            data["cloud"]["isolate_task_worker"] = _parse_bool(env["OKNTE_ISOLATE_TASK_WORKER"])
        if env.get("OKNTE_HOST"):
            data["server"]["host"] = env["OKNTE_HOST"].strip()
        if env.get("OKNTE_PORT"):
            try:
                data["server"]["port"] = int(env["OKNTE_PORT"])
            except ValueError:
                pass

    def save(self) -> None:
        to_write = copy.deepcopy(self._disk_data)
        to_write["llm_vision"]["api_key"] = encrypt_secret(
            to_write["llm_vision"].get("api_key", ""), self.key_path
        )
        to_write["notify"]["telegram_bot_token"] = encrypt_secret(
            to_write["notify"].get("telegram_bot_token", ""), self.key_path
        )
        to_write["cloud"]["native_sidecar_token"] = encrypt_secret(
            to_write["cloud"].get("native_sidecar_token", ""), self.key_path
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(to_write, ensure_ascii=False, indent=2), encoding="utf-8")


def _safe_deepcopy(value: Any, _memo: dict[int, Any] | None = None) -> Any:
    """Deep-copy nested config dicts/lists while safely preserving unpicklable leaves (locks/callables)."""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    if _memo is None:
        _memo = {}
    obj_id = id(value)
    if obj_id in _memo:
        return _memo[obj_id]
    if isinstance(value, Mapping):
        out: dict[Any, Any] = {}
        _memo[obj_id] = out
        for k, v in value.items():
            out[k] = _safe_deepcopy(v, _memo)
        return out
    if isinstance(value, list):
        out_list: list[Any] = []
        _memo[obj_id] = out_list
        for item in value:
            out_list.append(_safe_deepcopy(item, _memo))
        return out_list
    if isinstance(value, tuple):
        return tuple(_safe_deepcopy(item, _memo) for item in value)
    if isinstance(value, set):
        return {_safe_deepcopy(item, _memo) for item in value}
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def build_headless_ok_config(
    base_config: dict[str, Any],
    plugin_settings: dict[str, Any],
) -> dict[str, Any]:
    """Create a headless runtime copy of upstream src/config.py without mutating the original."""
    cfg = _safe_deepcopy(base_config)
    cloud = plugin_settings.get("cloud", {})

    # Disable Qt GUI and desktop-only custom tabs so OK initializes HeadlessApp cleanly
    cfg.pop("gui", None)
    cfg.pop("custom_tabs", None)
    cfg["use_gui"] = False

    # Headless cloud runtime always targets the cloud browser device
    cfg.pop("windows", None)

    if sys.platform != "win32":
        ocr_cfg = cfg.get("ocr")
        if isinstance(ocr_cfg, dict):
            # ok-nte uses nested {"default": {"lib": "onnxocr", "params": {...}}}
            targets = [ocr_cfg]
            if isinstance(ocr_cfg.get("default"), dict):
                targets.append(ocr_cfg["default"])
            for target in targets:
                if isinstance(target.get("params"), dict):
                    target["params"]["use_npu"] = False
                    if os.environ.get("OKNTE_USE_OPENVINO") is not None:
                        target["params"]["use_openvino"] = _parse_bool(os.environ["OKNTE_USE_OPENVINO"])

    browser_cfg = dict(cfg.get("browser") or {})
    if cloud.get("url"):
        browser_cfg["url"] = cloud["url"]
    elif not browser_cfg.get("url"):
        browser_cfg["url"] = DEFAULT_CLOUD_URL

    res = cloud.get("resolution") or browser_cfg.get("resolution") or (1920, 1080)
    # Enforce >= 1920x1080 as required by ok-nte's supported_resolution.min_size
    w, h = int(res[0]), int(res[1])
    if w < 1920 or h < 1080:
        w, h = 1920, 1080
    browser_cfg["resolution"] = (w, h)
    browser_cfg["headless"] = bool(cloud.get("headless", True))
    browser_cfg["mute_audio"] = bool(cloud.get("mute_audio", True))
    browser_cfg["audio_capture"] = bool(cloud.get("audio_capture", True))
    browser_cfg["capture"] = cloud.get("capture") or browser_cfg.get("capture", "webrtc")
    browser_cfg["fake_pointer_lock"] = bool(cloud.get("fake_pointer_lock", True))
    browser_cfg["account_tag"] = cloud.get("account_tag") or "default"
    browser_cfg["profile_root"] = cloud.get("profile_root") or "cache/playwright_headless"
    browser_cfg["cdp_url"] = str(cloud.get("cdp_url") or "").strip()
    browser_cfg["transport_mode"] = normalize_transport_mode(cloud.get("transport_mode"))
    browser_cfg["native_sidecar_url"] = str(cloud.get("native_sidecar_url") or "").strip()
    browser_cfg["native_sidecar_token"] = str(cloud.get("native_sidecar_token") or "").strip()
    browser_cfg["navigation_timeout"] = int(cloud.get("navigation_timeout", 120))
    if cloud.get("executable_path"):
        browser_cfg["executable_path"] = cloud["executable_path"]
    if cloud.get("channels"):
        browser_cfg["channels"] = list(cloud["channels"])
    extra_args = list(browser_cfg.get("args") or [])
    for arg in cloud.get("extra_args") or []:
        if arg not in extra_args:
            extra_args.append(arg)
    browser_cfg["args"] = extra_args
    browser_cfg["nick"] = "云·异环 (Headless)"
    cfg["browser"] = browser_cfg
    cfg["headless_cloud_settings"] = copy.deepcopy(plugin_settings)
    return cfg
