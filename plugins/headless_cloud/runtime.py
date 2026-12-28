"""Unified lifecycle runtime for the OK-NTE (ok-nte) Headless Cloud Gaming plugin.

Coordinates:
- Win32 & headless Qt compatibility shim + zero-invasion runtime hooks
- Plugin settings, notifier, LLM vision client, browser capture, and WanmeiCloudManager
- Lazy initialization of ok-nte's OK/TaskExecutor runtime
- Isolated worker subprocess option (to reclaim 100% idle RAM after task completion)
- Maintenance detection -> auto-abort -> browser shutdown -> notification
- SRA/OKWW-compatible Operator methods & task/global config read/write
"""

from __future__ import annotations

import collections
import ctypes
import gc
import inspect
import json
import logging
import os
import platform
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    EXIT_ERROR,
    EXIT_LOGIN_REQUIRED,
    EXIT_MAINTENANCE,
    EXIT_NO_PLAYTIME,
    EXIT_OK,
    PLUGIN_VERSION,
    ServerMaintenanceError,
)
from plugins.headless_cloud.browser_interaction import NteBrowserInteraction
from plugins.headless_cloud.config_overlay import (
    DEFAULT_CLOUD_URL,
    PluginSettingsStore,
    build_headless_ok_config,
    normalize_transport_mode,
)
from plugins.headless_cloud.headless_browser import (
    HeadlessBrowserCaptureMethod,
    ensure_loopback_no_proxy,
    resolve_profile_dir,
    sanitize_account_tag,
)
from plugins.headless_cloud.hooks import (
    apply_user_data_dir_override,
    install_hooks,
    install_non_gui_upstream_patches,
    uninstall_hooks,
)
from plugins.headless_cloud.native_stream import (
    NativeStreamCaptureMethod,
    NativeStreamInteraction,
    WanmeiCloudHttpClient,
    check_sidecar_health,
)
from plugins.headless_cloud.wanmei_cloud import CLOUD_NO_PLAYTIME_MESSAGE, WanmeiCloudManager
from plugins.headless_cloud.llm_vision import LlmVision
from plugins.headless_cloud.notifier import CloudNotifier
from plugins.headless_cloud.task_catalog import TaskCatalog
from plugins.headless_cloud.win32_compat import install_win32_compat, release_posix_mutex

logger = logging.getLogger("headless_cloud.runtime")


class LogRingBufferHandler(logging.Handler):
    """Captures recent log lines in memory for HTTP /logs and SSE /logs/stream."""

    def __init__(self, maxlen: int = 500):
        super().__init__()
        self._lock = threading.Lock()
        self._entries: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._seq: int = 0
        self._subscribers: list[collections.deque[dict[str, Any]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "message": msg,
            }
            self._entries.append(entry)
            for q in list(self._subscribers):
                q.append(entry)

    def append_raw(self, message: str, *, level: str = "INFO", logger_name: str = "worker") -> None:
        clean = (message or "").rstrip("\r\n")
        if not clean:
            return
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "level": level,
                "logger": logger_name,
                "message": clean,
            }
            self._entries.append(entry)
            for q in list(self._subscribers):
                q.append(entry)

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._entries)[-max(1, int(limit)):]

    def subscribe(self) -> collections.deque[dict[str, Any]]:
        q: collections.deque[dict[str, Any]] = collections.deque(maxlen=200)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: collections.deque[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)


class HeadlessRuntime:
    """Central runtime facade consumed by both main_headless.py (CLI) and server.py (HTTP)."""

    def __init__(
        self,
        settings_path: str | Path | None = None,
        configs_dir: str | Path = "configs",
        logs_dir: str | Path = "logs",
    ):
        self.configs_dir = Path(configs_dir)
        self.logs_dir = Path(logs_dir)
        self.repo_root = Path(__file__).resolve().parents[2]
        apply_user_data_dir_override()
        effective_settings = Path(settings_path) if settings_path else (self.configs_dir / "headless_cloud.json")
        self.settings_store = PluginSettingsStore(path=effective_settings)
        self.notifier = CloudNotifier(self.settings_store.get().get("notify"))
        self.llm_vision = LlmVision.from_dict(
            self.settings_store.get().get("llm_vision") or {},
            debug_dir=self.logs_dir / "llm_vision",
        )
        self.catalog = TaskCatalog(repo_root=self.repo_root, configs_dir=self.configs_dir)

        self.exit_event = threading.Event()
        self._task_stop_event = threading.Event()
        self._task_lock = threading.Lock()
        self._task_thread: threading.Thread | None = None
        self._worker_generation: int = 0
        self._worker_proc: subprocess.Popen[str] | None = None
        self._worker_status_path: Path | None = None
        self._worker_preview_path: Path | None = None
        self._worker_cloud_status: dict[str, Any] | None = None
        self._ok_instance: Any = None
        self._browser_lock = threading.RLock()
        self._browser_capture: HeadlessBrowserCaptureMethod | NativeStreamCaptureMethod | None = None
        self._login_browser_capture: HeadlessBrowserCaptureMethod | None = None
        self._login_account_tag: str = ""
        self._active_transport_mode: str = "browser"
        self._native_http_client_factory: Any = None
        self._hooks_installed = False

        self.cloud = WanmeiCloudManager(
            capture_getter=lambda: self._browser_capture,
            settings_getter=self.settings_store.get,
            llm_vision_getter=lambda: self.llm_vision,
            logs_dir=self.logs_dir,
            sessions_dir=self.configs_dir / "cloud_sessions",
        )
        self._login_cloud = WanmeiCloudManager(
            capture_getter=lambda: self._login_browser_capture,
            settings_getter=self.settings_store.get,
            llm_vision_getter=lambda: self.llm_vision,
            logs_dir=self.logs_dir,
            sessions_dir=self.configs_dir / "cloud_sessions",
        )
        self._login_cloud.passport_store = self.cloud.passport_store

        self.task_status: dict[str, Any] = {
            "running": False,
            "run_id": None,
            "current_task": None,
            "current_task_name": None,
            "queue": [],
            "queue_names": [],
            "last_result": None,
            "last_exit_code": EXIT_OK,
            "last_error": "",
            "cloud_quota": None,
            "started_at": None,
            "finished_at": None,
        }

        self.log_buffer = LogRingBufferHandler(maxlen=600)
        self.log_buffer.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root_logger = logging.getLogger()
        if self.log_buffer not in root_logger.handlers:
            root_logger.addHandler(self.log_buffer)

    # ── Bootstrap & settings ──

    def bootstrap(self) -> dict[str, bool]:
        """Install Linux Win32/Qt shims (if needed) and zero-invasion runtime hooks."""
        install_win32_compat()
        if not self._hooks_installed:
            install_non_gui_upstream_patches()
            result = install_hooks(
                maintenance_checker=self.cloud.check_ingame_ocr_maintenance,
                on_maintenance=lambda err: self.handle_maintenance(
                    err,
                    account_tag=(self.settings_store.get().get("cloud") or {}).get("account_tag", "default"),
                ),
                llm_vision_getter=lambda: self.llm_vision,
                on_browser_created=self._bind_browser_capture,
                capture_getter=lambda: self._browser_capture,
                browser_exit_event=self.exit_event,
                logs_dir=self.logs_dir,
            )
            self._hooks_installed = True
            return result
        return {}

    def _bind_browser_capture(self, capture: HeadlessBrowserCaptureMethod) -> None:
        with self._browser_lock:
            old = self._browser_capture
            if old is not None and old is not capture:
                try:
                    old.close()
                except Exception as e:
                    logger.debug("Error closing replaced browser capture: %s", e)
            self._browser_capture = capture

    def get_settings_public(self) -> dict[str, Any]:
        return self.settings_store.get_public()

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        public = self.settings_store.update(patch)
        full = self.settings_store.get()
        self.notifier.update_config(full.get("notify") or {})
        self.llm_vision = LlmVision.from_dict(
            full.get("llm_vision") or {},
            debug_dir=self.logs_dir / "llm_vision",
        )
        logger.info("Updated headless cloud plugin settings.")
        return public

    # ── Browser & OK instance lifecycle ──

    def _is_worker_proc_alive(self) -> bool:
        proc = self._worker_proc
        return proc is not None and proc.poll() is None

    def has_dedicated_login_browser(self) -> bool:
        """Return True when a dedicated login CDP browser URL is configured distinct from task CDP."""
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        login_cdp = str(cloud_cfg.get("login_cdp_url") or "").strip()
        task_cdp = str(cloud_cfg.get("cdp_url") or "").strip()
        return bool(login_cdp and login_cdp != task_cdp)

    @property
    def login_cloud(self) -> WanmeiCloudManager:
        """Dedicated login cloud manager when ``login_cdp_url`` is configured, else shared ``self.cloud``."""
        return self._login_cloud if self.has_dedicated_login_browser() else self.cloud

    def get_login_capture(self) -> HeadlessBrowserCaptureMethod | None:
        return self._login_browser_capture if self.has_dedicated_login_browser() else self._browser_capture

    def _build_browser_cfg(
        self,
        cloud_cfg: dict[str, Any],
        *,
        account_tag: str,
        cdp_url: str,
        audio_capture: bool | None = None,
    ) -> dict[str, Any]:
        res = tuple(cloud_cfg.get("resolution") or (1920, 1080))
        if int(res[0]) < 1920 or int(res[1]) < 1080:
            res = (1920, 1080)
        enable_audio = (
            bool(cloud_cfg.get("audio_capture", True)) if audio_capture is None else bool(audio_capture)
        )
        return {
            "url": cloud_cfg.get("url") or DEFAULT_CLOUD_URL,
            "resolution": (int(res[0]), int(res[1])),
            "headless": bool(cloud_cfg.get("headless", True)),
            "mute_audio": bool(cloud_cfg.get("mute_audio", True)),
            "audio_capture": enable_audio,
            "capture": cloud_cfg.get("capture") or "webrtc",
            "fake_pointer_lock": bool(cloud_cfg.get("fake_pointer_lock", True)),
            "account_tag": account_tag,
            "profile_root": cloud_cfg.get("profile_root") or "cache/playwright_headless",
            "cdp_url": cdp_url,
            "executable_path": cloud_cfg.get("executable_path") or "",
            "channels": list(cloud_cfg.get("channels") or ["msedge", "chrome", "chromium"]),
            "args": list(cloud_cfg.get("extra_args") or []),
            "navigation_timeout": int(cloud_cfg.get("navigation_timeout", 60)),
        }

    def is_native_transport_mode(self) -> bool:
        """Return True when configured transport_mode is 'native'."""
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        return normalize_transport_mode(cloud_cfg.get("transport_mode")) == "native"

    def get_login_account_tag(self) -> str:
        """Return the account_tag bound to the active login session (native or browser)."""
        login_cap = self.get_login_capture()
        if login_cap is not None:
            cap_tag = getattr(login_cap, "account_tag", None)
            if cap_tag:
                return str(cap_tag)
        if self._login_account_tag:
            return self._login_account_tag
        return str((self.settings_store.get().get("cloud") or {}).get("account_tag") or "default")

    def ensure_login_browser_started(
        self,
        account_tag: str | None = None,
        *,
        persist_tag: bool = False,
    ) -> dict[str, Any]:
        """Start/attach the dedicated login browser on ``login_cdp_url`` without touching task browser."""
        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        if self.is_native_transport_mode():
            self.bootstrap()
            self._login_cloud.reset_maintenance()
            self._login_account_tag = effective_tag
            if account_tag and persist_tag:
                self.update_settings({"cloud": {"account_tag": effective_tag}})
            logger.info(
                "Native transport mode: skipping Chromium CDP for login session (account_tag=%s).",
                effective_tag,
            )
            return self.login_cloud.login_status(account_tag=effective_tag)

        if not self.has_dedicated_login_browser():
            return self.ensure_browser_started(account_tag=account_tag, persist_tag=persist_tag, purpose="task")

        self.bootstrap()
        self._login_cloud.reset_maintenance()
        if account_tag and persist_tag:
            self.update_settings({"cloud": {"account_tag": account_tag}})

        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        self._login_account_tag = effective_tag
        login_cdp_url = str(cloud_cfg.get("login_cdp_url") or "").strip()

        with self._browser_lock:
            if self._login_browser_capture is not None:
                if (
                    self._login_browser_capture.connected()
                    and getattr(self._login_browser_capture, "account_tag", None) == effective_tag
                    and str(getattr(self._login_browser_capture, "cdp_url", "") or "").strip() == login_cdp_url
                ):
                    need_start = False
                else:
                    if self._login_browser_capture.connected():
                        logger.info(
                            "Switching login browser profile: %s -> %s",
                            getattr(self._login_browser_capture, "account_tag", ""),
                            effective_tag,
                        )
                    self.stop_login_browser()
                    need_start = True
            else:
                need_start = True

            if need_start:
                browser_cfg = self._build_browser_cfg(
                    cloud_cfg,
                    account_tag=effective_tag,
                    cdp_url=login_cdp_url,
                    audio_capture=False,
                )
                cap = HeadlessBrowserCaptureMethod(browser_cfg, self.exit_event)
                try:
                    cap.start_browser()
                except BaseException:
                    try:
                        cap.close()
                    except Exception as close_err:
                        logger.debug("Error closing failed login browser capture: %s", close_err)
                    raise
                self._login_browser_capture = cap

        return self._login_cloud.inspect_state()

    def ensure_browser_started(
        self,
        account_tag: str | None = None,
        *,
        persist_tag: bool = True,
        purpose: str = "task",
    ) -> dict[str, Any]:
        if str(purpose or "task").strip().lower() == "login" and (
            self.is_native_transport_mode() or self.has_dedicated_login_browser()
        ):
            return self.ensure_login_browser_started(account_tag=account_tag, persist_tag=False)

        if self._is_worker_proc_alive():
            raise RuntimeError("任务正在隔离进程中运行，请等待任务完成或先停止任务再操作浏览器")
        self.bootstrap()
        self.cloud.reset_maintenance()
        if account_tag and persist_tag:
            self.update_settings({"cloud": {"account_tag": account_tag}})

        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        effective_cdp = str(cloud_cfg.get("cdp_url") or "").strip()

        with self._browser_lock:
            if self._browser_capture is not None:
                if (
                    self._browser_capture.connected()
                    and getattr(self._browser_capture, "account_tag", None) == effective_tag
                    and str(getattr(self._browser_capture, "cdp_url", "") or "").strip() == effective_cdp
                ):
                    need_start = False
                else:
                    if self._browser_capture.connected():
                        logger.info(
                            "Switching browser account profile: %s -> %s",
                            getattr(self._browser_capture, "account_tag", ""),
                            effective_tag,
                        )
                    # Close stale/disconnected or mismatched-account capture cleanly before re-creating
                    self.stop_browser(purpose="task")
                    need_start = True
            else:
                need_start = True

            if need_start:
                browser_cfg = self._build_browser_cfg(
                    cloud_cfg,
                    account_tag=effective_tag,
                    cdp_url=effective_cdp,
                )

                if self._ok_instance is not None:
                    dm = self._ok_instance.device_manager
                    if isinstance(getattr(dm, "browser_config", None), dict):
                        merged_args = list(dm.browser_config.get("args") or [])
                        for arg in browser_cfg["args"]:
                            if arg not in merged_args:
                                merged_args.append(arg)
                        dm.browser_config.update(browser_cfg)
                        dm.browser_config["args"] = merged_args
                    else:
                        dm.browser_config = dict(browser_cfg)
                    dm.update_browser_device()
                    dm.config["preferred"] = "browser"
                    dm.do_start(notify=False)
                    if isinstance(dm.capture_method, HeadlessBrowserCaptureMethod):
                        self._browser_capture = dm.capture_method
                else:
                    cap = HeadlessBrowserCaptureMethod(browser_cfg, self.exit_event)
                    try:
                        cap.start_browser()
                    except BaseException:
                        try:
                            cap.close()
                        except Exception as close_err:
                            logger.debug("Error closing failed browser capture: %s", close_err)
                        raise
                    self._browser_capture = cap

        return self.cloud.inspect_state()

    @staticmethod
    def _trim_process_memory() -> None:
        try:
            gc.collect()
        except Exception:
            pass
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.malloc_trim(0)
            except Exception:
                pass

    @staticmethod
    def _reset_ok_class_exit_event() -> Any:
        """Assign a brand-new unset ExitEvent to ``ok.OK.exit_event``.

        Upstream ``ok.OK.exit_event`` is a class attribute shared by every ``OK(...)``
        instance in the process. Calling ``ok_inst.quit()`` sets it permanently and
        retains old ``queues`` / ``to_stops`` / ``conditions`` bindings. Replacing it
        with a fresh ``ExitEvent()`` lets any still-exiting background threads from a
        previous run continue observing their own set event while giving the next
        in-process ``OK(...)`` instance a clean, unset event.
        """
        try:
            import ok as ok_mod
            from ok.util.handler import ExitEvent

            ok_cls = getattr(ok_mod, "OK", None)
            og_obj = getattr(ok_mod, "og", None)
            fresh = ExitEvent()
            if ok_cls is not None:
                ok_cls.exit_event = fresh
            if og_obj is not None and hasattr(og_obj, "exit_event"):
                og_obj.exit_event = None
            return fresh
        except Exception as e:
            logger.debug("Resetting OK.exit_event skipped: %s", e)
            return None

    def shutdown_ok(self) -> None:
        """Release the in-process OK-NTE engine (OCR / FeatureSet / TaskExecutor) and trim heap."""
        if self._ok_instance is not None:
            ok_inst = self._ok_instance
            self._ok_instance = None
            old_app = getattr(ok_inst, "_headless_app", None)
            old_my_app = None
            old_screenshot = getattr(ok_inst, "screenshot", None)
            old_executor = getattr(ok_inst, "task_executor", None)
            try:
                from ok import og

                if old_app is None:
                    old_app = getattr(og, "app", None)
                old_my_app = getattr(og, "my_app", None)
            except Exception:
                pass
            try:
                ok_inst.quit()
            except Exception as e:
                logger.debug("Error quitting OK instance: %s", e)
            if old_my_app is not None and callable(getattr(old_my_app, "release_openvino_model", None)):
                old_rs = getattr(old_my_app, "_runtime_services", None)
                raw_futures = getattr(old_rs, "_openvino_futures", None)
                models_to_release = tuple(raw_futures.keys()) if isinstance(raw_futures, dict) else ()
                for model in set(models_to_release) | {"target", "general"}:
                    try:
                        old_my_app.release_openvino_model(model)
                    except Exception:
                        pass
            try:
                from ok.core.events import communicate

                def _safe_disconnect(sig_name: str, cb: Any) -> None:
                    if not callable(cb):
                        return
                    sig = getattr(communicate, sig_name, None)
                    disc = getattr(sig, "disconnect", None)
                    if callable(disc):
                        try:
                            disc(cb)
                        except Exception:
                            pass

                _safe_disconnect("start_success", getattr(old_my_app, "_start_runtime_services", None))
                _safe_disconnect("quit", getattr(old_app, "quit", None))
                _safe_disconnect("notification", getattr(old_app, "show_notification", None))
                _safe_disconnect("draw_box", getattr(old_screenshot, "draw_box", None))
                _safe_disconnect("clear_box", getattr(old_screenshot, "clear_box", None))
                _safe_disconnect("screenshot", getattr(old_screenshot, "screenshot", None))
                old_blur = getattr(old_executor, "blur_overlay_processor", None)
                _safe_disconnect("window", getattr(old_blur, "set_visible", None))
            except Exception:
                pass
            # Wait briefly for any exiting SoundContextInit / OpenVINORelease threads from this run
            # to finish tearing down SoundCombatContext / OpenVINO requests before a new run starts.
            teardown_join_deadline = time.monotonic() + 2.0
            for thread in list(threading.enumerate()):
                if thread is threading.current_thread():
                    continue
                if thread.name in ("SoundContextInit", "OpenVINORelease") and thread.is_alive():
                    remaining = teardown_join_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        thread.join(timeout=remaining)
                    except Exception:
                        pass
            try:
                from ok import og

                for attr in (
                    "ok",
                    "executor",
                    "task_manager",
                    "device_manager",
                    "app",
                    "my_app",
                    "global_config",
                    "exit_event",
                    "handler",
                ):
                    if hasattr(og, attr):
                        setattr(og, attr, None)
            except Exception:
                pass
            self._reset_ok_class_exit_event()
            try:
                from src.game_window import game_window

                gw_lock = getattr(game_window, "_lock", None)
                if gw_lock is not None:
                    with gw_lock:
                        game_window._started = False
                        game_window._browser_selected = False
                else:
                    game_window._started = False
                    game_window._browser_selected = False
            except Exception:
                pass
            release_posix_mutex()
            self._trim_process_memory()
            logger.info("Released in-process OK-NTE runtime to reclaim memory.")

    @staticmethod
    def _promote_capture_session_cookies(cap: Any) -> None:
        if cap is None:
            return
        try:
            if cap.connected() and callable(getattr(cap, "promote_session_cookies", None)):
                cap.promote_session_cookies(domains=("wanmei.com",), ttl_days=30)
        except Exception as e:
            logger.debug("Pre-close session cookie promotion skipped: %s", e)

    def _stop_login_browser_locked(self) -> None:
        self._login_account_tag = ""
        if self._login_browser_capture is not None:
            login_cap = self._login_browser_capture
            self._login_browser_capture = None
            self._promote_capture_session_cookies(login_cap)
            try:
                login_cap.close()
            except Exception as e:
                logger.debug("Error closing login browser capture: %s", e)

    def stop_login_browser(self) -> None:
        with self._browser_lock:
            self._stop_login_browser_locked()
        self._trim_process_memory()

    def _resolve_effective_transport_mode(self) -> tuple[str, str, str]:
        """Resolve effective task transport mode (``browser`` or ``native``) with health-check fallback."""
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        configured = normalize_transport_mode(cloud_cfg.get("transport_mode"))
        if configured != "native":
            return "browser", "", ""
        sidecar_url = str(cloud_cfg.get("native_sidecar_url") or "").strip()
        sidecar_token = str(cloud_cfg.get("native_sidecar_token") or "").strip()
        if not sidecar_url:
            logger.warning(
                "Native transport mode requested (transport_mode=native), but native_sidecar_url "
                "is not configured; falling back to browser mode."
            )
            return "browser", "", ""
        healthy, info = check_sidecar_health(sidecar_url, sidecar_token)
        if not healthy:
            logger.warning(
                "Native cgm-webrtc sidecar at %s is unreachable or unhealthy (%s); "
                "falling back to browser mode.",
                sidecar_url,
                info.get("error") or info,
            )
            return "browser", "", ""
        return "native", sidecar_url, sidecar_token

    def _build_native_http_client(
        self,
        account_tag: str,
        settings: dict[str, Any],
    ) -> WanmeiCloudHttpClient:
        if callable(self._native_http_client_factory):
            return self._native_http_client_factory(account_tag=account_tag, settings=settings)
        safe = sanitize_account_tag(account_tag)
        snapshot_path = self.cloud.sessions_dir / f"{safe}.json"
        cloud_cfg = settings.get("cloud") or {}
        profile_root = cloud_cfg.get("profile_root") or "cache/playwright_headless"
        profile_dir = resolve_profile_dir(profile_root, safe)
        mcfg = settings.get("maintenance") or {}
        return WanmeiCloudHttpClient.from_persisted_auth(
            snapshot_path,
            profile_dir=profile_dir,
            maintenance_keywords=mcfg.get("keywords"),
        )

    def _enter_game_native(
        self,
        *,
        account_tag: str,
        sidecar_url: str,
        sidecar_token: str,
        stop_event: threading.Event,
        on_quota: Any = None,
        status_path: Path | None = None,
    ) -> dict[str, Any]:
        """Run pure-HTTP Wanmei control plane + cgm-webrtc native session (zero Chromium)."""
        self.bootstrap()
        self.cloud.reset_maintenance()
        self.stop_browser(purpose="task")

        settings = self.settings_store.get()
        cloud_cfg = settings.get("cloud") or {}
        res = tuple(cloud_cfg.get("resolution") or (1920, 1080))
        w, h = int(res[0]), int(res[1])
        if w < 1920 or h < 1080:
            w, h = 1920, 1080
        queue_timeout = float(cloud_cfg.get("queue_timeout", 3600))

        def _on_quota(q: dict[str, Any]) -> None:
            with self.cloud._lock:
                self.cloud.cloud_quota = dict(q)
                self.cloud.last_checked_at = time.time()
            if callable(on_quota):
                on_quota(dict(q))

        def _on_queue(qinfo: dict[str, Any]) -> None:
            with self.cloud._lock:
                self.cloud.state = "queuing"
                self.cloud.queue_info = dict(qinfo)
                pos = qinfo.get("position")
                total = qinfo.get("total")
                pos_txt = f"第 {pos}/{total} 名" if (pos is not None and total is not None) else (
                    f"第 {pos} 名" if pos is not None else "排队中"
                )
                self.cloud.detail = f"原生协议排队中：{pos_txt}"
                self.cloud.last_checked_at = time.time()
            self._write_worker_status(status_path)

        http_client = self._build_native_http_client(account_tag, settings)
        try:
            dispatch = http_client.acquire_session_dispatch(
                width=w,
                height=h,
                queue_timeout=queue_timeout,
                stop_event=stop_event,
                on_quota=_on_quota,
                on_queue=_on_queue,
            )
        finally:
            http_client.close()

        uid = str(dispatch.get("uid") or "")
        if uid:
            with self.cloud._lock:
                self.cloud.uid = uid
        if dispatch.get("stopped") or not dispatch.get("ok"):
            return {
                "ok": False,
                "state": "stopped",
                "transport_mode": "native",
                "message": str(dispatch.get("message") or "任务已停止"),
            }

        native_cfg = {
            "url": cloud_cfg.get("url") or DEFAULT_CLOUD_URL,
            "resolution": (w, h),
            "account_tag": sanitize_account_tag(account_tag),
            "audio_capture": bool(cloud_cfg.get("audio_capture", True)),
            "native_sidecar_url": sidecar_url,
            "native_sidecar_token": sidecar_token,
        }
        cap = NativeStreamCaptureMethod(native_cfg, self.exit_event)
        try:
            cap.start_session(dispatch["welink"], game_id="oknte", stop_event=stop_event)
        except BaseException:
            try:
                cap.close()
            except Exception as close_err:
                logger.debug("Error closing failed native stream capture: %s", close_err)
            raise

        with self._browser_lock:
            self._browser_capture = cap
            self._active_transport_mode = "native"

        with self.cloud._lock:
            self.cloud.state = "in_game"
            self.cloud.queue_info = None
            self.cloud.url = str(native_cfg["url"])
            self.cloud.detail = "已进入《异环云游戏》实时画面 (Native WebRTC)"
            self.cloud.last_checked_at = time.time()

        return {
            "ok": True,
            "state": "in_game",
            "transport_mode": "native",
            "session_id": cap.session_id,
            "message": "已通过原生协议进入《异环云游戏》",
        }

    def stop_browser(self, *, purpose: str = "all") -> None:
        p = str(purpose or "all").strip().lower()
        with self._browser_lock:
            if p == "login":
                if self.has_dedicated_login_browser():
                    self._stop_login_browser_locked()
                else:
                    # Single-browser fallback: never disrupt an actively running task
                    self._stop_login_browser_locked()
                    if not self.task_status.get("running") and not self._is_worker_proc_alive():
                        p = "task"

            if p in ("task", "all"):
                if self._browser_capture is not None:
                    task_cap = self._browser_capture
                    self._browser_capture = None
                    self._active_transport_mode = "browser"
                    if str(purpose or "all").strip().lower() == "login":
                        self._promote_capture_session_cookies(task_cap)
                    try:
                        task_cap.close()
                    except Exception as e:
                        logger.debug("Error closing browser capture: %s", e)
                if self._ok_instance is not None and getattr(self._ok_instance, "device_manager", None):
                    dm = self._ok_instance.device_manager
                    if dm.capture_method is not None:
                        try:
                            dm.capture_method.close()
                        except Exception:
                            pass
                        dm.capture_method = None
                    interaction = getattr(dm, "interaction", None)
                    if interaction is not None and hasattr(interaction, "capture"):
                        try:
                            interaction.capture = None
                        except Exception:
                            pass

            if p == "all":
                self._stop_login_browser_locked()
        self._trim_process_memory()

    def restart_browser(self, *, purpose: str = "task") -> dict[str, Any]:
        p = str(purpose or "task").strip().lower()
        if p == "login" and self.has_dedicated_login_browser():
            self.stop_login_browser()
            return self.ensure_login_browser_started()
        self.stop_tasks()
        self.stop_browser(purpose="task")
        return self.ensure_browser_started(purpose="task")

    def _ensure_logging_handlers(self) -> None:
        """Re-attach log_buffer and preserve a single stdout StreamHandler for headless_cloud.* logs.

        ``ok.util.logger.config_logger()`` clears ``logging.getLogger().handlers = []`` when ``OK(...)``
        initializes. Because ``ok`` logger keeps ``propagate=True``, attaching the console handler to
        the ``headless_cloud`` parent logger (instead of root) keeps ``headless_cloud.*`` output visible
        in stdout / ``process.log`` across repeated runs without duplicating ``ok`` log lines.
        """
        root_logger = logging.getLogger()
        if self.log_buffer not in root_logger.handlers:
            root_logger.addHandler(self.log_buffer)
        ok_log = logging.getLogger("ok")
        if self.log_buffer not in ok_log.handlers:
            ok_log.addHandler(self.log_buffer)

        hc_logger = logging.getLogger("headless_cloud")
        if hc_logger.level == logging.NOTSET or hc_logger.level > logging.INFO:
            hc_logger.setLevel(logging.INFO)
        tagged_console = [
            h for h in hc_logger.handlers if getattr(h, "_headless_cloud_console", False)
        ]
        if tagged_console:
            if sys.stdout is not None and getattr(tagged_console[0], "stream", None) is not sys.stdout:
                try:
                    tagged_console[0].setStream(sys.stdout)
                except Exception:
                    pass
            return

        has_root_stream = any(
            isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            for h in root_logger.handlers
        )
        has_hc_stream = any(
            isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            for h in hc_logger.handlers
        )
        if not has_hc_stream and not has_root_stream and sys.stdout is not None:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            setattr(console_handler, "_headless_cloud_console", True)
            hc_logger.addHandler(console_handler)

    def ensure_ok_initialized(self) -> Any:
        """Lazily initialize ok-nte's OK engine using a zero-invasion runtime config copy."""
        if self._ok_instance is not None:
            dm = getattr(self._ok_instance, "device_manager", None)
            if (
                dm is not None
                and self._browser_capture is not None
                and self._browser_capture.connected()
                and dm.capture_method is not self._browser_capture
            ):
                dm.capture_method = self._browser_capture
                if isinstance(self._browser_capture, NativeStreamCaptureMethod):
                    dm.interaction = NativeStreamInteraction(self._browser_capture)
                else:
                    dm.interaction = NteBrowserInteraction(self._browser_capture)
                if "browser" in getattr(dm, "device_dict", {}):
                    dm.device_dict["browser"]["connected"] = True
            return self._ok_instance
        self.bootstrap()
        from ok import OK
        install_non_gui_upstream_patches()
        from src.config import config as upstream_config

        headless_cfg = build_headless_ok_config(upstream_config, self.settings_store.get())
        headless_cfg["config_folder"] = str(self.configs_dir)
        headless_cfg["screenshots_folder"] = str(self.logs_dir / "screenshots")
        fresh_exit_event = self._reset_ok_class_exit_event()
        ok_inst = OK(headless_cfg)
        if fresh_exit_event is not None and getattr(ok_inst, "exit_event", None) is fresh_exit_event:
            try:
                ok_inst.exit_event = fresh_exit_event
            except Exception:
                pass
        # Re-attach log_buffer & preserve headless_cloud console handler after config_logger clears root
        self._ensure_logging_handlers()
        dm = ok_inst.device_manager
        dm.update_browser_device()
        dm.config["preferred"] = "browser"
        if self._browser_capture is not None and self._browser_capture.connected():
            dm.capture_method = self._browser_capture
            if isinstance(self._browser_capture, NativeStreamCaptureMethod):
                dm.interaction = NativeStreamInteraction(self._browser_capture)
            else:
                dm.interaction = NteBrowserInteraction(self._browser_capture)
            if "browser" in dm.device_dict:
                dm.device_dict["browser"]["connected"] = True
        self._ok_instance = ok_inst
        self._emit_runtime_start_success(ok_inst)
        return ok_inst

    @staticmethod
    def _emit_runtime_start_success(ok_inst: Any) -> bool:
        """Emit ok-script's ``communicate.start_success`` once per OK instance.

        Upstream ``OK.start_runtime()`` emits ``start_success`` so ``Globals._start_runtime_services``
        starts ``game_window``, ``SoundCombatContext`` (WebRTC audio dodge/counter), and preloads
        OpenVINO ``target`` detector. HeadlessRuntime bypasses ``OK.start_runtime()`` and calls
        ``start_controller.do_start()`` directly, so emit it here idempotently.
        """
        if ok_inst is None or getattr(ok_inst, "_headless_start_success_emitted", False):
            return False
        try:
            setattr(ok_inst, "_headless_start_success_emitted", True)
        except Exception:
            pass
        try:
            from ok.core.events import communicate

            sig = getattr(communicate, "start_success", None)
            if sig is not None and callable(getattr(sig, "emit", None)):
                sig.emit()
                logger.info("Emitted communicate.start_success for headless RuntimeServices startup")
                return True
        except Exception as exc:
            logger.warning("Failed to emit communicate.start_success: %s", exc)
        return False

    # ── Maintenance handling ──

    def handle_maintenance(self, err: ServerMaintenanceError, *, account_tag: str = "default") -> dict[str, Any]:
        logger.error("Server maintenance detected: %s | detail=%s", err, err.detail)
        self._task_stop_event.set()
        self._stop_ok_executor(force=True)
        worker_active = self._task_thread is not None and self._task_thread.is_alive()
        mcfg = self.settings_store.get().get("maintenance") or {}
        if mcfg.get("auto_exit", True) and not worker_active:
            self.stop_browser(purpose="task")

        screenshot_path = err.screenshot_path or (self.cloud.maintenance_info or {}).get("screenshot_path", "")
        notify_res = self.notifier.notify(
            "server_maintenance",
            "《异环云游戏》服务器维护中，已自动退出",
            str(err),
            detail=err.detail,
            account_tag=account_tag,
            screenshot_path=screenshot_path,
        )
        status_patch: dict[str, Any] = {
            "last_result": "maintenance",
            "last_exit_code": EXIT_MAINTENANCE,
            "last_error": err.detail or str(err),
            "finished_at": datetime.now().isoformat(timespec="seconds"),
        }
        if not worker_active:
            status_patch.update({"running": False, "current_task": None, "current_task_name": None})
        self.task_status.update(status_patch)
        return {"maintenance": self.cloud.maintenance_info, "notification": notify_res}

    def _stop_ok_executor(self, *, force: bool = False) -> None:
        ok_inst = self._ok_instance
        if ok_inst is None:
            return
        executor = getattr(ok_inst, "task_executor", None)
        if executor is not None:
            try:
                executor.pause()
            except Exception:
                pass
            current_task = getattr(executor, "current_task", None)
            if current_task is not None:
                try:
                    current_task.disable()
                except Exception:
                    pass
            for t in getattr(executor, "onetime_tasks", []):
                try:
                    t.disable()
                except Exception:
                    pass
            if force:
                ex_exit = getattr(executor, "exit_event", None)
                if ex_exit is not None and callable(getattr(ex_exit, "set", None)):
                    try:
                        ex_exit.set()
                    except Exception:
                        pass
                stop_fn = getattr(executor, "stop", None)
                if callable(stop_fn):
                    try:
                        stop_fn()
                    except Exception:
                        pass
        if force:
            ok_exit = getattr(ok_inst, "exit_event", None)
            if ok_exit is not None and callable(getattr(ok_exit, "set", None)):
                try:
                    ok_exit.set()
                except Exception:
                    pass

    def _terminate_worker_proc(
        self,
        proc: subprocess.Popen[str] | None,
        *,
        terminate_timeout: float = 3.0,
        kill_timeout: float = 2.0,
    ) -> None:
        """Escalate stopping an isolated task worker: cooperative SIGTERM -> SIGKILL."""
        if proc is None or proc.poll() is not None:
            return
        logger.info("Stopping isolated OK-NTE task worker (pid=%d)...", proc.pid)
        try:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    return
                except Exception:
                    proc.terminate()
            else:
                proc.terminate()
            proc.wait(timeout=max(0.1, float(terminate_timeout)))
            return
        except Exception:
            pass
        if proc.poll() is not None:
            return
        logger.warning("Isolated OK-NTE task worker (pid=%d) ignored SIGTERM; escalating to SIGKILL.", proc.pid)
        try:
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    return
                except Exception:
                    proc.kill()
            else:
                proc.kill()
            proc.wait(timeout=max(0.1, float(kill_timeout)))
        except Exception:
            pass

    # ── Task execution & structured Chinese task/global config ──

    def list_tasks(self) -> list[dict[str, Any]]:
        return self.catalog.list_tasks(ok_inst=self._ok_instance)

    def get_task_config(self, task_id: str | int) -> dict[str, Any]:
        return self.catalog.get_task_config_detail(task_id, ok_inst=self._ok_instance)

    def update_task_config(self, task_id: str | int, patch: dict[str, Any]) -> dict[str, Any]:
        return self.catalog.update_task_config(task_id, patch, ok_inst=self._ok_instance)

    def reset_task_config(self, task_id: str | int) -> dict[str, Any]:
        return self.catalog.reset_task_config(task_id, ok_inst=self._ok_instance)

    def list_global_configs(self) -> list[dict[str, Any]]:
        return self.catalog.list_global_configs(ok_inst=self._ok_instance)

    def update_global_config(self, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        return self.catalog.update_global_config(name, patch, ok_inst=self._ok_instance)

    def _resolve_task_selectors(self, tasks: list[str | int]) -> list[tuple[str, str]]:
        resolved: list[tuple[str, str]] = []
        for item in tasks:
            try:
                entry = self.catalog.resolve_task_entry(item, ok_inst=self._ok_instance)
                resolved.append((entry["class_name"], entry["name"]))
            except ValueError:
                resolved.append((str(item), str(item)))
        return resolved

    def _should_isolate_task_worker(self, override: bool | None = None) -> bool:
        cloud_cfg = self.settings_store.get().get("cloud") or {}
        if cloud_cfg.get("cdp_url"):
            return False
        if override is not None:
            return bool(override)
        return bool(cloud_cfg.get("isolate_task_worker", True))

    def _write_worker_status(self, status_path: Path | None, exit_code: int | None = None) -> None:
        if status_path is None:
            return
        cloud_status = self.cloud.get_status()
        cloud_quota = cloud_status.get("cloud_quota")
        if (
            self.task_status.get("cloud_quota") is None
            and isinstance(cloud_quota, dict)
            and cloud_quota.get("checked")
        ):
            self.task_status["cloud_quota"] = dict(cloud_quota)
        payload = {
            "task_status": dict(self.task_status),
            "cloud_status": cloud_status,
            "exit_code": exit_code,
            "updated_at": time.time(),
        }
        try:
            status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = status_path.with_suffix(status_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, status_path)
        except Exception as e:
            logger.debug("Failed writing worker status file %s: %s", status_path, e)

    def _sync_worker_status(self) -> dict[str, Any] | None:
        path = self._worker_status_path
        if path is None or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        ts = data.get("task_status")
        if isinstance(ts, dict):
            for k in (
                "current_task",
                "current_task_name",
                "last_result",
                "last_exit_code",
                "last_error",
                "cloud_quota",
                "finished_at",
            ):
                if k in ts and ts[k] is not None:
                    self.task_status[k] = ts[k]
        cs = data.get("cloud_status")
        if isinstance(cs, dict):
            self._worker_cloud_status = cs
            cs_quota = cs.get("cloud_quota")
            if (
                self.task_status.get("cloud_quota") is None
                and isinstance(cs_quota, dict)
                and cs_quota.get("checked")
            ):
                self.task_status["cloud_quota"] = dict(cs_quota)
            if cs.get("state") == "maintenance" and cs.get("maintenance"):
                with self.cloud._lock:
                    self.cloud.state = "maintenance"
                    self.cloud.maintenance_info = cs.get("maintenance")
        return data

    def get_task_status(self) -> dict[str, Any]:
        if self._is_worker_proc_alive():
            self._sync_worker_status()
        elif (
            self.task_status.get("running")
            and self.task_status.get("cloud_quota") is None
            and isinstance(getattr(self.cloud, "cloud_quota", None), dict)
            and self.cloud.cloud_quota.get("checked")
        ):
            self.task_status["cloud_quota"] = dict(self.cloud.cloud_quota)
        return dict(self.task_status)

    def get_cloud_status(self, *, live: bool = False, purpose: str = "task") -> dict[str, Any]:
        if str(purpose or "task").strip().lower() == "login" and self.has_dedicated_login_browser():
            st = self._login_cloud.inspect_state() if live else self._login_cloud.get_status()
            if self._login_browser_capture is not None:
                st.setdefault("frame_source", getattr(self._login_browser_capture, "_frame_source", "none"))
            return st
        if self._is_worker_proc_alive():
            self._sync_worker_status()
            if isinstance(self._worker_cloud_status, dict):
                return dict(self._worker_cloud_status)
        if isinstance(self._browser_capture, NativeStreamCaptureMethod):
            native_st = self._browser_capture.get_status() if live else dict(self._browser_capture._last_status)
            with self.cloud._lock:
                if self._browser_capture.connected():
                    self.cloud.state = "in_game"
                elif self.cloud.state == "in_game":
                    self.cloud.state = "stopped"
                self.cloud.last_checked_at = time.time()
            st = self.cloud.get_status()
            st["transport_mode"] = "native"
            st["session_id"] = self._browser_capture.session_id
            st["connected"] = self._browser_capture.connected()
            st["frame_source"] = self._browser_capture.frame_source
            st["sidecar_status"] = native_st
            return st
        st = self.cloud.inspect_state() if live else self.cloud.get_status()
        if self._browser_capture is not None:
            st.setdefault("frame_source", getattr(self._browser_capture, "_frame_source", "none"))
        st.setdefault("transport_mode", self._active_transport_mode)
        return st

    def get_worker_preview_bytes(self) -> bytes | None:
        path = self._worker_preview_path
        if not self._is_worker_proc_alive() or path is None or not path.is_file():
            return None
        try:
            st = path.stat()
            if time.time() - st.st_mtime > 15.0:
                return None
            data = path.read_bytes()
            return data if data else None
        except OSError:
            return None

    def run_tasks_async(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
        isolate_worker: bool | None = None,
    ) -> dict[str, Any]:
        pairs = self._resolve_task_selectors(tasks)
        class_names = [p[0] for p in pairs]
        zh_names = [p[1] for p in pairs]
        use_subprocess = self._should_isolate_task_worker(isolate_worker)
        with self._task_lock:
            if self.task_status["running"]:
                return {"started": False, "message": "已有任务正在运行中"}
            self._task_stop_event.clear()
            self._worker_cloud_status = None
            self._worker_generation += 1
            worker_gen = self._worker_generation
            run_id = uuid.uuid4().hex[:12]
            self.task_status.update(
                {
                    "running": True,
                    "run_id": run_id,
                    "current_task": None,
                    "current_task_name": None,
                    "queue": class_names,
                    "queue_names": zh_names,
                    "last_result": None,
                    "last_exit_code": None,
                    "last_error": "",
                    "cloud_quota": None,
                    "started_at": datetime.now().isoformat(timespec="seconds"),
                    "finished_at": None,
                }
            )
            target_fn = self._run_tasks_subprocess_worker if use_subprocess else self._run_tasks_worker
            self._task_thread = threading.Thread(
                target=target_fn,
                args=(pairs, account_tag, exit_browser_after, notify),
                kwargs={"worker_gen": worker_gen},
                daemon=True,
                name="HeadlessTaskWorker",
            )
            self._task_thread.start()
            return {
                "started": True,
                "run_id": run_id,
                "isolated_worker": use_subprocess,
                "queue": class_names,
                "queue_names": zh_names,
                "message": f"已启动任务：{'、'.join(zh_names)}",
            }

    def _run_tasks_subprocess_worker(
        self,
        task_pairs: list[tuple[str, str]],
        account_tag: str | None,
        exit_browser_after: bool,
        notify: bool,
        *,
        worker_gen: int | None = None,
    ) -> int:
        tag = account_tag or (self.settings_store.get().get("cloud") or {}).get("account_tag") or "default"
        if self._browser_capture is not None:
            logger.info("Closing server browser before handing off profile '%s' to isolated worker...", tag)
            self.stop_browser(purpose="task")
        if self._ok_instance is not None:
            self.shutdown_ok()

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        run_id = f"{os.getpid()}_{int(time.time() * 1000)}"
        status_path = self.logs_dir / f".worker_status_{run_id}.json"
        preview_path = self.logs_dir / f".worker_preview_{run_id}.jpg"
        self._worker_status_path = status_path
        self._worker_preview_path = preview_path
        self._worker_cloud_status = None

        cmd = [
            sys.executable,
            str(self.repo_root / "main_headless.py"),
            "--worker",
            "--exit",
            "--settings-path",
            str(self.settings_store.path),
            "--configs-dir",
            str(self.configs_dir),
            "--logs-dir",
            str(self.logs_dir),
            "--status-file",
            str(status_path),
            "--preview-file",
            str(preview_path),
            "--account",
            str(tag),
        ]
        if not notify:
            cmd.append("--no-notify")
        for cls_name, _ in task_pairs:
            cmd.extend(["--task", str(cls_name)])

        exit_code = EXIT_ERROR
        try:
            worker_env = dict(os.environ)
            ensure_loopback_no_proxy(worker_env)
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
                "cwd": str(self.repo_root),
                "env": worker_env,
            }
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            self._worker_proc = proc
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if line:
                        self.log_buffer.append_raw(line, logger_name="worker")
                    self._sync_worker_status()
            exit_code = int(proc.wait())
            final_data = self._sync_worker_status()
            if final_data is None:
                if self._task_stop_event.is_set():
                    self.task_status.update(
                        {"last_result": "stopped", "last_exit_code": EXIT_ERROR, "last_error": "任务已停止"}
                    )
                    exit_code = EXIT_ERROR
                else:
                    err_msg = f"隔离任务进程异常退出 (exit_code={exit_code})"
                    self.task_status.update(
                        {
                            "last_result": "error",
                            "last_exit_code": exit_code if exit_code != 0 else EXIT_ERROR,
                            "last_error": err_msg,
                        }
                    )
                    if notify:
                        self.notifier.notify("task_error", "OK-NTE 云游戏任务执行异常", err_msg, account_tag=tag)
            else:
                if self._task_stop_event.is_set() and self.task_status.get("last_result") not in ("maintenance", "stopped"):
                    self.task_status.update(
                        {"last_result": "stopped", "last_exit_code": EXIT_ERROR, "last_error": "任务已停止"}
                    )
                    exit_code = EXIT_ERROR
                else:
                    if self.task_status.get("last_result") is None:
                        self.task_status["last_result"] = "success" if exit_code == EXIT_OK else "error"
                    self.task_status["last_exit_code"] = exit_code
        except Exception as err:
            exit_code = EXIT_ERROR
            logger.exception("Failed running isolated task worker: %s", err)
            self.task_status.update({"last_result": "error", "last_exit_code": EXIT_ERROR, "last_error": str(err)})
            if notify:
                self.notifier.notify("task_error", "OK-NTE 云游戏任务启动失败", str(err), account_tag=tag)
        finally:
            self._worker_proc = None
            self._worker_cloud_status = None
            if worker_gen is None or worker_gen == self._worker_generation:
                self.task_status.update(
                    {
                        "running": False,
                        "current_task": None,
                        "current_task_name": None,
                        "finished_at": self.task_status.get("finished_at") or datetime.now().isoformat(timespec="seconds"),
                    }
                )
            for p in (status_path, preview_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
            self._worker_status_path = None
            self._worker_preview_path = None
            self._trim_process_memory()
        return exit_code

    def run_tasks_blocking(
        self,
        tasks: list[str | int],
        *,
        account_tag: str | None = None,
        exit_browser_after: bool = True,
        notify: bool = True,
        status_file: str | Path | None = None,
        preview_file: str | Path | None = None,
    ) -> int:
        pairs = self._resolve_task_selectors(tasks)
        self._task_stop_event.clear()
        self.task_status.update(
            {
                "running": True,
                "run_id": uuid.uuid4().hex[:12],
                "current_task": None,
                "current_task_name": None,
                "queue": [p[0] for p in pairs],
                "queue_names": [p[1] for p in pairs],
                "last_result": None,
                "last_exit_code": None,
                "last_error": "",
                "cloud_quota": None,
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": None,
            }
        )
        return self._run_tasks_worker(
            pairs,
            account_tag,
            exit_browser_after,
            notify,
            status_path=Path(status_file) if status_file else None,
            preview_path=Path(preview_file) if preview_file else None,
        )

    def _run_tasks_worker(
        self,
        task_pairs: list[tuple[str, str]],
        account_tag: str | None,
        exit_browser_after: bool,
        notify: bool,
        *,
        status_path: Path | None = None,
        preview_path: Path | None = None,
        worker_gen: int | None = None,
    ) -> int:
        tag = account_tag or (self.settings_store.get().get("cloud") or {}).get("account_tag") or "default"
        exit_code = EXIT_OK
        final_result = "success"
        final_error = ""
        preview_stop = threading.Event()
        preview_thread: threading.Thread | None = None

        if preview_path is not None:
            def _preview_loop() -> None:
                while not preview_stop.is_set() and not self.exit_event.is_set():
                    cap = self._browser_capture
                    if cap is not None and cap.connected():
                        try:
                            jpg = cap.capture_jpeg(quality=65, width=1280)
                            if jpg:
                                preview_path.parent.mkdir(parents=True, exist_ok=True)
                                tmp = preview_path.with_suffix(preview_path.suffix + ".tmp")
                                tmp.write_bytes(jpg)
                                os.replace(tmp, preview_path)
                        except Exception:
                            pass
                    self._write_worker_status(status_path)
                    preview_stop.wait(timeout=1.5)

            preview_thread = threading.Thread(target=_preview_loop, daemon=True, name="WorkerPreview")
            preview_thread.start()

        try:
            def _on_quota_update(quota: dict[str, Any]) -> None:
                if isinstance(quota, dict) and quota.get("checked"):
                    self.task_status["cloud_quota"] = dict(quota)
                    self._write_worker_status(status_path)

            self._write_worker_status(status_path)
            effective_mode, sidecar_url, sidecar_token = self._resolve_effective_transport_mode()
            if effective_mode == "native":
                enter_res = self._enter_game_native(
                    account_tag=tag,
                    sidecar_url=sidecar_url,
                    sidecar_token=sidecar_token,
                    stop_event=self._task_stop_event,
                    on_quota=_on_quota_update,
                    status_path=status_path,
                )
            else:
                self.ensure_browser_started(account_tag=tag, persist_tag=False)
                self._write_worker_status(status_path)
                enter_kwargs: dict[str, Any] = {"stop_event": self._task_stop_event, "account_tag": tag}
                try:
                    sig = inspect.signature(self.cloud.enter_game)
                    if "on_quota" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        enter_kwargs["on_quota"] = _on_quota_update
                except (TypeError, ValueError):
                    pass
                enter_res = self.cloud.enter_game(**enter_kwargs)
            if (
                isinstance(getattr(self.cloud, "cloud_quota", None), dict)
                and self.cloud.cloud_quota.get("checked")
            ):
                self.task_status["cloud_quota"] = dict(self.cloud.cloud_quota)
            self._write_worker_status(status_path)
            if self._task_stop_event.is_set() or self.exit_event.is_set():
                exit_code = EXIT_ERROR
                final_result = "stopped"
                final_error = "任务已停止"
            elif not enter_res.get("ok"):
                raise RuntimeError(enter_res.get("message") or "未能进入《异环云游戏》")
            else:
                ok_inst = self.ensure_ok_initialized()
                for task_selector, zh_name in task_pairs:
                    if self._task_stop_event.is_set() or self.exit_event.is_set():
                        break
                    if self.cloud.state == "maintenance":
                        break
                    self.llm_vision.reset_task_budget()
                    self.task_status["current_task"] = task_selector
                    self.task_status["current_task_name"] = zh_name
                    self._write_worker_status(status_path)
                    logger.info("Starting OK-NTE task: %s (%s)", zh_name, task_selector)
                    self._execute_single_ok_task(ok_inst, task_selector)
                    if self.cloud.state == "maintenance":
                        break
                    logger.info("Finished OK-NTE task: %s (%s)", zh_name, task_selector)

                if self.cloud.state == "maintenance":
                    exit_code = EXIT_MAINTENANCE
                    final_result = "maintenance"
                    final_error = str(
                        (self.cloud.maintenance_info or {}).get("detail")
                        or self.task_status.get("last_error")
                        or "检测到服务器维护"
                    )
                elif self._task_stop_event.is_set() or self.exit_event.is_set():
                    exit_code = EXIT_ERROR
                    final_result = "stopped"
                    final_error = "任务已停止"
                else:
                    exit_code = EXIT_OK
                    final_result = "success"
                    final_error = ""
                    if notify:
                        self.notifier.notify(
                            "task_finish",
                            "OK-NTE 云游戏任务已完成",
                            f"已完成任务：{'、'.join(p[1] for p in task_pairs)}",
                            account_tag=tag,
                        )
        except ServerMaintenanceError as err:
            exit_code = EXIT_MAINTENANCE
            final_result = "maintenance"
            final_error = err.detail or str(err)
            self.handle_maintenance(err, account_tag=tag)
        except CloudPlaytimeExhaustedError as err:
            exit_code = EXIT_NO_PLAYTIME
            final_result = "no_playtime"
            final_error = str(err) or CLOUD_NO_PLAYTIME_MESSAGE
            quota = err.cloud_quota or (
                dict(self.cloud.cloud_quota) if isinstance(getattr(self.cloud, "cloud_quota", None), dict) else {}
            )
            if quota:
                self.task_status["cloud_quota"] = dict(quota)
            logger.warning("Cloud playtime exhausted; aborting task cleanly: %s", final_error)
            if notify:
                self.notifier.notify("no_playtime", "《异环云游戏》可用游戏时长为 0，已自动停止任务", final_error, account_tag=tag)
        except CloudLoginRequiredError as err:
            exit_code = EXIT_LOGIN_REQUIRED
            final_result = "login_required"
            final_error = str(err)
            logger.warning("Cloud login required: %s", err)
            if notify:
                self.notifier.notify("login_required", "《异环云游戏》登录态已过期", str(err), account_tag=tag)
        except Exception as err:
            if self._task_stop_event.is_set() or self.exit_event.is_set():
                exit_code = EXIT_ERROR
                final_result = "stopped"
                final_error = "任务已停止"
            else:
                exit_code = EXIT_ERROR
                final_result = "error"
                final_error = str(err)
                logger.exception("Task execution failed: %s", err)
                if notify:
                    self.notifier.notify("task_error", "OK-NTE 云游戏任务执行异常", str(err), account_tag=tag)
        finally:
            preview_stop.set()
            if preview_thread is not None and preview_thread.is_alive():
                preview_thread.join(timeout=2.0)
            is_current_worker = worker_gen is None or worker_gen == self._worker_generation
            if is_current_worker and (
                exit_browser_after
                or self._task_stop_event.is_set()
                or self.exit_event.is_set()
                or final_result == "no_playtime"
            ):
                try:
                    self.stop_browser(purpose="task")
                except Exception as e:
                    logger.warning("Post-task stop_browser error: %s", e)
                try:
                    self.shutdown_ok()
                except Exception as e:
                    logger.warning("Post-task shutdown_ok error: %s", e)
            elif is_current_worker and final_result == "maintenance":
                mcfg = self.settings_store.get().get("maintenance") or {}
                if mcfg.get("auto_exit", True):
                    try:
                        self.stop_browser(purpose="task")
                    except Exception as e:
                        logger.warning("Post-task maintenance stop_browser error: %s", e)
            if is_current_worker:
                self.task_status.update(
                    {
                        "running": False,
                        "current_task": None,
                        "current_task_name": None,
                        "last_result": final_result,
                        "last_exit_code": exit_code,
                        "last_error": final_error,
                        "finished_at": datetime.now().isoformat(timespec="seconds"),
                    }
                )
            self._write_worker_status(status_path, exit_code=exit_code)
        return exit_code

    def _reset_daily_routine_record(self, task_obj: Any) -> None:
        """Clear DailyRoutineTask's global single-account today-completion record before headless runs.

        Upstream ok-nte persists DailyRoutineSuccess.json globally without account_tag isolation,
        which causes a second account (or a same-day manual re-run) to skip every subtask as
        'already completed today' and exit immediately.
        """
        rec = getattr(task_obj, "_record", None)
        if not isinstance(rec, dict):
            return
        lock = getattr(task_obj, "_record_lock", None)
        prev_date = str(rec.get("date") or "")
        prev_results = rec.get("results")
        prev_keys = sorted(prev_results.keys()) if isinstance(prev_results, dict) else []
        if not prev_date and not prev_keys:
            return
        if lock is not None:
            lock.acquire()
        try:
            rec["date"] = ""
            rec["results"] = {}
            save_fn = getattr(rec, "save_file", None)
            if callable(save_fn):
                save_fn()
            account_tag = str(
                self.task_status.get("account_tag")
                or (self.settings_store.get().get("cloud") or {}).get("account_tag")
                or "default"
            )
            logger.info(
                "Cleared global DailyRoutineSuccess record before headless run (account=%s, prev_date=%s, prev_keys=%s)",
                account_tag,
                prev_date,
                prev_keys,
            )
        except Exception as exc:
            logger.warning("Failed to clear DailyRoutineSuccess record before run: %s", exc)
        finally:
            if lock is not None:
                lock.release()

    def _execute_single_ok_task(self, ok_inst: Any, task_selector: str | int) -> None:
        task_obj, is_trigger = ok_inst.get_task(task_selector)
        if type(task_obj).__name__ == "DailyRoutineTask":
            try:
                self.catalog.ensure_daily_routine_configs_synced(ok_inst=ok_inst)
            except Exception as exc:
                logger.debug("Pre-run DailyRoutineTask config backfill skipped: %s", exc)
            self._reset_daily_routine_record(task_obj)
        if hasattr(ok_inst, "exit_event") and ok_inst.exit_event.is_set():
            ok_inst.exit_event.clear()

        if is_trigger:
            ok_inst.run_trigger_task(task_obj)
            return

        captured_errors: list[BaseException] = []
        orig_run = getattr(task_obj, "run", None)
        if callable(orig_run):
            def _guarded_run(*args: Any, **kwargs: Any) -> Any:
                try:
                    return orig_run(*args, **kwargs)
                except BaseException as exc:
                    captured_errors.append(exc)
                    raise

            task_obj.run = _guarded_run

        prev_info = dict(getattr(task_obj, "info", {}) or {}) if isinstance(getattr(task_obj, "info", None), dict) else {}
        start_controller = ok_inst.headless_app.start_controller
        if hasattr(start_controller, "_last_device_error"):
            start_controller._last_device_error = ""
        start_errors: list[str] = []
        comm_signal = None

        def _on_starting_emulator(done: Any, error: Any, _timeout: Any = 0) -> None:
            if done and error:
                start_errors.append(str(error).strip())

        try:
            from ok.core.events import communicate

            sig = getattr(communicate, "starting_emulator", None)
            if sig is not None and callable(getattr(sig, "connect", None)):
                sig.connect(_on_starting_emulator)
                comm_signal = sig
        except Exception:
            pass

        try:
            started = start_controller.do_start(task_obj, exit_after=False)
            if not started:
                detail = (
                    (start_errors[-1] if start_errors else "")
                    or str(getattr(start_controller, "_last_device_error", "") or "").strip()
                )
                task_label = getattr(task_obj, "name", task_selector)
                if detail:
                    raise RuntimeError(f"Start task failed ({task_label}): {detail}")
                raise RuntimeError(f"Start task failed: {task_label}")

            executor = ok_inst.task_executor
            while not self.exit_event.is_set() and not self._task_stop_event.is_set():
                if self.cloud.state == "maintenance":
                    break
                if not getattr(task_obj, "enabled", False) and getattr(executor, "current_task", None) is not task_obj:
                    break
                time.sleep(0.5)
        finally:
            if comm_signal is not None and callable(getattr(comm_signal, "disconnect", None)):
                try:
                    comm_signal.disconnect(_on_starting_emulator)
                except Exception:
                    pass
            if callable(orig_run):
                try:
                    task_obj.run = orig_run
                except Exception:
                    pass

        if self.cloud.state == "maintenance":
            return

        if captured_errors:
            exc = captured_errors[0]
            exc_name = type(exc).__name__
            if (self._task_stop_event.is_set() or self.exit_event.is_set()) and exc_name in (
                "TaskDisabledException",
                "FinishedException",
            ):
                return
            raise exc

        if not self._task_stop_event.is_set() and not self.exit_event.is_set():
            cur_info = getattr(task_obj, "info", None)
            if isinstance(cur_info, dict):
                err_keys = ("Error", "错误")
                app_obj = getattr(task_obj, "_app", None)
                if app_obj is not None and callable(getattr(app_obj, "tr", None)):
                    try:
                        err_keys = (*err_keys, str(app_obj.tr("Error")))
                    except Exception:
                        pass
                first_err = ""
                for ek in err_keys:
                    val = cur_info.get(ek)
                    if val and val != prev_info.get(ek):
                        first_err = str(val)
                        break

                if type(task_obj).__name__ == "DailyRoutineTask":
                    failed_names = self._extract_daily_routine_failed_subtasks(task_obj, cur_info, prev_info)
                    if failed_names:
                        summary = f"日常任务部分失败 ({len(failed_names)} 项): {'、'.join(failed_names)}"
                        if first_err and first_err not in summary:
                            summary = f"{summary} ({first_err})"
                        raise RuntimeError(summary)

                if first_err:
                    raise RuntimeError(first_err)

    @staticmethod
    def _extract_daily_routine_failed_subtasks(
        task_obj: Any, cur_info: dict[str, Any], prev_info: dict[str, Any]
    ) -> list[str]:
        """Collect all failed subtask names recorded by DailyRoutineTask."""
        import ast

        names: list[str] = []
        raw_failed = cur_info.get("failed")
        if raw_failed and raw_failed != prev_info.get("failed"):
            parsed: Any = raw_failed
            if isinstance(raw_failed, str):
                text = raw_failed.strip()
                if text.startswith("[") and text.endswith("]"):
                    try:
                        parsed = ast.literal_eval(text)
                    except (ValueError, SyntaxError):
                        parsed = [text]
                elif text:
                    parsed = [text]
                else:
                    parsed = []
            if isinstance(parsed, (list, tuple)):
                for item in parsed:
                    s = str(item).strip()
                    if s and s not in names:
                        names.append(s)

        if not names:
            status_map = getattr(task_obj, "task_status", None)
            task_for_id = getattr(task_obj, "task_for_id", None)
            if isinstance(status_map, dict):
                for task_id, st in status_map.items():
                    st_val = getattr(st, "value", st)
                    if str(st_val).lower() == "failed":
                        label = str(task_id)
                        if callable(task_for_id):
                            try:
                                sub = task_for_id(task_id)
                                if sub is not None and getattr(sub, "name", None):
                                    label = str(sub.name)
                            except Exception:
                                pass
                        if label not in names:
                            names.append(label)
        return names

    def stop_tasks(self, *, join_timeout: float = 6.0) -> dict[str, Any]:
        self._task_stop_event.set()
        proc = self._worker_proc
        if proc is not None and proc.poll() is None:
            self._terminate_worker_proc(proc, terminate_timeout=3.0, kill_timeout=2.0)
        self._stop_ok_executor(force=True)
        thread = self._task_thread
        total_join = max(0.0, float(join_timeout))
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            first_wait = min(2.5, total_join)
            thread.join(timeout=first_wait)
            if thread.is_alive():
                logger.warning("In-process OK-NTE task worker still alive after %.1fs; forcing browser/OK teardown.", first_wait)
                try:
                    self.stop_browser(purpose="task")
                except Exception as e:
                    logger.debug("Forced stop_browser during stop_tasks failed: %s", e)
                try:
                    self.shutdown_ok()
                except Exception as e:
                    logger.debug("Forced shutdown_ok during stop_tasks failed: %s", e)
                rem = max(0.0, total_join - first_wait)
                if rem > 0:
                    thread.join(timeout=rem)
        if self._browser_capture is not None:
            try:
                self.stop_browser(purpose="task")
            except Exception as e:
                logger.debug("Post-stop stop_browser failed: %s", e)
        if self._ok_instance is not None:
            try:
                self.shutdown_ok()
            except Exception as e:
                logger.debug("Post-stop shutdown_ok failed: %s", e)
        with self._task_lock:
            if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
                self._worker_generation += 1
            if self.task_status.get("running"):
                self.task_status["running"] = False
                self.task_status["current_task"] = None
                self.task_status["current_task_name"] = None
                if self.task_status.get("last_result") is None:
                    self.task_status["last_result"] = "stopped"
                    self.task_status["last_exit_code"] = EXIT_ERROR
                    self.task_status["last_error"] = "任务已停止"
                    self.task_status["finished_at"] = datetime.now().isoformat(timespec="seconds")
        return dict(self.task_status)

    # ── Native task config files (configs/*.json) ──

    def list_ok_configs(self) -> list[str]:
        if not self.configs_dir.is_dir():
            return []
        return sorted(
            p.stem
            for p in self.configs_dir.glob("*.json")
            if p.name != self.settings_store.path.name
        )

    def _safe_config_path(self, name: str) -> Path:
        from urllib.parse import unquote

        decoded = unquote(name or "")
        if not decoded or "/" in decoded or "\\" in decoded or ".." in decoded:
            raise ValueError("Invalid config name")
        target = (self.configs_dir / f"{decoded}.json").resolve()
        if target.parent != self.configs_dir.resolve():
            raise ValueError("Invalid config name")
        return target

    def get_ok_config(self, name: str) -> dict[str, Any] | None:
        path = self._safe_config_path(name)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def update_ok_config(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        path = self._safe_config_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if name in ("AnomalyPilgrimage", "AnomalyTask", "AnomalyHunter"):
            try:
                self.catalog.ensure_daily_routine_configs_synced(ok_inst=self._ok_instance)
            except Exception as exc:
                logger.debug("Post-write %s daily config sync skipped: %s", name, exc)
        return data

    # ── SRA/OKWW-aligned Operator remote call interface ──

    _OPERATOR_DOCS: dict[str, str] = {
        "click": "点击坐标: {x: float, y: float, button?: 'left'|'right'|'middle', delay_ms?: int}",
        "pointer": "底层鼠标事件: {action: 'down'|'move'|'up', x: float, y: float, button?: str}",
        "drag": "平滑拖拽(适合滑块/地图): {x1: float, y1: float, x2: float, y2: float, duration_ms?: int, steps?: int}",
        "mouse_delta": "3D视角相对鼠标位移: {dx: int, dy: int, steps?: int, delay?: float}",
        "wheel": "滚轮滚动: {x: float, y: float, delta_y: float, delta_x?: float}",
        "press_key": "按键: {key: str, action?: 'press'|'down'|'up', delay_ms?: int}",
        "type_text": "输入文本: {text: str, delay_ms?: int}",
        "goto": "跳转 URL: {url: str}",
        "reload": "刷新当前页面: {}",
        "check_maintenance": "立即执行网页维护状态检查: {confirm?: bool}",
        "llm_locate_prompt": "多模态 LLM 语义定位: {prompt: str}",
        "llm_analyze": "多模态 LLM 画面分析: {question: str}",
    }

    def operator_list(self) -> list[str]:
        return sorted(self._OPERATOR_DOCS.keys())

    def operator_help(self, method: str) -> dict[str, str] | None:
        doc = self._OPERATOR_DOCS.get(method)
        if doc is None:
            return None
        return {"method": method, "description": doc}

    def operator_call(self, method: str, params: dict[str, Any] | None = None) -> tuple[bool, str, Any]:
        p = params or {}
        if method == "check_maintenance":
            excerpt = self.cloud.check_web_maintenance(confirm=bool(p.get("confirm", False)))
            return True, "ok", {"is_maintenance": bool(excerpt), "detail": excerpt or ""}

        cap = self._browser_capture
        if cap is None or not cap.connected():
            return False, "无头浏览器尚未启动", None

        try:
            if method == "click":
                ok = cap.remote_click(p["x"], p["y"], button=p.get("button", "left"), delay_ms=p.get("delay_ms", 30))
                return ok, "ok" if ok else "click failed", {"clicked": ok}
            if method == "pointer":
                ok = cap.remote_pointer(p["action"], p["x"], p["y"], button=p.get("button", "left"))
                return ok, "ok" if ok else "pointer failed", {"ok": ok}
            if method == "drag":
                ok = cap.remote_drag(
                    p["x1"],
                    p["y1"],
                    p["x2"],
                    p["y2"],
                    duration_ms=int(p.get("duration_ms", 350)),
                    steps=int(p.get("steps", 16)),
                    button=p.get("button", "left"),
                )
                return ok, "ok" if ok else "drag failed", {"ok": ok}
            if method == "mouse_delta":
                ok = cap.remote_mouse_delta(
                    int(p.get("dx", 0)),
                    int(p.get("dy", 0)),
                    steps=int(p.get("steps", 5)),
                    delay=float(p.get("delay", 0.005)),
                )
                return ok, "ok" if ok else "mouse_delta failed", {"ok": ok}
            if method == "wheel":
                ok = cap.remote_wheel(
                    p.get("x", -1), p.get("y", -1), delta_y=p.get("delta_y", 0), delta_x=p.get("delta_x", 0)
                )
                return ok, "ok" if ok else "wheel failed", {"ok": ok}
            if method == "press_key":
                ok = cap.remote_key(p["key"], action=p.get("action", "press"), delay_ms=int(p.get("delay_ms", 30)))
                return ok, "ok" if ok else "press_key failed", {"ok": ok}
            if method == "type_text":
                ok = cap.remote_type_text(p["text"], delay_ms=int(p.get("delay_ms", 20)))
                return ok, "ok" if ok else "type_text failed", {"ok": ok}
            if method == "goto":
                ok = cap.goto_url(p["url"])
                return ok, "ok" if ok else "goto failed", {"url": cap.get_current_url()}
            if method == "reload":
                ok = cap.reload_page()
                return ok, "ok" if ok else "reload failed", {"url": cap.get_current_url()}
            if method == "llm_locate_prompt":
                shot = cap.capture_jpeg(quality=85)
                if not shot:
                    return False, "截图失败", None
                res = self.llm_vision.locate_by_prompt(str(p.get("prompt", "")), shot)
                return True, "ok", res.to_dict(cap.width, cap.height)
            if method == "llm_analyze":
                shot = cap.capture_jpeg(quality=85)
                if not shot:
                    return False, "截图失败", None
                ans = self.llm_vision.analyze_screen(shot, str(p.get("question", "")))
                return True, "ok", ans
            return False, f"Unknown operator method: {method}", None
        except Exception as e:
            return False, str(e), None

    def vision_locate(
        self,
        *,
        prompt: str = "",
        template_name: str = "",
        template_base64: str = "",
    ) -> dict[str, Any]:
        cap = self._browser_capture
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")
        shot = cap.capture_jpeg(quality=85)
        if not shot:
            raise RuntimeError("无法获取当前浏览器截图")

        if template_base64:
            import base64

            tpl_bytes = base64.b64decode(template_base64)
            res = self.llm_vision.locate(tpl_bytes, shot, description=prompt, label=template_name or "api_template")
            return res.to_dict(cap.width, cap.height)

        if template_name:
            tpl_path = Path("assets") / "images" / f"{template_name}.png"
            if not tpl_path.is_file():
                tpl_path = Path(template_name)
            if tpl_path.is_file():
                res = self.llm_vision.locate(
                    tpl_path.read_bytes(), shot, description=prompt or template_name, label=template_name
                )
                return res.to_dict(cap.width, cap.height)

        if not prompt:
            raise ValueError("必须提供 prompt、template_name 或 template_base64")
        res = self.llm_vision.locate_by_prompt(prompt, shot, label="api_prompt")
        return res.to_dict(cap.width, cap.height)

    def vision_analyze(self, question: str) -> dict[str, Any]:
        cap = self._browser_capture
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器未启动")
        shot = cap.capture_jpeg(quality=85)
        if not shot:
            raise RuntimeError("无法获取当前浏览器截图")
        return self.llm_vision.analyze_screen(shot, question)

    def get_system_info(self) -> dict[str, Any]:
        settings = self.settings_store.get()
        worker_alive = self._is_worker_proc_alive()
        return {
            "plugin_version": PLUGIN_VERSION,
            "platform": sys.platform,
            "python": platform.python_version(),
            "pid": os.getpid(),
            "ok_initialized": self._ok_instance is not None,
            "transport_mode": normalize_transport_mode((settings.get("cloud") or {}).get("transport_mode")),
            "active_transport_mode": self._active_transport_mode,
            "worker_isolated": self._should_isolate_task_worker(),
            "worker_pid": self._worker_proc.pid if (worker_alive and self._worker_proc is not None) else None,
            "cloud": self.get_cloud_status(live=False),
            "task": self.get_task_status(),
            "llm_vision_enabled": self.llm_vision.enabled,
            "llm_vision_model": self.llm_vision.model,
            "scheduler": settings.get("scheduler"),
        }

    def shutdown(self) -> None:
        logger.info("Shutting down HeadlessRuntime...")
        self.exit_event.set()
        self.stop_tasks()
        self.stop_browser()
        self.shutdown_ok()
        if self._hooks_installed:
            uninstall_hooks()
            self._hooks_installed = False
        release_posix_mutex()
