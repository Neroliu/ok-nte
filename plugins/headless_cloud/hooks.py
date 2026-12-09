"""Reversible runtime hooks wiring the headless cloud plugin into ok-script 3.x & ok-nte.

Zero upstream files are modified. Hooks are only active when started via ``main_headless.py``
and can be cleanly restored with ``uninstall_hooks()``.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import ServerMaintenanceError
from plugins.headless_cloud.browser_interaction import NteBrowserInteraction
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

logger = logging.getLogger("headless_cloud.hooks")

_ORIGINALS: dict[tuple[Any, str], Any] = {}
_ACTIVE = False
_ACTIVE_CAPTURE_GETTER: Callable[[], HeadlessBrowserCaptureMethod | None] | None = None


def _patch(obj: Any, attr: str, replacement: Any) -> None:
    key = (obj, attr)
    if key not in _ORIGINALS:
        _ORIGINALS[key] = getattr(obj, attr)
    setattr(obj, attr, replacement)


def uninstall_hooks() -> None:
    """Restore every monkey-patched attribute to its exact original object."""
    global _ACTIVE, _ACTIVE_CAPTURE_GETTER
    for (obj, attr), orig in list(_ORIGINALS.items()):
        try:
            setattr(obj, attr, orig)
        except Exception:
            pass
    _ORIGINALS.clear()
    _ACTIVE = False
    _ACTIVE_CAPTURE_GETTER = None
    logger.debug("Uninstalled headless cloud runtime hooks.")


def are_hooks_installed() -> bool:
    return _ACTIVE


def _get_active_capture() -> HeadlessBrowserCaptureMethod | None:
    if _ACTIVE_CAPTURE_GETTER is not None:
        try:
            cap = _ACTIVE_CAPTURE_GETTER()
            if cap is not None:
                return cap
        except Exception:
            pass
    try:
        from ok import og

        cm = getattr(getattr(og, "device_manager", None), "capture_method", None)
        if isinstance(cm, HeadlessBrowserCaptureMethod):
            return cm
    except Exception:
        pass
    return None


def install_non_gui_upstream_patches() -> list[str]:
    """Selectively install non-GUI startup patches from ok-nte's src/patches/."""
    applied: list[str] = []
    for mod_name, fn_name in (("src.patches.i18n_patch", "install_i18n_patch"),):
        try:
            mod = __import__(mod_name, fromlist=[fn_name])
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                fn()
                applied.append(fn_name)
        except Exception as e:
            logger.debug("Skipped optional upstream patch %s.%s: %s", mod_name, fn_name, e)
    return applied


def install_hooks(
    *,
    maintenance_checker: Callable[[list[Any], Any], str | None] | None = None,
    on_maintenance: Callable[[ServerMaintenanceError], None] | None = None,
    llm_vision_getter: Callable[[], Any] | None = None,
    on_browser_created: Callable[[HeadlessBrowserCaptureMethod], None] | None = None,
    capture_getter: Callable[[], HeadlessBrowserCaptureMethod | None] | None = None,
    browser_exit_event: Any = None,
) -> dict[str, bool]:
    """Install all zero-invasion runtime hooks into ok-script 3.x and ok-nte."""
    global _ACTIVE, _ACTIVE_CAPTURE_GETTER
    _ACTIVE_CAPTURE_GETTER = capture_getter
    installed: dict[str, bool] = {}

    # 0. Redirect USER_DATA_DIR if OKNTE_USER_DATA_DIR is set (e.g. CloudGameManager isolated data dir)
    custom_user_data = (os.environ.get("OKNTE_USER_DATA_DIR") or "").strip()
    if custom_user_data:
        try:
            import src.runtime.paths as nte_paths

            ud = Path(custom_user_data)
            ud.mkdir(parents=True, exist_ok=True)
            _patch(nte_paths, "USER_DATA_DIR", ud)
            installed["user_data_dir"] = True
        except Exception as e:
            logger.debug("Skipping USER_DATA_DIR hook: %s", e)
            installed["user_data_dir"] = False

    # 1. Linux process mutex, shortcut, and screenshot font guards in ok-script
    if sys.platform != "win32":
        try:
            import ok.util.process as ok_process
            from plugins.headless_cloud.win32_compat import posix_check_mutex

            _patch(ok_process, "check_mutex", posix_check_mutex)
            installed["posix_mutex"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.process hook: %s", e)
            installed["posix_mutex"] = False

        try:
            import ok.util.shortcut as ok_shortcut

            _patch(ok_shortcut, "create_app_shortcut", lambda *a, **kw: None)
            installed["shortcut_noop"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.shortcut hook: %s", e)
            installed["shortcut_noop"] = False

        try:
            import ok.core.screenshot as ok_screenshot

            orig_find_font = getattr(ok_screenshot, "find_first_existing_file", None)
            if callable(orig_find_font):
                def _safe_find_first_existing_file(filenames: Any, directory: Any) -> str:
                    found = orig_find_font(filenames, directory)
                    return str(found) if found else ""

                _patch(ok_screenshot, "find_first_existing_file", _safe_find_first_existing_file)
                installed["screenshot_font_guard"] = True
        except Exception as e:
            logger.debug("Skipping ok.core.screenshot font guard: %s", e)
            installed["screenshot_font_guard"] = False

    # 2. DeviceManager headless browser registration & NteBrowserInteraction instantiation
    try:
        from ok.device.DeviceManager import DeviceManager

        orig_do_start = DeviceManager.do_start

        def _headless_update_browser_device(self_dm: Any) -> None:
            if not self_dm.browser_config:
                return
            width, height = self_dm.browser_config.get("resolution", (1920, 1080))
            nick = self_dm.browser_config.get("nick", "云·异环 (Headless)")
            connected = False
            if isinstance(self_dm.capture_method, HeadlessBrowserCaptureMethod):
                connected = self_dm.capture_method.connected()
            self_dm.device_dict["browser"] = {
                "address": self_dm.browser_config.get("url"),
                "imei": "browser",
                "device": "browser",
                "nick": nick,
                "width": width,
                "height": height,
                "connected": connected,
                "resolution": f"{width}x{height}",
            }

        def _headless_do_start(self_dm: Any, notify: bool = True) -> Any:
            preferred = self_dm.get_preferred_device()
            if preferred is None and "browser" in self_dm.device_dict:
                self_dm.config["preferred"] = "browser"
                preferred = self_dm.device_dict["browser"]

            if preferred and preferred.get("device") == "browser":
                if not isinstance(self_dm.capture_method, HeadlessBrowserCaptureMethod):
                    if self_dm.capture_method is not None:
                        try:
                            self_dm.capture_method.close()
                        except Exception:
                            pass
                    capture = HeadlessBrowserCaptureMethod(
                        self_dm.browser_config,
                        browser_exit_event if browser_exit_event is not None else self_dm.exit_event,
                        global_config=self_dm.global_config,
                    )
                    self_dm.capture_method = capture
                    if on_browser_created is not None:
                        on_browser_created(capture)
                if not isinstance(self_dm.interaction, NteBrowserInteraction):
                    self_dm.interaction = NteBrowserInteraction(self_dm.capture_method)
                if not self_dm.capture_method.connected():
                    self_dm.capture_method.start_browser()
                preferred["connected"] = self_dm.capture_method.connected()
                if notify:
                    try:
                        from ok.core.events import communicate

                        communicate.adb_devices.emit(True)
                    except Exception:
                        pass
                return None
            return orig_do_start(self_dm, notify=notify)

        _patch(DeviceManager, "update_browser_device", _headless_update_browser_device)
        _patch(DeviceManager, "do_start", _headless_do_start)
        installed["device_manager"] = True
    except Exception as e:
        logger.debug("Skipping DeviceManager hook: %s", e)
        installed["device_manager"] = False

    # 2b. StartController.check_device_error: auto-start HeadlessBrowserCaptureMethod
    try:
        from ok.core.start_controller import StartController

        orig_check_device_error = StartController.check_device_error

        def _headless_check_device_error(self_sc: Any) -> Any:
            from ok import og

            cm = getattr(getattr(og, "device_manager", None), "capture_method", None)
            if isinstance(cm, HeadlessBrowserCaptureMethod) and not cm.connected():
                cm.start_browser()
            return orig_check_device_error(self_sc)

        _patch(StartController, "check_device_error", _headless_check_device_error)
        installed["start_controller"] = True
    except Exception as e:
        logger.debug("Skipping StartController hook: %s", e)
        installed["start_controller"] = False

    # 3. BaseNTETask & OgMixin headless browser hooks: relative mouse delta, foreground & bring_to_front
    try:
        from src.tasks.BaseNTETask import BaseNTETask

        orig_move_rel = BaseNTETask.move_mouse_relative

        def _browser_move_mouse_relative(self_task: Any, dx: int, dy: int) -> Any:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                return cap.remote_mouse_delta(int(dx), int(dy))
            return orig_move_rel(self_task, dx, dy)

        _patch(BaseNTETask, "move_mouse_relative", _browser_move_mouse_relative)
        installed["nte_mouse_delta"] = True
    except Exception as e:
        logger.debug("Skipping BaseNTETask.move_mouse_relative hook: %s", e)
        installed["nte_mouse_delta"] = False

    try:
        from src.tasks.mixin.OgMixin import OgMixin

        orig_is_fg = OgMixin.is_foreground
        orig_bring_front = OgMixin.bring_to_front

        def _browser_is_foreground(self_task: Any) -> bool:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                return True
            return bool(orig_is_fg(self_task))

        def _browser_bring_to_front(self_task: Any, after_sleep: float = 0) -> None:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                cap.focus_game_surface()
                if after_sleep > 0:
                    self_task.sleep(after_sleep)
                return
            orig_bring_front(self_task, after_sleep=after_sleep)

        _patch(OgMixin, "is_foreground", _browser_is_foreground)
        _patch(OgMixin, "bring_to_front", _browser_bring_to_front)
        installed["nte_foreground"] = True
    except Exception as e:
        logger.debug("Skipping OgMixin foreground hook: %s", e)
        installed["nte_foreground"] = False

    # 4. RuntimeServices Linux sound loopback guard (avoid noise/crash on headless Linux without WASAPI)
    if sys.platform != "win32":
        try:
            from src.runtime.services import RuntimeServices

            _patch(RuntimeServices, "_init_sound_context", lambda self_rs: None)
            installed["nte_sound_noop"] = True
        except Exception as e:
            logger.debug("Skipping RuntimeServices sound hook: %s", e)
            installed["nte_sound_noop"] = False

        try:
            from src.game_window import GameWindowMonitor

            _patch(GameWindowMonitor, "_watch_browser", lambda self_gwm, _ev: None)
            installed["nte_game_window_monitor"] = True
        except Exception as e:
            logger.debug("Skipping GameWindowMonitor hook: %s", e)
            installed["nte_game_window_monitor"] = False

    # 5. In-game OCR maintenance guard on OCR.ocr
    if maintenance_checker is not None:
        try:
            from ok.task.task import OCR

            orig_ocr = OCR.ocr

            def _maintenance_guarded_ocr(self_ocr: Any, *args: Any, **kwargs: Any) -> Any:
                boxes = orig_ocr(self_ocr, *args, **kwargs)
                if boxes:
                    matched = maintenance_checker(boxes, self_ocr)
                    if matched:
                        err = ServerMaintenanceError("检测到游戏内服务器维护提示", detail=matched)
                        if on_maintenance is not None:
                            on_maintenance(err)
                        raise err
                return boxes

            _patch(OCR, "ocr", _maintenance_guarded_ocr)
            installed["ocr_maintenance_guard"] = True
        except Exception as e:
            logger.debug("Skipping OCR maintenance guard hook: %s", e)
            installed["ocr_maintenance_guard"] = False

    # 6. Optional rate-limited LLM Vision fallback on required FindFeature.wait_feature timeout
    if llm_vision_getter is not None:
        try:
            from ok.feature.Box import Box
            from ok.task.task import FindFeature

            orig_wait_feature = _ORIGINALS.get((FindFeature, "wait_feature"), FindFeature.wait_feature)

            def _llm_enhanced_wait_feature(
                self_ff: Any,
                feature: Any,
                horizontal_variance: float = 0,
                vertical_variance: float = 0,
                threshold: float = 0,
                time_out: float = 0,
                pre_action: Any = None,
                post_action: Any = None,
                use_gray_scale: bool = False,
                box: Any = None,
                raise_if_not_found: bool = False,
                canny_lower: int = 0,
                canny_higher: int = 0,
                settle_time: float = -1,
                frame_processor: Any = None,
                target_height: int = 0,
            ) -> Any:
                found = orig_wait_feature(
                    self_ff,
                    feature,
                    horizontal_variance=horizontal_variance,
                    vertical_variance=vertical_variance,
                    threshold=threshold,
                    time_out=time_out,
                    pre_action=pre_action,
                    post_action=post_action,
                    use_gray_scale=use_gray_scale,
                    box=box,
                    raise_if_not_found=False,
                    canny_lower=canny_lower,
                    canny_higher=canny_higher,
                    settle_time=settle_time,
                    frame_processor=frame_processor,
                    target_height=target_height,
                )
                if found is not None:
                    return found

                vision = llm_vision_getter()
                if raise_if_not_found and vision is not None and isinstance(feature, str) and time_out >= 1.0:
                    if getattr(vision, "enabled", False) and getattr(vision, "fallback_enabled", False):
                        try:
                            cap = _get_active_capture()
                            if cap is not None and cap.connected():
                                shot = cap.capture_jpeg(quality=85)
                                if shot:
                                    res = vision.locate_by_prompt(feature, shot, label=f"fallback:{feature}")
                                    if res.found and res.confidence >= float(getattr(vision, "min_confidence", 0.7)):
                                        px = int(res.x * cap.width)
                                        py = int(res.y * cap.height)
                                        bw = max(20, int(res.width * cap.width))
                                        bh = max(20, int(res.height * cap.height))
                                        return Box(
                                            max(0, px - bw // 2),
                                            max(0, py - bh // 2),
                                            bw,
                                            bh,
                                            confidence=res.confidence,
                                            name=feature,
                                        )
                        except Exception as llm_err:
                            logger.debug("LLM fallback locate failed for %s: %s", feature, llm_err)

                if raise_if_not_found:
                    from ok.task.exceptions import WaitFailedException

                    raise WaitFailedException(f"wait_feature timeout: {feature}")
                return None

            _patch(FindFeature, "wait_feature", _llm_enhanced_wait_feature)
            installed["llm_wait_feature"] = True
        except Exception as e:
            logger.debug("Skipping FindFeature LLM fallback hook: %s", e)
            installed["llm_wait_feature"] = False

    _ACTIVE = True
    return installed
