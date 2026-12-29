"""Reversible runtime hooks wiring the headless cloud plugin into ok-script 3.x & ok-nte.

Zero upstream files are modified. Hooks are only active when started via ``main_headless.py``
and can be cleanly restored with ``uninstall_hooks()``.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import ServerMaintenanceError
from plugins.headless_cloud.browser_interaction import NteBrowserInteraction
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
from plugins.headless_cloud.native_stream import (
    NativeStreamAudioCaptureSource,
    NativeStreamCaptureMethod,
    NativeStreamInteraction,
)

logger = logging.getLogger("headless_cloud.hooks")

_ORIGINALS: dict[tuple[Any, str], Any] = {}
_ACTIVE = False
_ACTIVE_CAPTURE_GETTER: Callable[[], HeadlessBrowserCaptureMethod | NativeStreamCaptureMethod | None] | None = None
_ORIG_CV2_THREADS: int | None = None
_ABORT_DOMAIN_EXITED = object()
_OPPOSITE_DIRECTION: dict[str, str] = {"w": "s", "s": "w", "a": "d", "d": "a"}

COMBAT_STALL_DIAG_THRESHOLD_SEC = 10.0
COMBAT_STALL_DIAG_COOLDOWN_SEC = 30.0
COMBAT_STALL_GAP_RESET_SEC = 3.0
MAX_COMBAT_STALL_SCREENSHOTS = 5
MAX_CLAIM_MISS_SCREENSHOTS = 5

OPENVINO_HEADLESS_SYNC_TIMEOUT_SEC = 6.0
OPENVINO_MAX_CONSECUTIVE_SYNC_TIMEOUTS = 5
HEADLESS_TARGET_ROI_TOP = 0.02
HEADLESS_TARGET_ENEMY_TIMEOUT_SEC = 16.0
HEADLESS_TARGET_ENEMY_TURN_WALL_CAP_SEC = 12.0
HEADLESS_TARGET_ENEMY_SOUND_PAUSE_CAP_SEC = 6.0
HEADLESS_TARGET_ENEMY_MIN_ATTEMPTS = 2
HEADLESS_TARGET_ENEMY_MAX_ATTEMPTS = 20
HEADLESS_TARGET_ENEMY_POST_CLICK_SLEEP_SEC = 0.35
HEADLESS_TRY_ENTER_TARGET_INTERVAL_SEC = 2.0
HEADLESS_WALK_RELOCK_INTERVAL_SEC = 2.0
HEADLESS_COMBAT_ONCE_RECOVERY_DELAY_SEC = 3.0
HEADLESS_COMBAT_ONCE_RECOVERY_INTERVAL_SEC = 4.0
HEADLESS_COMBAT_ONCE_UNWEDGE_HOLD_SEC = 0.3
HEADLESS_COMBAT_UNCERTAIN_MIN_SEC = 2.5
HEADLESS_COMBAT_UNCERTAIN_LATENCY_MULT = 1.8
HEADLESS_SKILL_TIME_OUT_SEC = 25.0
HEADLESS_ANOMALY_COMBAT_REENTRY_MAX = 1
HEADLESS_CLAIM_WAIT_TIMEOUT_SEC = 10.0
HEADLESS_CLAIM_INTERACT_INTERVAL_SEC = 1.2
HEADLESS_CLAIM_PULSE_MIN_SEC = 0.25
HEADLESS_CLAIM_PULSE_MAX_SEC = 0.45
HEADLESS_CLAIM_PULSE_YIELD_SEC = 0.06
HEADLESS_CLAIM_WALK_TIMEOUT_SEC = 28.0
HEADLESS_CLAIM_STEPBACK_MAX_PULSES = 3
HEADLESS_CLAIM_STEPBACK_HOLD_SEC = 0.25
HEADLESS_CLAIM_LALT_FALLBACK_AFTER_F = 2
HEADLESS_MAP_TELEPORT_TIMEOUT_SEC = 10.0
HEADLESS_OPEN_MAP_KEY_INTERVAL_SEC = 5.0
HEADLESS_EXIT_ANOMALY_CONFIRM_BOX = (0.50, 0.60, 0.72, 0.72)
HEADLESS_EXIT_ANOMALY_MODAL_OCR_BOX = (0.32, 0.28, 0.68, 0.56)
HEADLESS_EXIT_ANOMALY_BTN_OCR_BOX = (0.50, 0.61, 0.71, 0.71)
HEADLESS_EXIT_ANOMALY_BTN_FALLBACK_POS = (0.603, 0.659)
HEADLESS_EXIT_ANOMALY_CONFIRM_TIMEOUT_SEC = 3.0
HEADLESS_EXIT_ANOMALY_TIMEOUT_SEC = 35.0
HEADLESS_EXIT_ANOMALY_MIN_CYCLES = 2
HEADLESS_EXIT_MASK_FALLBACK_THRESHOLD = 0.50
HEADLESS_EXIT_GRAY_FALLBACK_THRESHOLD = 0.52
HEADLESS_DOMAIN_EXIT_CONFIRM_SLEEP_SEC = 0.15
HEADLESS_FURNITURE_PANEL_CONFIRM_TIMEOUT_SEC = 2.5
HEADLESS_FURNITURE_PANEL_SETTLE_SEC = 0.35
HEADLESS_CINEMA_DIALOG_CLICK_INTERVAL_SEC = 1.0
HEADLESS_CINEMA_DIALOG_PLAIN_CLICKS = 2
HEADLESS_CINEMA_EXIT_ICON_POS = (0.028, 0.052)
HEADLESS_CINEMA_EXIT_LALT_SETTLE_SEC = 0.35
HEADLESS_CINEMA_EXIT_HOVER_SETTLE_SEC = 0.18
HEADLESS_CINEMA_EXIT_CLICK_HOLD_SEC = 0.08
HEADLESS_CINEMA_EXIT_POST_CLICK_SEC = 0.20
HEADLESS_CINEMA_EXIT_RECOVERY_TIMEOUT_SEC = 25.0
HEADLESS_CINEMA_IS_MAIN_ESCAPE_DELAY_SEC = 2.0
HEADLESS_CINEMA_SELECTABLE_GREEN_COLOR = {
    "r": (38, 86),
    "g": (170, 222),
    "b": (140, 190),
}
HEADLESS_MAMMON_DISABLED_BTN_V_P90_MAX = 150.0
HEADLESS_FOUNTAIN_CLIMB_CHECK_INTERVAL_SEC = 1.0
HEADLESS_FOUNTAIN_CLIMB_MAX_RECOVERIES = 6
HEADLESS_FOUNTAIN_CLIMB_WHITE_RATIO_MIN = 0.025
HEADLESS_FOUNTAIN_STALL_CHECK_SEC = 3.5
HEADLESS_FOUNTAIN_STALL_MAX_RECOVERIES = 4
HEADLESS_FOUNTAIN_STALL_DIFF_MAX = 5.0
HEADLESS_FOUNTAIN_MINIMAP_STALL_DIFF_MAX = 1.8
HEADLESS_DIALOG_ESCAPE_DELAY_SEC = 4.0
HEADLESS_DIALOG_ESCAPE_INTERVAL_SEC = 2.5
HEADLESS_DIALOG_STUCK_GAP_RESET_SEC = 6.0
HEADLESS_DIALOG_ICON_FALLBACK_BOX = (0.844922, 0.047222, 0.975, 0.074306)
HEADLESS_DIALOG_OPTION_OCR_BOX = (0.685, 0.51, 0.96, 0.82)
HEADLESS_DIALOG_OPTION_ICON_BOX = (0.6887, 0.5160, 0.7121, 0.7764)
MAX_MAMMON_ENTRY_MISS_SCREENSHOTS = 5
_LEAVE_DIALOG_RE = re.compile(r"离开")
_EXIT_ANOMALY_MODAL_RE = re.compile(r"确认退出|是否退出异象空间|退出异象空间")
_CONFIRM_TEXT_RE = re.compile(r"确认")


def _task_now(task: Any) -> float:
    """Return task monotonic clock time when available, else time.monotonic()."""
    clock_obj = getattr(task, "clock", None)
    now_fn = getattr(clock_obj, "now", None)
    if callable(now_fn):
        try:
            return float(now_fn())
        except Exception:
            pass
    return time.monotonic()


def _lalt_click(task: Any, x_or_box: Any, y: float = -1) -> bool:
    """Hold Left-Alt to unlock the in-game cursor and click a screen ratio or Box."""
    send_down = getattr(task, "send_key_down", None)
    send_up = getattr(task, "send_key_up", None)
    click_fn = getattr(task, "click", None)
    sleep_fn = getattr(task, "sleep", None)
    if not (callable(send_down) and callable(send_up) and callable(click_fn)):
        return False

    def _do() -> None:
        try:
            send_down("lalt")
            if callable(sleep_fn):
                sleep_fn(0.1)
            else:
                time.sleep(0.1)
            if y != -1:
                click_fn(x_or_box, y, move=True)
            else:
                click_fn(x_or_box, move=True)
            if callable(sleep_fn):
                sleep_fn(0.1)
            else:
                time.sleep(0.1)
        finally:
            try:
                send_up("lalt")
            except Exception:
                pass

    operate_fn = getattr(task, "operate", None)
    if callable(operate_fn):
        operate_fn(_do, block=True)
    else:
        _do()
    return True


def _is_in_cinema_theater(task: Any) -> bool:
    """Return True when stuck inside the cinema theater (not in team, top-left exit door visible).

    Inside NTE's cinema theater, ``is_in_team()`` is False, pressing ESC toggles the Phone menu
    instead of exiting, and the top-left exit door icon matches ``find_exit()`` (``exit_2``).
    """
    is_in_team = getattr(task, "is_in_team", None)
    find_exit = getattr(task, "find_exit", None)
    if not (callable(is_in_team) and callable(find_exit)):
        return False
    try:
        if is_in_team():
            return False
        if _is_in_npc_dialog(task):
            return False
        return bool(find_exit())
    except Exception as exc:
        logger.debug("Cinema theater state check skipped: %s", exc)
        return False


def _click_cinema_exit_icon(task: Any, *, step: int = 1) -> str:
    """Click the cinema theater top-left exit door icon with cloud-RTT-safe LALT hold & hover."""
    if _is_exit_anomaly_modal(task):
        acted = _click_exit_anomaly_confirm(task)
        if acted:
            return acted

    target_box = None
    find_exit = getattr(task, "find_exit", None)
    if callable(find_exit):
        try:
            target_box = find_exit()
        except Exception:
            target_box = None

    use_direct = (int(step) % 3) == 0
    if use_direct:
        op_click = getattr(task, "operate_click", None)
        click_fn = getattr(task, "click", None)
        if callable(op_click):
            if target_box is not None:
                op_click(target_box, down_time=HEADLESS_CINEMA_EXIT_CLICK_HOLD_SEC)
            else:
                op_click(*HEADLESS_CINEMA_EXIT_ICON_POS, down_time=HEADLESS_CINEMA_EXIT_CLICK_HOLD_SEC)
            return "cinema_exit_direct_click"
        if callable(click_fn):
            if target_box is not None:
                click_fn(target_box, move=True, down_time=HEADLESS_CINEMA_EXIT_CLICK_HOLD_SEC)
            else:
                click_fn(*HEADLESS_CINEMA_EXIT_ICON_POS, move=True, down_time=HEADLESS_CINEMA_EXIT_CLICK_HOLD_SEC)
            return "cinema_exit_direct_click"
        return ""

    send_down = getattr(task, "send_key_down", None)
    send_up = getattr(task, "send_key_up", None)
    click_fn = getattr(task, "click", None)
    sleep_fn = getattr(task, "sleep", None)
    if not (callable(send_down) and callable(send_up) and callable(click_fn)):
        return ""

    def _sleep(sec: float) -> None:
        if callable(sleep_fn):
            sleep_fn(sec)
        else:
            time.sleep(sec)

    inter = getattr(getattr(getattr(task, "executor", None), "device_manager", None), "interaction", None)
    if inter is None:
        inter = getattr(getattr(task, "executor", None), "interaction", None)
    move_fn = getattr(inter, "move", None) if inter is not None else None

    def _resolve_px() -> tuple[int, int]:
        if target_box is not None and hasattr(target_box, "x") and hasattr(target_box, "y"):
            cx = int(round(float(target_box.x) + float(getattr(target_box, "width", 0)) / 2.0))
            cy = int(round(float(target_box.y) + float(getattr(target_box, "height", 0)) / 2.0))
            return cx, cy
        w = int(getattr(task, "width", 1920) or 1920)
        h = int(getattr(task, "height", 1080) or 1080)
        return int(round(HEADLESS_CINEMA_EXIT_ICON_POS[0] * w)), int(round(HEADLESS_CINEMA_EXIT_ICON_POS[1] * h))

    def _do() -> None:
        try:
            send_down("lalt")
            _sleep(HEADLESS_CINEMA_EXIT_LALT_SETTLE_SEC)
            if callable(move_fn):
                px, py = _resolve_px()
                try:
                    move_fn(px, py)
                    _sleep(HEADLESS_CINEMA_EXIT_HOVER_SETTLE_SEC)
                except Exception:
                    pass
            if target_box is not None:
                click_fn(target_box, move=True, down_time=HEADLESS_CINEMA_EXIT_CLICK_HOLD_SEC)
            else:
                click_fn(*HEADLESS_CINEMA_EXIT_ICON_POS, move=True, down_time=HEADLESS_CINEMA_EXIT_CLICK_HOLD_SEC)
            _sleep(HEADLESS_CINEMA_EXIT_POST_CLICK_SEC)
        finally:
            try:
                send_up("lalt")
            except Exception:
                pass

    operate_fn = getattr(task, "operate", None)
    if callable(operate_fn):
        operate_fn(_do, block=True)
    else:
        _do()
    return "cinema_exit_lalt_hover_click"


def _is_in_npc_dialog(task: Any) -> bool:
    """Return True when the current frame displays the NTE NPC dialogue top-right icons."""
    find_one = getattr(task, "find_one", None)
    if not callable(find_one):
        return False
    try:
        from src.Labels import Labels
    except Exception:
        return False

    dialog_box = None
    pos = getattr(task, "pos", None)
    screen = getattr(pos, "screen", None)
    dialog_icon = getattr(screen, "dialog_icon", None)
    if dialog_icon is not None and callable(getattr(dialog_icon, "to_box", None)):
        try:
            dialog_box = dialog_icon.to_box()
        except Exception:
            dialog_box = None
    if dialog_box is None:
        box_of_screen = getattr(task, "box_of_screen", None)
        if callable(box_of_screen):
            try:
                dialog_box = box_of_screen(*HEADLESS_DIALOG_ICON_FALLBACK_BOX)
            except Exception:
                dialog_box = None

    if dialog_box is not None:
        try:
            if find_one(Labels.dialog_history, threshold=0.8, box=dialog_box):
                return True
        except Exception as exc:
            logger.debug("NPC dialog_history check skipped: %s", exc)

    try:
        if find_one(Labels.auto_play):
            return True
    except Exception as exc:
        logger.debug("NPC auto_play check skipped: %s", exc)

    return False


def _try_escape_npc_dialog(task: Any, *, step: int = 1) -> str:
    """Attempt one bounded action to exit an NPC dialogue where ESC has no effect."""
    try:
        from src.Labels import Labels
    except Exception:
        return ""

    target_box = None
    source = ""

    ocr_fn = getattr(task, "ocr", None)
    box_of_screen = getattr(task, "box_of_screen", None)
    if callable(ocr_fn) and callable(box_of_screen):
        try:
            ocr_box = box_of_screen(*HEADLESS_DIALOG_OPTION_OCR_BOX, name="headless_dialog_options")
            matches = ocr_fn(box=ocr_box, match=_LEAVE_DIALOG_RE)
            if matches:
                target_box = matches[-1]
                source = "leave_ocr"
        except Exception as exc:
            logger.debug("NPC dialog '离开' OCR check skipped: %s", exc)

    if target_box is None:
        find_feature = getattr(task, "find_feature", None)
        if callable(find_feature) and callable(box_of_screen):
            try:
                opt_box = box_of_screen(*HEADLESS_DIALOG_OPTION_ICON_BOX)
                boxes = find_feature(Labels.dialog_history, box=opt_box, threshold=0.6)
                if boxes:
                    boxes_sorted = sorted(boxes, key=lambda b: getattr(b, "y", 0))
                    target_box = boxes_sorted[-1]
                    source = "bottom_option"
            except Exception as exc:
                logger.debug("NPC dialog bottom-option icon check skipped: %s", exc)

    if target_box is not None:
        use_lalt = (int(step) % 2) == 1
        if use_lalt and _lalt_click(task, target_box):
            return f"{source}_lalt"
        op_click = getattr(task, "operate_click", None)
        if callable(op_click):
            op_click(target_box)
            return f"{source}_click"
        click_fn = getattr(task, "click", None)
        if callable(click_fn):
            click_fn(target_box, move=True)
            return f"{source}_click"
        return ""

    find_one = getattr(task, "find_one", None)
    send_key = getattr(task, "send_key", None)
    if callable(find_one) and callable(send_key):
        try:
            if find_one(Labels.dialog_click, threshold=0.8, vertical_variance=0.02):
                send_key("space", after_sleep=0.1)
                return "space_advance"
        except Exception as exc:
            logger.debug("NPC dialog space-advance check skipped: %s", exc)

    return ""


def _is_exit_anomaly_modal(task: Any) -> bool:
    """Return True when the in-game '确认退出 / 是否退出异象空间?' modal is displayed."""
    ocr_fn = getattr(task, "ocr", None)
    box_of_screen = getattr(task, "box_of_screen", None)
    if not (callable(ocr_fn) and callable(box_of_screen)):
        return False
    try:
        modal_box = box_of_screen(*HEADLESS_EXIT_ANOMALY_MODAL_OCR_BOX, name="headless_exit_anomaly_modal")
        matches = ocr_fn(box=modal_box, match=_EXIT_ANOMALY_MODAL_RE)
        return any(
            _EXIT_ANOMALY_MODAL_RE.search(str(getattr(m, "name", "") or ""))
            for m in (matches or ())
        )
    except Exception as exc:
        logger.debug("Exit-anomaly modal OCR check skipped: %s", exc)
        return False


def _click_exit_anomaly_confirm(task: Any) -> str:
    """Click the '确认' button on the exit-anomaly confirmation modal."""
    box_of_screen = getattr(task, "box_of_screen", None)
    find_confirm = getattr(task, "find_confirm", None)
    operate_click = getattr(task, "operate_click", None)
    click_fn = getattr(task, "click", None)

    def _do_click(target: Any, y: float = -1) -> bool:
        if callable(operate_click):
            if y != -1:
                operate_click(target, y)
            else:
                operate_click(target)
            return True
        if callable(click_fn):
            if y != -1:
                click_fn(target, y, move=True)
            else:
                click_fn(target, move=True)
            return True
        return False

    if callable(find_confirm) and callable(box_of_screen):
        try:
            cbox = box_of_screen(*HEADLESS_EXIT_ANOMALY_CONFIRM_BOX, hcenter=True)
            btn = find_confirm(box=cbox)
            if btn and _do_click(btn):
                return "exit_modal_confirm_btn"
        except Exception as exc:
            logger.debug("Exit-anomaly find_confirm check skipped: %s", exc)

    ocr_fn = getattr(task, "ocr", None)
    if callable(ocr_fn) and callable(box_of_screen):
        try:
            btn_box = box_of_screen(*HEADLESS_EXIT_ANOMALY_BTN_OCR_BOX, name="headless_exit_confirm_ocr")
            matches = ocr_fn(box=btn_box, match=_CONFIRM_TEXT_RE)
            filtered = [
                m
                for m in (matches or ())
                if _CONFIRM_TEXT_RE.search(str(getattr(m, "name", "") or ""))
            ]
            if filtered and _do_click(filtered[-1]):
                return "exit_modal_confirm_ocr"
        except Exception as exc:
            logger.debug("Exit-anomaly confirm OCR check skipped: %s", exc)

    if _do_click(*HEADLESS_EXIT_ANOMALY_BTN_FALLBACK_POS):
        return "exit_modal_confirm_fallback"
    return ""


def _is_mammon_challenge_disabled(task: Any) -> bool:
    """Return True when still on the 赋能总览 page and 玛门's 挑战 button is dimmed/completed today.

    Verified on live screenshots: an active yellow/pink button has HSV V_p90 ~ 230-248,
    whereas a completed/disabled 玛门 挑战 button has V_p90 ~ 97 (< 150).
    """
    frame = getattr(task, "frame", None)
    if frame is None or not hasattr(frame, "shape") or len(frame.shape) < 3:
        return False
    ocr_fn = getattr(task, "ocr", None)
    box_of_screen = getattr(task, "box_of_screen", None)
    if not (callable(ocr_fn) and callable(box_of_screen)):
        return False
    try:
        panel_box = box_of_screen(0.65, 0.20, 0.99, 0.96, name="headless_mammon_disabled_check")
        texts = [
            str(getattr(item, "name", "") or "").strip()
            for item in (ocr_fn(box=panel_box) or [])
        ]
        joined = " ".join(texts)
        if "玛门" not in joined or "挑战" not in joined:
            return False

        import cv2
        import numpy as np

        h, w = int(frame.shape[0]), int(frame.shape[1])
        if h <= 0 or w <= 0:
            return False
        row_cy = float(getattr(task, "_headless_mammon_row_y", 0.300) or 0.300)
        y1 = max(0, min(h - 1, int((row_cy - 0.015) * h)))
        y2 = max(y1 + 1, min(h, int((row_cy + 0.015) * h)))
        x1 = max(0, min(w - 1, int(0.912 * w)))
        x2 = max(x1 + 1, min(w, int(0.962 * w)))
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            return False
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        v_p90 = float(np.percentile(hsv[:, :, 2], 90))
        if v_p90 < HEADLESS_MAMMON_DISABLED_BTN_V_P90_MAX:
            logger.info(
                "Headless FurnitureTask.claim_mammon detected disabled 挑战 button (V_p90=%.1f < %.1f, row_y=%.3f); "
                "treating Mammon as already completed today",
                v_p90,
                HEADLESS_MAMMON_DISABLED_BTN_V_P90_MAX,
                row_cy,
            )
            return True
    except Exception as exc:
        logger.debug("Mammon disabled button check skipped: %s", exc)
    return False


def _is_fountain_wall_climbing(task: Any) -> bool:
    """Return True when bottom-right X/SPACE wall-climbing prompts are visible on screen.

    Fast white-pixel pre-filter (~0.1ms, zero false positives on normal overworld HUD) followed
    by OCR confirmation on the SPACE prompt text.
    """
    frame = getattr(task, "frame", None)
    if frame is None or not hasattr(frame, "shape") or len(frame.shape) < 3:
        return False
    try:
        h, w = int(frame.shape[0]), int(frame.shape[1])
        if h <= 0 or w <= 0:
            return False
        c_space = frame[int(0.825 * h) : int(0.930 * h), int(0.915 * w) : int(0.972 * w)]
        c_x = frame[int(0.825 * h) : int(0.930 * h), int(0.840 * w) : int(0.898 * w)]
        if c_space.size == 0 or c_x.size == 0:
            return False
        space_white = float(
            ((c_space[:, :, 0] > 210) & (c_space[:, :, 1] > 210) & (c_space[:, :, 2] > 210)).mean()
        )
        x_white = float(
            ((c_x[:, :, 0] > 210) & (c_x[:, :, 1] > 210) & (c_x[:, :, 2] > 210)).mean()
        )
        if space_white < HEADLESS_FOUNTAIN_CLIMB_WHITE_RATIO_MIN or x_white < HEADLESS_FOUNTAIN_CLIMB_WHITE_RATIO_MIN:
            return False

        ocr_fn = getattr(task, "ocr", None)
        box_of_screen = getattr(task, "box_of_screen", None)
        if callable(ocr_fn) and callable(box_of_screen):
            prompt_box = box_of_screen(0.835, 0.910, 0.985, 0.980, name="headless_fountain_climb_prompt")
            texts = " ".join(
                str(getattr(item, "name", "") or "").strip().upper()
                for item in (ocr_fn(box=prompt_box) or [])
            )
            if "SPACE" in texts or re.search(r"\bX\b", texts):
                return True
            return False
        return True
    except Exception as exc:
        logger.debug("Fountain wall-climb check skipped: %s", exc)
        return False


def _emit_mammon_entry_miss_diagnostic(
    task: Any,
    cap: Any,
    *,
    logs_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Save a bounded diagnostic snapshot + right-panel OCR when Mammon entry confirm times out."""
    ocr_texts: list[str] = []
    ocr_fn = getattr(task, "ocr", None)
    box_of_screen = getattr(task, "box_of_screen", None)
    if callable(ocr_fn) and callable(box_of_screen):
        try:
            panel_box = box_of_screen(0.65, 0.20, 0.99, 0.96, name="headless_mammon_right_panel")
            for item in ocr_fn(box=panel_box) or []:
                txt = str(getattr(item, "name", "") or "").strip()
                if txt:
                    ocr_texts.append(txt)
        except Exception as exc:
            logger.debug("Mammon entry miss OCR skipped: %s", exc)
    shot_path = _save_bounded_diagnostic_screenshot(
        task,
        cap,
        logs_dir,
        prefix="mammon_entry_miss",
        max_files=MAX_MAMMON_ENTRY_MISS_SCREENSHOTS,
    )
    diag = {
        "task": type(task).__name__,
        "right_panel_ocr": ocr_texts[:16],
        "screenshot": shot_path,
    }
    logger.info(
        "Mammon entry confirm miss diagnostic task=%s right_panel_ocr=%s shot=%s",
        diag["task"],
        diag["right_panel_ocr"],
        diag["screenshot"] or "none",
    )
    return diag


def _has_cloud_red_health_bar(task: Any) -> bool:
    """YUV420-compression-tolerant enemy red health bar detector for headless cloud streams.

    Only invoked as a fallback when upstream ``has_health_bar()`` returns False.
    Enforces an elongated horizontal aspect ratio (width >= 6 * height) so red UI icons
    or combat VFX blobs do not false-positive.
    """
    frame = getattr(task, "frame", None)
    if frame is None:
        return False
    try:
        from ok import find_color_rectangles
        from src.utils import image_utils as iu

        width = int(getattr(task, "width", 0) or frame.shape[1])
        height = int(getattr(task, "height", 0) or frame.shape[0])
        if width <= 0 or height <= 0:
            return False

        min_height = max(2, int(task.height_of_screen(4 / 1440)) - 1)
        min_width = max(55, int(task.width_of_screen(80 / 2560)))
        max_height = max(9, min_height * 4)
        max_width = int(task.width_of_screen(200 / 2560))

        cloud_hsv = iu.HSVRange((0, 150, 145), (179, 255, 255))
        cloud_red = {"r": (185, 255), "g": (5, 95), "b": (5, 115)}
        filtered = iu.filter_by_hsv(frame, cloud_hsv)
        search_box = task.box_of_screen(0.0984, 0, 0.8961, 0.8944, name="cloud_health_bar")
        boxes = find_color_rectangles(
            filtered,
            cloud_red,
            min_width,
            min_height,
            max_width,
            max_height,
            box=search_box,
        )
        return any(getattr(b, "width", 0) >= max(1, getattr(b, "height", 1)) * 6 for b in (boxes or ()))
    except Exception as exc:
        logger.debug("Cloud health bar fallback check skipped: %s", exc)
        return False


def _save_bounded_diagnostic_screenshot(
    task: Any,
    cap: Any,
    logs_dir: str | Path | None,
    *,
    prefix: str,
    max_files: int,
) -> str:
    """Save a bounded-count JPEG diagnostic snapshot under logs/screenshots."""
    try:
        base_dir = Path(logs_dir).resolve() if logs_dir else Path("logs").resolve()
        shot_dir = base_dir / "screenshots"
        shot_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        out_path = shot_dir / f"{prefix}_{ts}.jpg"
        saved = False

        frame = getattr(task, "frame", None)
        if frame is not None:
            try:
                import cv2

                ok, enc = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
                if ok:
                    out_path.write_bytes(enc.tobytes())
                    saved = True
            except Exception:
                saved = False
        if not saved and cap is not None and callable(getattr(cap, "capture_jpeg", None)):
            raw = cap.capture_jpeg(quality=80)
            if raw:
                out_path.write_bytes(raw)
                saved = True
        if not saved:
            return ""

        existing = sorted(
            shot_dir.glob(f"{prefix}_*.jpg"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in existing[max(1, int(max_files)):]:
            try:
                stale.unlink()
            except Exception:
                pass
        return str(out_path)
    except Exception as exc:
        logger.debug("Failed saving %s diagnostic screenshot: %s", prefix, exc)
        return ""


def _save_combat_stall_screenshot(task: Any, cap: Any, logs_dir: str | Path | None) -> str:
    """Save a bounded-count JPEG snapshot when combat entry stalls."""
    return _save_bounded_diagnostic_screenshot(
        task,
        cap,
        logs_dir,
        prefix="combat_stall",
        max_files=MAX_COMBAT_STALL_SCREENSHOTS,
    )


def _save_claim_miss_screenshot(task: Any, cap: Any, logs_dir: str | Path | None) -> str:
    """Save a bounded-count JPEG snapshot when post-combat reward claiming misses."""
    return _save_bounded_diagnostic_screenshot(
        task,
        cap,
        logs_dir,
        prefix="claim_miss",
        max_files=MAX_CLAIM_MISS_SCREENSHOTS,
    )


def _has_visible_combat_enemy(task: Any) -> bool:
    """Return True when enemy combat UI is clearly visible on the current frame."""
    try:
        if not task.is_in_team():
            return False
    except Exception:
        return False
    for check in (
        lambda: bool(task.is_boss()),
        lambda: bool(task.has_health_bar()),
        lambda: bool(_has_cloud_red_health_bar(task)),
        lambda: bool(task.find_lv()),
    ):
        try:
            if check():
                return True
        except Exception:
            continue
    return False


def _emit_claim_miss_diagnostic(
    task: Any,
    cap: Any,
    *,
    reason: str,
    logs_dir: str | Path | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit one structured diagnostic line + bounded screenshot when reward claim fails."""
    def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
        try:
            return fn()
        except Exception as exc:
            return f"err:{type(exc).__name__}"

    in_team = _safe(lambda: bool(task.is_in_team()), False)
    has_exit = _safe(lambda: bool(task.find_exit()), False) if callable(getattr(task, "find_exit", None)) else None
    has_interac = _safe(lambda: bool(task.find_interac()), False) if callable(getattr(task, "find_interac", None)) else None
    has_treasure = _safe(lambda: bool(task.find_treasure()), False) if callable(getattr(task, "find_treasure", None)) else None
    frame_source = getattr(cap, "frame_source", "unknown") if cap is not None else "none"
    shot_path = _save_claim_miss_screenshot(task, cap, logs_dir)
    diag: dict[str, Any] = {
        "reason": reason,
        "task": type(task).__name__,
        "is_in_team": in_team,
        "find_exit": has_exit,
        "find_interac": has_interac,
        "find_treasure": has_treasure,
        "frame_source": frame_source,
        "screenshot": shot_path,
    }
    extra_parts: list[str] = []
    if extra:
        for k, v in extra.items():
            diag[k] = v
            extra_parts.append(f"{k}={v}")
    extra_suffix = (" " + " ".join(extra_parts)) if extra_parts else ""
    logger.info(
        "Reward claim miss diagnostic (%s) task=%s in_team=%s find_exit=%s "
        "find_interac=%s find_treasure=%s frame_source=%s shot=%s%s",
        diag["reason"],
        diag["task"],
        diag["is_in_team"],
        diag["find_exit"],
        diag["find_interac"],
        diag["find_treasure"],
        diag["frame_source"],
        diag["screenshot"] or "none",
        extra_suffix,
    )
    return diag


def _apply_opencv_thread_cap() -> bool:
    """Cap OpenCV worker threads so full-viewport matchTemplate doesn't starve Chromium on low-core hosts."""
    global _ORIG_CV2_THREADS
    try:
        import cv2

        if _ORIG_CV2_THREADS is None:
            _ORIG_CV2_THREADS = int(cv2.getNumThreads())
        cpus = os.cpu_count() or 2
        target_threads = min(2, max(1, cpus // 2)) if cpus <= 4 else min(4, max(2, cpus // 2))
        cv2.setNumThreads(target_threads)
        return True
    except Exception as exc:
        logger.debug("Skipping OpenCV thread cap: %s", exc)
        return False


def _has_domain_reward_ui(task: Any) -> bool:
    """Return True if a domain reward chest or interact prompt is currently visible."""
    for name in ("find_treasure", "find_interac"):
        fn = getattr(task, name, None)
        if callable(fn):
            try:
                if fn():
                    return True
            except Exception:
                continue
    return False


def _is_domain_exited(task: Any, *, confirm_frame: bool = False) -> bool:
    """Return True when the player is genuinely back in the overworld.

    Requires ``is_in_team() == True``, ``find_exit() == False``, and neither
    ``find_treasure()`` nor ``find_interac()`` visible on screen. When
    ``confirm_frame=True``, advances to a fresh frame after a short settle so a
    single H.264-corrupted frame cannot falsely abort reward claiming.
    """
    find_exit = getattr(task, "find_exit", None)
    is_in_team = getattr(task, "is_in_team", None)
    if not (callable(find_exit) and callable(is_in_team)):
        return False
    try:
        if not is_in_team():
            return False
        if find_exit() or _has_domain_reward_ui(task):
            return False
        if confirm_frame:
            sleep_fn = getattr(task, "sleep", None)
            if callable(sleep_fn):
                sleep_fn(HEADLESS_DOMAIN_EXIT_CONFIRM_SLEEP_SEC)
            next_frame = getattr(task, "next_frame", None)
            if callable(next_frame):
                next_frame()
                if not is_in_team() or find_exit() or _has_domain_reward_ui(task):
                    return False
        return True
    except Exception:
        return False


def _resolve_walk_target(raw: Any) -> Any:
    if isinstance(raw, list):
        return raw[0] if raw else None
    return raw


def _headless_pulse_walk_to_target(
    task: Any,
    find_function: Callable[[], Any],
    end_condition: Callable[[], Any],
    *,
    time_out: float = HEADLESS_CLAIM_WALK_TIMEOUT_SEC,
    y_offset: float = 0.1,
    x_threshold: float = 0.15,
    fallback_walk: Callable[[], Any] | None = None,
    press_f_on_hit: bool = True,
    check_domain_exit: bool = False,
) -> dict[str, Any]:
    """Bounded-pulse walk toward a reward chest/box so slow CDP key-up cannot overshoot it.

    Replaces continuous-hold walking under high WebRTC + OpenCV load on low-core hosts:
    each pulse holds WASD for 0.25-0.45s, yields CPU to Chromium between pulses, and if
    ``end_condition()`` triggers mid-pulse invokes ``interaction.release_and_press(dir, 'f')``
    in a single CDP round-trip so the character stops and interacts atomically.
    """
    if end_condition():
        return {
            "reached": True,
            "last_direction": None,
            "pressed_f": False,
            "interac_seen": True,
            "exited_domain": False,
            "pulses": 0,
        }

    # Minimal test stubs without low-level movement primitives fall back cleanly to task.walk_to_*()
    has_primitives = all(
        callable(getattr(task, name, None))
        for name in ("_calc_walk_direction", "send_key_down", "send_key_up", "next_frame", "sleep")
    )
    if not has_primitives:
        if fallback_walk is not None:
            walked = bool(fallback_walk())
            return {
                "reached": walked,
                "last_direction": None,
                "pressed_f": False,
                "interac_seen": walked,
                "exited_domain": False,
                "pulses": 0,
            }
        return {
            "reached": False,
            "last_direction": None,
            "pressed_f": False,
            "interac_seen": False,
            "exited_domain": False,
            "pulses": 0,
        }

    deadline = time.monotonic() + max(0.5, float(time_out))
    last_direction: str | None = None
    centered = False
    lost_since: float | None = None
    pulses = 0

    while time.monotonic() < deadline:
        if end_condition():
            return {
                "reached": True,
                "last_direction": last_direction,
                "pressed_f": False,
                "interac_seen": True,
                "exited_domain": False,
                "pulses": pulses,
            }
        if check_domain_exit and _is_domain_exited(task, confirm_frame=True):
            return {
                "reached": False,
                "last_direction": last_direction,
                "pressed_f": False,
                "interac_seen": False,
                "exited_domain": True,
                "pulses": pulses,
            }

        target = _resolve_walk_target(find_function())
        if target is None:
            now_t = time.monotonic()
            if lost_since is None:
                lost_since = now_t
            elif (now_t - lost_since) >= 1.0:
                lost_since = None
                rot = getattr(task, "rotate_and_find", None)
                if callable(rot):
                    rot(find_function, lambda: bool(end_condition()))
                if end_condition():
                    return {
                        "reached": True,
                        "last_direction": last_direction,
                        "pressed_f": False,
                        "interac_seen": True,
                        "exited_domain": False,
                        "pulses": pulses,
                    }
                target = _resolve_walk_target(find_function())
                if target is None:
                    break
            if target is None:
                task.sleep(HEADLESS_CLAIM_PULSE_YIELD_SEC)
                task.next_frame()
                continue
        else:
            lost_since = None

        direction, centered = task._calc_walk_direction(
            target, last_direction, y_offset, x_threshold, centered
        )
        last_direction = direction

        if direction in ("a", "d"):
            hold_sec = HEADLESS_CLAIM_PULSE_MIN_SEC
        else:
            hold_sec = HEADLESS_CLAIM_PULSE_MAX_SEC
            try:
                screen_h = float(getattr(task, "height", 0) or 0)
                target_y = float(getattr(target, "y", 0) or 0)
                if screen_h > 0 and (target_y / screen_h) > 0.55:
                    hold_sec = 0.30
            except Exception:
                pass

        pulses += 1
        key_held = False
        try:
            task.send_key_down(direction)
            key_held = True
            pulse_end = min(deadline, time.monotonic() + hold_sec)
            while time.monotonic() < pulse_end:
                remaining = pulse_end - time.monotonic()
                task.sleep(min(0.05, max(0.01, remaining)))
                task.next_frame()
                if end_condition():
                    interaction = getattr(getattr(task, "executor", None), "interaction", None)
                    rap = getattr(interaction, "release_and_press", None)
                    if press_f_on_hit and callable(rap):
                        rap(direction, "f")
                        key_held = False
                        return {
                            "reached": True,
                            "last_direction": last_direction,
                            "pressed_f": True,
                            "interac_seen": True,
                            "exited_domain": False,
                            "pulses": pulses,
                        }
                    task.send_key_up(direction)
                    key_held = False
                    return {
                        "reached": True,
                        "last_direction": last_direction,
                        "pressed_f": False,
                        "interac_seen": True,
                        "exited_domain": False,
                        "pulses": pulses,
                    }
        finally:
            if key_held:
                try:
                    task.send_key_up(direction)
                except Exception:
                    pass

        # Yield between pulses so Chromium can decode WebRTC + process key-up inertia
        task.sleep(HEADLESS_CLAIM_PULSE_YIELD_SEC)
        task.next_frame()
        if end_condition():
            return {
                "reached": True,
                "last_direction": last_direction,
                "pressed_f": False,
                "interac_seen": True,
                "exited_domain": False,
                "pulses": pulses,
            }

    return {
        "reached": False,
        "last_direction": last_direction,
        "pressed_f": False,
        "interac_seen": False,
        "exited_domain": False,
        "pulses": pulses,
    }


def _headless_interact_and_wait_claim(
    task: Any,
    *,
    claim_check: Callable[[], Any],
    walk_info: dict[str, Any],
    timeout_sec: float = HEADLESS_CLAIM_WAIT_TIMEOUT_SEC,
) -> tuple[Any, dict[str, Any]]:
    """Wait for the reward claim UI with F retries, overshoot step-back, and lalt+click fallback."""
    started_at = time.monotonic()
    telemetry: dict[str, Any] = {
        "walked": bool(walk_info.get("reached", False)),
        "last_dir": walk_info.get("last_direction"),
        "pulses": int(walk_info.get("pulses", 0) or 0),
        "interac_seen": bool(walk_info.get("interac_seen", False)),
        "f_attempts": 1 if walk_info.get("pressed_f") else 0,
        "stepback_attempts": 0,
        "lalt_fallback": False,
    }

    existing = claim_check()
    if existing:
        telemetry["elapsed_ms"] = int((time.monotonic() - started_at) * 1000)
        return existing, telemetry

    last_interact_at = [time.monotonic() if walk_info.get("pressed_f") else 0.0]
    last_stepback_at = [0.0]

    def _try_interact() -> None:
        now_t = time.monotonic()
        if claim_check():
            return
        if last_interact_at[0] > 0.0 and (now_t - last_interact_at[0]) < HEADLESS_CLAIM_INTERACT_INTERVAL_SEC:
            return

        interacs = task.find_interac()
        if interacs:
            telemetry["interac_seen"] = True
            if (
                telemetry["f_attempts"] >= HEADLESS_CLAIM_LALT_FALLBACK_AFTER_F
                and not telemetry["lalt_fallback"]
            ):
                send_down = getattr(task, "send_key_down", None)
                send_up = getattr(task, "send_key_up", None)
                click_fn = getattr(task, "click", None)
                sleep_fn = getattr(task, "sleep", None)
                if callable(send_down) and callable(send_up) and callable(click_fn):
                    telemetry["lalt_fallback"] = True
                    last_interact_at[0] = now_t
                    target_box = (
                        min(interacs, key=lambda b: getattr(b, "y", 0))
                        if isinstance(interacs, list)
                        else interacs
                    )
                    try:
                        send_down("lalt")
                        if callable(sleep_fn):
                            sleep_fn(0.1)
                        click_fn(target_box, move=True)
                        if callable(sleep_fn):
                            sleep_fn(0.1)
                    finally:
                        try:
                            send_up("lalt")
                        except Exception:
                            pass
                    if callable(sleep_fn):
                        sleep_fn(0.8)
                    return

            telemetry["f_attempts"] += 1
            last_interact_at[0] = now_t
            task.send_key("f", after_sleep=0.8)
            return

        # Right after stopping, key-up inertia can flicker find_interac() for 1 frame:
        # try one blind 'f' before stepping back.
        if telemetry["walked"] and telemetry["f_attempts"] == 0:
            telemetry["f_attempts"] += 1
            last_interact_at[0] = now_t
            task.send_key("f", after_sleep=0.8)
            return

        # Overshoot recovery: step back briefly in the opposite direction to re-enter
        # the interact trigger radius, and immediately press 'f' if Labels.interactable returns.
        last_dir = telemetry["last_dir"]
        opp = _OPPOSITE_DIRECTION.get(last_dir) if isinstance(last_dir, str) else None
        if (
            opp
            and (telemetry["walked"] or telemetry["interac_seen"])
            and telemetry["stepback_attempts"] < HEADLESS_CLAIM_STEPBACK_MAX_PULSES
            and (last_stepback_at[0] <= 0.0 or (now_t - last_stepback_at[0]) >= 0.15)
        ):
            send_down = getattr(task, "send_key_down", None)
            send_up = getattr(task, "send_key_up", None)
            sleep_fn = getattr(task, "sleep", None)
            next_frame_fn = getattr(task, "next_frame", None)
            if callable(send_down) and callable(send_up) and callable(sleep_fn):
                telemetry["stepback_attempts"] += 1
                last_stepback_at[0] = now_t
                try:
                    send_down(opp)
                    sleep_fn(HEADLESS_CLAIM_STEPBACK_HOLD_SEC)
                finally:
                    try:
                        send_up(opp)
                    except Exception:
                        pass
                sleep_fn(HEADLESS_CLAIM_PULSE_YIELD_SEC)
                if callable(next_frame_fn):
                    next_frame_fn()
                if task.find_interac():
                    telemetry["interac_seen"] = True
                    telemetry["f_attempts"] += 1
                    last_interact_at[0] = time.monotonic()
                    task.send_key("f", after_sleep=0.8)

    result = task.wait_until(
        claim_check,
        pre_action=_try_interact,
        time_out=timeout_sec,
    )
    telemetry["elapsed_ms"] = int((time.monotonic() - started_at) * 1000)
    return result, telemetry


def _probe_dom_focus_state(cap: Any) -> dict[str, Any]:
    if cap is None or not callable(getattr(cap, "evaluate_js", None)):
        return {}
    try:
        info = cap.evaluate_js(
            """() => {
              const desc = (el) => {
                if (!el) return 'null';
                const tag = (el.tagName || '').toLowerCase();
                const id = el.id ? '#' + el.id : '';
                return `${tag}${id}` || 'unknown';
              };
              return {
                active: desc(document.activeElement),
                pointerLock: desc(document.pointerLockElement),
                hasFocus: typeof document.hasFocus === 'function' ? document.hasFocus() : null,
              };
            }"""
        )
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


def _emit_combat_stall_diagnostic(
    task: Any,
    cap: Any,
    *,
    reason: str,
    logs_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Emit one structured diagnostic line + bounded screenshot on combat-entry stall."""
    def _safe(fn: Callable[[], Any], default: Any = None) -> Any:
        try:
            return fn()
        except Exception as exc:
            return f"err:{type(exc).__name__}"

    target_model = getattr(task, "_TARGET_MODEL", "target")
    ov_avail = _safe(lambda: task.openvino_available(target_model), None)
    lv_hits = _safe(lambda: len(task.find_lv() or []), -1)
    boss_hit = _safe(lambda: bool(task.is_boss()), False)
    hp_hit = _safe(lambda: bool(task.has_health_bar()), False)
    cloud_hp_hit = _safe(lambda: bool(_has_cloud_red_health_bar(task)), False)
    target_hit = (
        _safe(lambda: bool(task.find_target(sync=False)), False)
        if ov_avail is True
        else False
    )
    in_team = _safe(lambda: bool(task.is_in_team()), False)
    sound_active = _safe(
        lambda: bool(getattr(__import__("src.sound_trigger.SoundCombatContext", fromlist=["SoundCombatContext"]).SoundCombatContext(), "_is_active", False)),
        False,
    )
    dom = _probe_dom_focus_state(cap)
    frame_source = getattr(cap, "frame_source", "unknown") if cap is not None else "none"
    video_cs = getattr(cap, "video_color_space", None) if cap is not None else None
    shot_path = _save_combat_stall_screenshot(task, cap, logs_dir)

    diag = {
        "reason": reason,
        "task": type(task).__name__,
        "is_in_team": in_team,
        "is_boss": boss_hit,
        "find_lv": lv_hits,
        "has_health_bar": hp_hit,
        "cloud_health_bar": cloud_hp_hit,
        "find_target": target_hit,
        "openvino_available": ov_avail,
        "frame_source": frame_source,
        "video_color_space": video_cs,
        "sound_ctx_active": sound_active,
        "activeElement": dom.get("active"),
        "pointerLockElement": dom.get("pointerLock"),
        "hasFocus": dom.get("hasFocus"),
        "screenshot": shot_path,
    }
    logger.info(
        "Combat stall diagnostic (%s) task=%s in_team=%s is_boss=%s find_lv=%s "
        "has_health_bar=%s cloud_health_bar=%s find_target=%s openvino=%s "
        "frame_source=%s video_cs=%s sound_active=%s active=%s pointerLock=%s hasFocus=%s shot=%s",
        diag["reason"],
        diag["task"],
        diag["is_in_team"],
        diag["is_boss"],
        diag["find_lv"],
        diag["has_health_bar"],
        diag["cloud_health_bar"],
        diag["find_target"],
        diag["openvino_available"],
        diag["frame_source"],
        diag["video_color_space"],
        diag["sound_ctx_active"],
        diag["activeElement"],
        diag["pointerLockElement"],
        diag["hasFocus"],
        diag["screenshot"] or "none",
    )
    return diag


def _patch(obj: Any, attr: str, replacement: Any) -> None:
    key = (obj, attr)
    if key not in _ORIGINALS:
        _ORIGINALS[key] = getattr(obj, attr)
    setattr(obj, attr, replacement)


def uninstall_hooks() -> None:
    """Restore every monkey-patched attribute to its exact original object."""
    global _ACTIVE, _ACTIVE_CAPTURE_GETTER, _ORIG_CV2_THREADS
    for (obj, attr), orig in list(_ORIGINALS.items()):
        try:
            setattr(obj, attr, orig)
        except Exception:
            pass
    _ORIGINALS.clear()
    if _ORIG_CV2_THREADS is not None:
        try:
            import cv2

            cv2.setNumThreads(_ORIG_CV2_THREADS)
        except Exception:
            pass
        _ORIG_CV2_THREADS = None
    _ACTIVE = False
    _ACTIVE_CAPTURE_GETTER = None
    logger.debug("Uninstalled headless cloud runtime hooks.")


def are_hooks_installed() -> bool:
    return _ACTIVE


def _get_active_capture() -> HeadlessBrowserCaptureMethod | NativeStreamCaptureMethod | None:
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
        if isinstance(cm, (HeadlessBrowserCaptureMethod, NativeStreamCaptureMethod)):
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


def apply_user_data_dir_override(custom_dir: str | Path | None = None) -> bool:
    """Redirect ok-nte ``USER_DATA_DIR`` (and any already-imported derived constants) to ``OKNTE_USER_DATA_DIR``.

    Must run BEFORE any ``src.tasks.*`` or ``src.gifts.*`` / ``src.char.*`` module is imported so
    module-level constants like ``GIFT_CONFIG_DIR`` and ``CUSTOM_CHARS_DIR`` bind to the isolated
    user_data directory instead of ``<repo_dir>/user_data``.
    """
    raw = str(custom_dir).strip() if custom_dir else (os.environ.get("OKNTE_USER_DATA_DIR") or "").strip()
    if not raw:
        return False
    try:
        import src.runtime.paths as nte_paths

        ud = Path(raw).resolve()
        ud.mkdir(parents=True, exist_ok=True)
        _patch(nte_paths, "USER_DATA_DIR", ud)

        # Defense-in-depth: update any derived constants if those modules were already imported
        gift_mod = sys.modules.get("src.gifts.GiftManager")
        if gift_mod is not None:
            if hasattr(gift_mod, "USER_DATA_DIR"):
                _patch(gift_mod, "USER_DATA_DIR", ud)
            if hasattr(gift_mod, "GIFT_CONFIG_DIR"):
                _patch(gift_mod, "GIFT_CONFIG_DIR", ud / "gifts")
        char_mod = sys.modules.get("src.char.custom.CustomCharManager")
        if char_mod is not None:
            if hasattr(char_mod, "USER_DATA_DIR"):
                _patch(char_mod, "USER_DATA_DIR", ud)
            if hasattr(char_mod, "CUSTOM_CHARS_DIR"):
                _patch(char_mod, "CUSTOM_CHARS_DIR", ud / "custom_chars")
        midi_mod = sys.modules.get("src.midi_player.library")
        if midi_mod is not None and hasattr(midi_mod, "USER_DATA_DIR"):
            _patch(midi_mod, "USER_DATA_DIR", ud)
        mig_mod = sys.modules.get("src.runtime.user_data_migration")
        if mig_mod is not None and hasattr(mig_mod, "USER_DATA_DIR"):
            _patch(mig_mod, "USER_DATA_DIR", ud)
        return True
    except Exception as e:
        logger.debug("Skipping USER_DATA_DIR hook: %s", e)
        return False


def install_hooks(
    *,
    maintenance_checker: Callable[[list[Any], Any], str | None] | None = None,
    on_maintenance: Callable[[ServerMaintenanceError], None] | None = None,
    llm_vision_getter: Callable[[], Any] | None = None,
    on_browser_created: Callable[[HeadlessBrowserCaptureMethod], None] | None = None,
    capture_getter: Callable[[], HeadlessBrowserCaptureMethod | None] | None = None,
    browser_exit_event: Any = None,
    logs_dir: str | Path | None = None,
) -> dict[str, bool]:
    """Install all zero-invasion runtime hooks into ok-script 3.x and ok-nte."""
    global _ACTIVE, _ACTIVE_CAPTURE_GETTER
    _ACTIVE_CAPTURE_GETTER = capture_getter
    installed: dict[str, bool] = {}

    # 0. Redirect USER_DATA_DIR if OKNTE_USER_DATA_DIR is set (e.g. CloudGameManager isolated data dir)
    if (os.environ.get("OKNTE_USER_DATA_DIR") or "").strip():
        installed["user_data_dir"] = apply_user_data_dir_override()

    # 0a. Cap OpenCV thread pool so matchTemplate does not starve Chromium WebRTC/CDP on low-core hosts
    installed["opencv_thread_cap"] = _apply_opencv_thread_cap()

    # 0b. Redirect ok-script's file logger path ('logs/*.log') into custom logs_dir so repo_dir stays clean
    if logs_dir:
        try:
            import ok.util.logger as ok_logger

            orig_get_rel = getattr(ok_logger, "get_relative_path", None)
            if callable(orig_get_rel):
                target_logs_dir = Path(logs_dir).resolve()

                def _redirected_log_path(*parts: Any) -> str:
                    if len(parts) == 1 and isinstance(parts[0], str):
                        norm = parts[0].replace("\\", "/")
                        if norm == "logs":
                            target_logs_dir.mkdir(parents=True, exist_ok=True)
                            return str(target_logs_dir)
                        if norm.startswith("logs/"):
                            target_logs_dir.mkdir(parents=True, exist_ok=True)
                            return str(target_logs_dir / norm[len("logs/"):])
                    return orig_get_rel(*parts)

                _patch(ok_logger, "get_relative_path", _redirected_log_path)
                installed["ok_logs_dir"] = True
        except Exception as e:
            logger.debug("Skipping ok.util.logger logs_dir hook: %s", e)
            installed["ok_logs_dir"] = False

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
            if isinstance(self_dm.capture_method, (HeadlessBrowserCaptureMethod, NativeStreamCaptureMethod)):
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
                if isinstance(self_dm.capture_method, NativeStreamCaptureMethod):
                    if not isinstance(self_dm.interaction, NativeStreamInteraction):
                        self_dm.interaction = NativeStreamInteraction(self_dm.capture_method)
                    else:
                        self_dm.interaction.capture = self_dm.capture_method
                    preferred["connected"] = self_dm.capture_method.connected()
                    if notify:
                        try:
                            from ok.core.events import communicate

                            communicate.adb_devices.emit(True)
                        except Exception:
                            pass
                    return None
                created_new = False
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
                    created_new = True
                if not isinstance(self_dm.interaction, NteBrowserInteraction):
                    self_dm.interaction = NteBrowserInteraction(self_dm.capture_method)
                else:
                    self_dm.interaction.capture = self_dm.capture_method
                if not self_dm.capture_method.connected():
                    try:
                        self_dm.capture_method.start_browser()
                    except BaseException:
                        if created_new:
                            try:
                                self_dm.capture_method.close()
                            except Exception:
                                pass
                            self_dm.capture_method = None
                            if getattr(self_dm, "interaction", None) is not None and hasattr(self_dm.interaction, "capture"):
                                self_dm.interaction.capture = None
                        raise
                if created_new and on_browser_created is not None:
                    on_browser_created(self_dm.capture_method)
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
            if isinstance(cm, NativeStreamCaptureMethod):
                if not cm.connected():
                    msg = "原生云游戏会话未连接或已断开"
                    self_sc._last_device_error = msg
                    return msg
                err = orig_check_device_error(self_sc)
                self_sc._last_device_error = str(err) if err else ""
                return err
            if isinstance(cm, HeadlessBrowserCaptureMethod) and not cm.connected():
                try:
                    cm.start_browser()
                except Exception as start_err:
                    msg = f"浏览器启动或连接失败: {start_err}"
                    self_sc._last_device_error = msg
                    logger.error("Headless check_device_error start_browser failed: %s", start_err)
                    return msg
            err = orig_check_device_error(self_sc)
            self_sc._last_device_error = str(err) if err else ""
            return err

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

    # 4. RuntimeServices worker-thread construction & headless WebRTC browser audio capture
    # Upstream RuntimeServices.__init__ enforces main-thread construction solely for Windows
    # comtypes atexit cleanup, which breaks HeadlessRuntime's background HeadlessTaskWorker.
    try:
        import importlib.util

        from plugins.headless_cloud.browser_audio import (
            BrowserWebRTCAudioCaptureSource,
            load_wav_mono_float32,
        )

        # 4a. Provide lightweight scipy/wave WAV loader when librosa is unavailable or stubbed.
        librosa_mod = sys.modules.get("librosa")
        try:
            librosa_spec = importlib.util.find_spec("librosa")
        except ValueError:
            librosa_spec = None
        is_real_librosa = librosa_spec is not None and bool(getattr(librosa_mod, "__file__", None) or getattr(librosa_spec, "origin", None))
        if not is_real_librosa:
            if librosa_mod is None:
                import types

                librosa_mod = types.ModuleType("librosa")
                sys.modules["librosa"] = librosa_mod
            if hasattr(librosa_mod, "load"):
                _patch(librosa_mod, "load", load_wav_mono_float32)
            else:
                setattr(librosa_mod, "load", load_wav_mono_float32)
            installed["nte_librosa_fallback"] = True
        else:
            installed["nte_librosa_fallback"] = False

        # 4b. Route SoundListener audio capture to headless Chromium WebRTC/WebAudio PCM.
        import src.sound_trigger.capture as sound_capture_mod
        import src.sound_trigger.SoundListener as sound_listener_mod

        def _headless_create_capture_source(
            mode: str = sound_capture_mod.MODE_PROCESS,
            *,
            process_name: str | None = None,
            hwnd: int | None = None,
        ) -> Any:
            if mode != sound_capture_mod.MODE_PROCESS:
                raise ValueError(f"Unsupported audio capture mode: {mode}")
            cap_now = _get_active_capture()
            if isinstance(cap_now, NativeStreamCaptureMethod):
                return NativeStreamAudioCaptureSource(
                    capture_getter=_get_active_capture,
                    process_name=process_name or "native-webrtc",
                    hwnd=hwnd,
                )
            return BrowserWebRTCAudioCaptureSource(
                capture_getter=_get_active_capture,
                process_name=process_name or "headless-browser",
                hwnd=hwnd,
            )

        _patch(sound_capture_mod, "create_capture_source", _headless_create_capture_source)
        _patch(sound_listener_mod, "create_capture_source", _headless_create_capture_source)
        installed["nte_sound_capture"] = True
    except Exception as e:
        logger.debug("Skipping browser sound capture hook: %s", e)
        installed["nte_sound_capture"] = False
        installed.setdefault("nte_librosa_fallback", False)

    try:
        from concurrent.futures import CancelledError

        import src.runtime.services as nte_services
        from src.runtime.services import RuntimeServices

        repo_root = Path(__file__).resolve().parents[2]

        def _resolve_sound_asset(filename: str) -> str:
            try:
                from ok import get_path_relative_to_exe

                candidate = Path(get_path_relative_to_exe("assets", "sounds", filename))
                if candidate.is_file():
                    return str(candidate)
            except Exception:
                pass
            return str(repo_root / "assets" / "sounds" / filename)

        def _headless_runtime_services_init(self_rs: Any) -> None:
            self_rs._stop_event = threading.Event()
            self_rs._started = False
            self_rs._openvino_futures = {}
            self_rs._openvino_lock = threading.Lock()
            self_rs._openvino_model_locks = {
                model: threading.Lock() for model in nte_services._OPENVINO_MODELS
            }

        def _headless_init_sound_context(self_rs: Any) -> None:
            if self_rs._stop_event.is_set():
                return
            context = None
            try:
                from src.sound_trigger.SoundCombatContext import SoundCombatContext

                if self_rs._stop_event.is_set():
                    return
                context = SoundCombatContext()
                context.setup(
                    task=None,
                    sample_path=_resolve_sound_asset("dodge.wav"),
                    counter_attack_sample_path=_resolve_sound_asset("counter.wav"),
                    initialization_stop_event=self_rs._stop_event,
                )
                if self_rs._stop_event.is_set():
                    return
                if context.enter() and not self_rs._stop_event.is_set():
                    cap_now = _get_active_capture()
                    if cap_now is not None and callable(getattr(cap_now, "set_audio_forwarding", None)):
                        has_bound_task = getattr(getattr(context, "_trigger", None), "task", None) is not None
                        cap_now.set_audio_forwarding(
                            bool(has_bound_task and getattr(context, "_enable_sound_trigger", True))
                        )
                    logger.info("SoundCombatContext initialized globally (headless browser WebRTC audio)")
                    self_rs._stop_event.wait()
            except CancelledError:
                logger.debug("Headless SoundCombatContext initialization cancelled during stop.")
            except Exception:
                if not self_rs._stop_event.is_set():
                    logger.exception("Failed to initialize headless SoundCombatContext")
            finally:
                if context is not None:
                    try:
                        context.shutdown()
                    except Exception:
                        logger.exception("Failed to shut down headless SoundCombatContext")

        _patch(RuntimeServices, "__init__", _headless_runtime_services_init)
        _patch(RuntimeServices, "_init_sound_context", _headless_init_sound_context)
        installed["nte_runtime_services_init"] = True
        installed["nte_sound_context"] = True
    except Exception as e:
        logger.debug("Skipping RuntimeServices hook: %s", e)
        installed["nte_runtime_services_init"] = False
        installed["nte_sound_context"] = False

    # 4c. Gate browser audio PCM CDP forwarding to active combat sessions only (0Hz when idle).
    try:
        from src.sound_trigger.SoundCombatContext import SoundCombatContext

        orig_scc_update_task = _ORIGINALS.get((SoundCombatContext, "update_task"), SoundCombatContext.update_task)
        orig_scc_clear_task_if = _ORIGINALS.get((SoundCombatContext, "clear_task_if"), SoundCombatContext.clear_task_if)
        orig_scc_update_config = _ORIGINALS.get((SoundCombatContext, "update_config"), SoundCombatContext.update_config)

        def _sync_audio_forwarding_for_ctx(ctx: Any) -> None:
            cap_now = _get_active_capture()
            if cap_now is None or not callable(getattr(cap_now, "set_audio_forwarding", None)):
                return
            trig = getattr(ctx, "_trigger", None)
            bound_task = getattr(trig, "task", None) if trig is not None else getattr(ctx, "_pending_task", None)
            enabled = bool(bound_task is not None and getattr(ctx, "_enable_sound_trigger", True))
            cap_now.set_audio_forwarding(enabled)

        def _headless_scc_update_task(self_ctx: Any, *args: Any, **kwargs: Any) -> Any:
            ret = orig_scc_update_task(self_ctx, *args, **kwargs)
            _sync_audio_forwarding_for_ctx(self_ctx)
            return ret

        def _headless_scc_clear_task_if(self_ctx: Any, task: Any) -> Any:
            cleared = orig_scc_clear_task_if(self_ctx, task)
            if cleared:
                _sync_audio_forwarding_for_ctx(self_ctx)
            return cleared

        def _headless_scc_update_config(self_ctx: Any, *args: Any, **kwargs: Any) -> Any:
            ret = orig_scc_update_config(self_ctx, *args, **kwargs)
            _sync_audio_forwarding_for_ctx(self_ctx)
            return ret

        _patch(SoundCombatContext, "update_task", _headless_scc_update_task)
        _patch(SoundCombatContext, "clear_task_if", _headless_scc_clear_task_if)
        _patch(SoundCombatContext, "update_config", _headless_scc_update_config)
        installed["nte_sound_forwarding_gate"] = True
    except Exception as e:
        logger.debug("Skipping SoundCombatContext audio forwarding gate hook: %s", e)
        installed["nte_sound_forwarding_gate"] = False

    try:
        from src.game_window import GameWindow, GameWindowMonitor

        def _headless_watch_browser(self_gwm: Any, exit_event: Any = None) -> None:
            lock = getattr(self_gwm, "_lock", None)
            if lock is None:
                return
            window = GameWindow(exe="headless-browser", hwnd=0, foreground=True, _pid=os.getpid())
            try:
                while exit_event is None or not exit_event.is_set():
                    with lock:
                        if not getattr(self_gwm, "_browser_selected", False):
                            self_gwm._worker = None
                            return
                    self_gwm._publish(window, browser=True)
                    if exit_event is None:
                        return
                    exit_event.wait(0.5)
            finally:
                with lock:
                    if getattr(self_gwm, "_worker", None) is threading.current_thread():
                        self_gwm._worker = None

        _patch(GameWindowMonitor, "_watch_browser", _headless_watch_browser)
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
                    consume_fn = getattr(vision, "try_consume_fallback_budget", None)
                    budget_ok = (
                        bool(consume_fn())
                        if callable(consume_fn)
                        else bool(getattr(vision, "enabled", False) and getattr(vision, "fallback_enabled", False))
                    )
                    if budget_ok:
                        try:
                            cap = _get_active_capture()
                            if cap is not None and cap.connected():
                                shot = cap.capture_jpeg(quality=85)
                                if shot:
                                    res = vision.locate_by_prompt(feature, shot, label=f"fallback:{feature}")
                                    min_conf = float(getattr(vision, "min_confidence", 0.7))
                                    pbox = res.to_pixel_box(cap.width, cap.height)
                                    if (
                                        res.found
                                        and pbox is not None
                                        and res.confidence is not None
                                        and res.confidence >= min_conf
                                    ):
                                        px1, py1, px2, py2 = pbox
                                        bw = max(20, px2 - px1)
                                        bh = max(20, py2 - py1)
                                        return Box(
                                            px1,
                                            py1,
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

    # 7a. OpenVINO slow-CPU resilience: extend sync wait timeout (1.5s -> 6.0s) and avoid
    #     permanently disabling the detector on a single transient CPU/WebRTC spike.
    try:
        from src.vision.openvino_detector import YOLO26OpenVINOAsyncDetector

        def _headless_detect_sync(
            self_det: Any,
            image: Any,
            box: Any = None,
            threshold: float = 0.5,
            label: Any = None,
            mask_regions: Any = None,
        ) -> Any:
            if not self_det._openvino_available:
                return False
            done_event = threading.Event()
            result_holder: dict[str, Any] = {"results": None}
            _, submitted = self_det._detect(
                image,
                box=box,
                threshold=threshold,
                label=label,
                force=True,
                mask_regions=mask_regions,
                done_event=done_event,
                result_holder=result_holder,
            )
            if not submitted:
                return None

            timeout_sec = float(getattr(self_det, "_SYNC_WAIT_TIMEOUT", OPENVINO_HEADLESS_SYNC_TIMEOUT_SEC))
            if done_event.wait(timeout=timeout_sec):
                self_det._headless_sync_timeout_streak = 0
                return result_holder["results"]

            with self_det._state_lock:
                # Re-check inside lock in case callback completed right as wait() expired.
                if done_event.is_set() and result_holder["results"] is not None:
                    self_det._headless_sync_timeout_streak = 0
                    return result_holder["results"]

                active_jobs = sum(self_det._active_request_jobs.values())
                retired_count = self_det._get_active_retired_count()
                request_active = self_det._request_has_active_jobs(self_det.infer_request)
                streak = int(getattr(self_det, "_headless_sync_timeout_streak", 0)) + 1
                self_det._headless_sync_timeout_streak = streak

                self_det.job_id += 1
                self_det._force_next_submit = False
                if request_active:
                    self_det._retire_request(self_det.infer_request, cancel=True)
                    if streak < OPENVINO_MAX_CONSECUTIVE_SYNC_TIMEOUTS:
                        self_det.infer_request = self_det._create_infer_request()
                self_det._cleanup_retired_infer_requests()

                if streak < OPENVINO_MAX_CONSECUTIVE_SYNC_TIMEOUTS:
                    logger.warning(
                        "OpenVINO detector %s sync inference timeout (%d/%d, timeout=%.1fs, "
                        "request_active=%s, retired_requests=%d, active_jobs=%d); keeping detector enabled",
                        getattr(self_det, "model_name", "unknown"),
                        streak,
                        OPENVINO_MAX_CONSECUTIVE_SYNC_TIMEOUTS,
                        timeout_sec,
                        request_active,
                        retired_count,
                        active_jobs,
                    )
                    return None

                message = (
                    f"OpenVINO detector {getattr(self_det, 'model_name', 'unknown')} disabled after "
                    f"{streak} consecutive sync timeouts ({timeout_sec:.1f}s)"
                )
                logger.error(
                    "%s, request_active=%s, retired_requests=%d, active_jobs=%d",
                    message,
                    request_active,
                    retired_count,
                    active_jobs,
                )
                self_det._openvino_available = False
                self_det._openvino_unavailable_reason = message
                return False

        _patch(YOLO26OpenVINOAsyncDetector, "_SYNC_WAIT_TIMEOUT", OPENVINO_HEADLESS_SYNC_TIMEOUT_SEC)
        _patch(YOLO26OpenVINOAsyncDetector, "detect_sync", _headless_detect_sync)
        installed["nte_openvino_slow_cpu_guard"] = True
    except Exception as e:
        logger.debug("Skipping OpenVINO slow-CPU hook: %s", e)
        installed["nte_openvino_slow_cpu_guard"] = False

    # 7b. Combat-entry & active-combat resilience (cloud YUV420 fallback, expanded top ROI,
    #     slow-CPU target_enemy timeout + walk-key safety, active-combat uncertain window)
    #     and gated stall diagnostics for CombatCheck / BaseCombatTask.
    try:
        from src.combat.BaseCombatTask import BaseCombatTask
        from src.combat.CombatCheck import CombatCheck, CombatDetectPhase

        orig_try_enter_combat = _ORIGINALS.get((CombatCheck, "_try_enter_combat"), CombatCheck._try_enter_combat)
        orig_find_target = _ORIGINALS.get((CombatCheck, "find_target"), CombatCheck.find_target)
        orig_target_enemy = _ORIGINALS.get((CombatCheck, "target_enemy"), CombatCheck.target_enemy)
        orig_update_combat_detect_state = _ORIGINALS.get(
            (CombatCheck, "_update_combat_detect_state"),
            CombatCheck._update_combat_detect_state,
        )
        orig_walk_until_combat = _ORIGINALS.get((BaseCombatTask, "walk_until_combat"), BaseCombatTask.walk_until_combat)
        orig_combat_once = _ORIGINALS.get((BaseCombatTask, "combat_once"), BaseCombatTask.combat_once)
        diag_logs_dir = logs_dir

        def _is_passive_autocombat_task(self_task: Any) -> bool:
            try:
                from src.tasks.trigger.AutoCombatTask import AutoCombatTask

                return isinstance(self_task, AutoCombatTask)
            except Exception:
                return False

        def _maybe_log_combat_stall(self_task: Any, cap: Any, reason: str, *, force_after_walk: bool = False) -> None:
            now = time.monotonic()
            last_diag = float(getattr(self_task, "_headless_combat_last_diag_at", 0.0) or 0.0)
            if now - last_diag < COMBAT_STALL_DIAG_COOLDOWN_SEC:
                return
            if not force_after_walk:
                last_fail = float(getattr(self_task, "_headless_combat_last_fail_at", 0.0) or 0.0)
                stall_since = getattr(self_task, "_headless_combat_stall_since", None)
                if stall_since is None or (now - last_fail) > COMBAT_STALL_GAP_RESET_SEC:
                    self_task._headless_combat_stall_since = now
                    self_task._headless_combat_last_fail_at = now
                    return
                self_task._headless_combat_last_fail_at = now
                elapsed = now - float(stall_since)
                if elapsed < COMBAT_STALL_DIAG_THRESHOLD_SEC:
                    return
                reason = f"{reason}({elapsed:.1f}s)"
            self_task._headless_combat_last_diag_at = now
            _emit_combat_stall_diagnostic(self_task, cap, reason=reason, logs_dir=diag_logs_dir)

        def _headless_find_target(
            self_task: Any,
            sync: bool = False,
            frame: Any = None,
            force: bool = False,
        ) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_find_target(self_task, sync=sync, frame=frame, force=force)

            if frame is None:
                frame = self_task.frame
            box = self_task.box_of_screen(0.0840, HEADLESS_TARGET_ROI_TOP, 0.9030, 0.8694)
            result = self_task.openvino_detect(
                frame=frame,
                sync=sync,
                box=box,
                threshold=0.65,
                force=force,
                mask_regions=self_task._TARGET_MASK_REGIONS,
                model=self_task._TARGET_MODEL,
                label="target",
            )
            if not result:
                return result

            max_conf = max(result, key=lambda x: x.confidence)
            if max_conf.confidence > 0.8:
                return max_conf

            detect_frame = self_task.get_last_openvino_image(self_task._TARGET_MODEL)
            if detect_frame is None:
                return result

            import cv2
            from ok import Box
            from src.utils import image_utils as iu

            target = False
            for det_box in result:
                if not isinstance(det_box, Box):
                    continue
                cropped = det_box.crop_frame(detect_frame)
                mask = iu.binarize_bgr_by_adaptive_brightness(cropped, offset=20, to_bgr=False)
                contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                if not contours:
                    continue
                cnt = max(contours, key=cv2.contourArea)
                area = cv2.contourArea(cnt)
                if area < 10:
                    continue
                _, _, w, h = cv2.boundingRect(cnt)
                aspect_ratio = w / float(max(h, 1))
                extent = area / float(max(w * h, 1))
                if 0.75 < aspect_ratio < 1.33 and 0.35 < extent < 0.65:
                    target = True
                    break

            if not target:
                self_task.log_info("find_target is false cause contour analysis failed")
            return target

        def _headless_target_enemy(
            self_task: Any,
            wait: bool = True,
            lv: bool = True,
            turn: bool = False,
        ) -> Any:
            cap = _get_active_capture()
            if not wait or cap is None or not cap.connected():
                return orig_target_enemy(self_task, wait=wait, lv=lv, turn=turn)

            orig_timeout = getattr(self_task, "target_enemy_time_out", 2)
            walk_dir = getattr(self_task, "_headless_walk_direction", None)
            paused_walk = False
            if walk_dir:
                try:
                    self_task.send_key_up(walk_dir)
                    paused_walk = True
                except Exception:
                    paused_walk = False

            ret = False
            raised = False
            try:
                target_model = getattr(self_task, "_TARGET_MODEL", "target")
                is_passive = _is_passive_autocombat_task(self_task)
                is_initial_entry = not bool(getattr(self_task, "_in_combat", False))
                if is_initial_entry:
                    base_wall_cap = HEADLESS_TARGET_ENEMY_TIMEOUT_SEC
                    effective_timeout = max(float(orig_timeout), base_wall_cap)
                    if turn:
                        effective_timeout += 2.5
                elif turn:
                    effective_timeout = max(float(orig_timeout) + 2.5, HEADLESS_TARGET_ENEMY_TURN_WALL_CAP_SEC)
                else:
                    effective_timeout = max(float(orig_timeout), min(HEADLESS_TARGET_ENEMY_TIMEOUT_SEC, 6.0))
                self_task.target_enemy_time_out = effective_timeout

                def _openvino_ok() -> bool:
                    try:
                        return bool(self_task.openvino_available(target_model))
                    except Exception:
                        return False

                def _has_fresh_cached_target() -> bool:
                    """Fast non-blocking check of already-completed async OpenVINO results."""
                    if not is_initial_entry:
                        return False
                    try:
                        if not _openvino_ok():
                            return False
                        from ok import og

                        app = getattr(og, "my_app", None)
                        detector = (
                            app.get_openvino_detector(target_model, wait=False)
                            if app is not None and callable(getattr(app, "get_openvino_detector", None))
                            else None
                        )
                        if detector is None:
                            return False
                        latest = getattr(detector, "latest_results", None)
                        if not latest:
                            return False
                        if isinstance(latest, list):
                            return any(float(getattr(b, "confidence", 0.0)) >= 0.75 for b in latest)
                        return bool(latest)
                    except Exception:
                        return False

                def _verify_post_click() -> bool:
                    if not self_task.is_in_team():
                        return False
                    if self_task.is_boss():
                        return True
                    if self_task.combat_detect(lv=lv):
                        return True
                    if not is_passive:
                        ov_ok = _openvino_ok()
                        if is_initial_entry or not ov_ok:
                            has_visible_enemy_ui = False
                            if is_initial_entry:
                                try:
                                    has_visible_enemy_ui = bool(self_task.find_lv())
                                except Exception:
                                    has_visible_enemy_ui = False
                            if not has_visible_enemy_ui:
                                try:
                                    has_visible_enemy_ui = bool(
                                        self_task.has_health_bar() or _has_cloud_red_health_bar(self_task)
                                    )
                                except Exception as fb_err:
                                    logger.debug("Headless target_enemy health-bar fallback skipped: %s", fb_err)
                            if has_visible_enemy_ui:
                                logger.info(
                                    "Headless target_enemy fallback confirmed via visible enemy UI "
                                    "(task=%s, initial_entry=%s, openvino_available=%s)",
                                    type(self_task).__name__,
                                    is_initial_entry,
                                    ov_ok,
                                )
                                return True
                    return False

                # Fast non-blocking pre-check: NEVER burn timeout on detect_sync before middle_click!
                if self_task.is_in_team():
                    if self_task.is_boss() or _has_fresh_cached_target():
                        ret = True
                        return True

                logger.info(
                    "Headless targeting enemy (min_attempts=%d, wall_cap=%.1fs, turn=%s, lv=%s)",
                    HEADLESS_TARGET_ENEMY_MIN_ATTEMPTS,
                    effective_timeout,
                    turn,
                    lv,
                )
                clock_obj = getattr(self_task, "clock", None)
                now_fn = getattr(clock_obj, "now", None)
                start_clock = float(now_fn()) if callable(now_fn) else time.monotonic()
                timer = self_task.clock.timer(timeout=effective_timeout)
                sound_pause_bonus = 0.0
                attempts = 0
                while attempts < HEADLESS_TARGET_ENEMY_MAX_ATTEMPTS:
                    now_clock = float(now_fn()) if callable(now_fn) else time.monotonic()
                    budget_expired = (
                        (now_clock - start_clock) >= (effective_timeout + sound_pause_bonus)
                        if sound_pause_bonus > 0.0
                        else timer.expired()
                    )
                    if attempts >= HEADLESS_TARGET_ENEMY_MIN_ATTEMPTS and budget_expired:
                        break
                    attempts += 1
                    iter_start = float(now_fn()) if callable(now_fn) else time.monotonic()
                    seq_before = int(getattr(self_task, "sound_action_seq", 0) or 0)
                    if self_task.is_in_team():
                        if turn:
                            self_task.send_key("a", down_time=0.1)
                            self_task.sleep(0.3)
                        self_task.middle_click()
                        self_task.sleep(HEADLESS_TARGET_ENEMY_POST_CLICK_SLEEP_SEC)
                        self_task.next_frame()
                        if _verify_post_click():
                            ret = True
                            return True
                    else:
                        self_task.next_frame()
                    seq_after = int(getattr(self_task, "sound_action_seq", 0) or 0)
                    if seq_after > seq_before and sound_pause_bonus < HEADLESS_TARGET_ENEMY_SOUND_PAUSE_CAP_SEC:
                        iter_elapsed = max(
                            0.0,
                            (float(now_fn()) if callable(now_fn) else time.monotonic()) - iter_start,
                        )
                        sound_pause_bonus = min(
                            HEADLESS_TARGET_ENEMY_SOUND_PAUSE_CAP_SEC,
                            sound_pause_bonus + iter_elapsed,
                        )
                ret = False
                return False
            except BaseException:
                raised = True
                raise
            finally:
                self_task.target_enemy_time_out = orig_timeout
                if (
                    not raised
                    and paused_walk
                    and not ret
                    and getattr(self_task, "_headless_walk_direction", None) == walk_dir
                ):
                    try:
                        self_task.send_key_down(walk_dir)
                    except Exception:
                        pass

        def _headless_update_combat_detect_state(self_task: Any, combat_detect: Any) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_update_combat_detect_state(self_task, combat_detect)

            state = getattr(self_task, "combat_detect_state", None)
            policy = getattr(self_task, "combat_detect_policy", None)
            was_uncertain = state is not None and state.uncertain_until is not None
            target_model = getattr(self_task, "_TARGET_MODEL", "target")

            latency = 0.0
            try:
                from ok import og

                app = getattr(og, "my_app", None)
                detector = (
                    app.get_openvino_detector(target_model, wait=False)
                    if app is not None and callable(getattr(app, "get_openvino_detector", None))
                    else None
                )
                latency = float(getattr(detector, "latency", 0.0) or 0.0)
            except Exception:
                latency = 0.0

            min_uncertain = max(
                HEADLESS_COMBAT_UNCERTAIN_MIN_SEC,
                latency * HEADLESS_COMBAT_UNCERTAIN_LATENCY_MULT,
            )
            orig_uncertain = getattr(policy, "uncertain_seconds", None) if policy is not None else None
            try:
                if policy is not None and orig_uncertain is not None:
                    policy.uncertain_seconds = max(float(orig_uncertain), min_uncertain)
                phase = orig_update_combat_detect_state(self_task, combat_detect)
            finally:
                if policy is not None and orig_uncertain is not None:
                    policy.uncertain_seconds = orig_uncertain

            if not was_uncertain and phase is CombatDetectPhase.UNCERTAIN:
                try:
                    clear_fn = getattr(self_task, "openvino_clear_cache", None)
                    if callable(clear_fn):
                        clear_fn(target_model)
                except Exception as clear_err:
                    logger.debug("Skipping openvino_clear_cache on UNCERTAIN transition: %s", clear_err)
            return phase

        def _headless_try_enter_combat(self_task: Any) -> Any:
            result = orig_try_enter_combat(self_task)
            if result:
                self_task._headless_combat_stall_since = None
                self_task._headless_combat_last_fail_at = 0.0
                return result

            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return result

            is_passive_trigger = _is_passive_autocombat_task(self_task)
            if not is_passive_trigger:
                try:
                    in_team_ok = bool(self_task.is_in_team())
                except Exception:
                    in_team_ok = False
                now = time.monotonic()
                walk_dir = getattr(self_task, "_headless_walk_direction", None)

                # Mid-walk periodic middle_click re-lock so sprinting characters lock on as
                # soon as enemies enter range instead of running past them into the far wall.
                if in_team_ok and walk_dir:
                    last_relock = float(getattr(self_task, "_headless_walk_last_relock_at", 0.0) or 0.0)
                    if last_relock <= 0.0:
                        self_task._headless_walk_last_relock_at = now
                    elif now - last_relock >= HEADLESS_WALK_RELOCK_INTERVAL_SEC:
                        self_task._headless_walk_last_relock_at = now
                        self_task._headless_walk_relock_count = (
                            int(getattr(self_task, "_headless_walk_relock_count", 0) or 0) + 1
                        )
                        try:
                            self_task.middle_click()
                        except Exception as relock_err:
                            logger.debug("Headless mid-walk middle_click skipped: %s", relock_err)

                if result is None and in_team_ok:
                    fallback_source = ""
                    if _has_cloud_red_health_bar(self_task):
                        fallback_source = "cloud_health_bar"
                    else:
                        # Avoid saturating low-core CPUs with continuous OpenVINO polling:
                        # skip during walk_until_combat until after a mid-walk middle_click,
                        # and throttle async find_target polls to >= 2.0s intervals.
                        walk_relocks = int(getattr(self_task, "_headless_walk_relock_count", 0) or 0)
                        allow_ov_poll = (not walk_dir) or (walk_relocks > 0)
                        last_ov_poll = float(getattr(self_task, "_headless_try_enter_last_ov_at", 0.0) or 0.0)
                        if allow_ov_poll and (
                            last_ov_poll <= 0.0 or (now - last_ov_poll) >= HEADLESS_TRY_ENTER_TARGET_INTERVAL_SEC
                        ):
                            self_task._headless_try_enter_last_ov_at = now
                            try:
                                if self_task.openvino_available(self_task._TARGET_MODEL):
                                    target_res = self_task.find_target(sync=False)
                                    if target_res and (
                                        target_res is True or float(getattr(target_res, "confidence", 0.0)) >= 0.75
                                    ):
                                        fallback_source = "openvino_target"
                            except Exception as ov_err:
                                logger.debug("Headless combat target fallback check failed: %s", ov_err)

                    if fallback_source:
                        logger.info(
                            "Headless cloud combat-entry fallback triggered (task=%s, source=%s)",
                            type(self_task).__name__,
                            fallback_source,
                        )
                        skip_target = not self_task.openvino_available(self_task._TARGET_MODEL)
                        if fallback_source == "cloud_health_bar":
                            if not self_task.target_enemy(wait=True, lv=skip_target):
                                _maybe_log_combat_stall(self_task, cap, "in_combat_stall")
                                return False
                        self_task._in_combat = self_task.load_chars()
                        if self_task._in_combat:
                            self_task._headless_combat_stall_since = None
                            self_task._headless_combat_last_fail_at = 0.0
                        return self_task._in_combat

                # Scoped recovery inside BaseCombatTask.combat_once() initial entry wait:
                # if walk_until_combat overshot or target_enemy failed, actively snap camera /
                # unwedge from walls & pillars instead of standing paralyzed for 200s.
                if (
                    in_team_ok
                    and not walk_dir
                    and bool(getattr(self_task, "_headless_in_combat_once", False))
                    and not bool(getattr(self_task, "_in_combat", False))
                ):
                    wait_since = float(getattr(self_task, "_headless_combat_once_entered_at", 0.0) or 0.0)
                    if wait_since <= 0.0:
                        wait_since = now
                        self_task._headless_combat_once_entered_at = wait_since
                    last_rec = float(getattr(self_task, "_headless_combat_once_last_recovery_at", 0.0) or 0.0)
                    if (now - wait_since) >= HEADLESS_COMBAT_ONCE_RECOVERY_DELAY_SEC and (
                        last_rec <= 0.0 or (now - last_rec) >= HEADLESS_COMBAT_ONCE_RECOVERY_INTERVAL_SEC
                    ):
                        step = int(getattr(self_task, "_headless_combat_once_recovery_step", 0) or 0) + 1
                        self_task._headless_combat_once_recovery_step = step
                        self_task._headless_combat_once_last_recovery_at = now
                        action_desc = "middle_click"
                        try:
                            if step % 2 == 0:
                                move_key = "s" if (step // 2) % 2 == 1 else "a"
                                action_desc = f"{move_key}+middle_click"
                                self_task.send_key(move_key, down_time=HEADLESS_COMBAT_ONCE_UNWEDGE_HOLD_SEC)
                                self_task.sleep(0.15)
                            self_task.middle_click()
                            self_task.sleep(HEADLESS_TARGET_ENEMY_POST_CLICK_SLEEP_SEC)
                            self_task.next_frame()
                        except Exception as rec_err:
                            logger.debug("Headless combat_once recovery action skipped: %s", rec_err)

                        signal = ""
                        try:
                            if self_task.is_boss():
                                signal = "boss"
                        except Exception:
                            pass
                        if not signal:
                            try:
                                if bool(self_task.find_lv()):
                                    signal = "lv"
                            except Exception:
                                pass
                        if not signal:
                            try:
                                if self_task.has_health_bar():
                                    signal = "health_bar"
                            except Exception:
                                pass
                        if not signal and _has_cloud_red_health_bar(self_task):
                            signal = "cloud_health_bar"
                        if not signal:
                            try:
                                if self_task.openvino_available(self_task._TARGET_MODEL):
                                    t_res = self_task.find_target(sync=True)
                                    if t_res:
                                        signal = "openvino_target"
                            except Exception as rec_ov_err:
                                logger.debug("Headless combat_once recovery OpenVINO check failed: %s", rec_ov_err)

                        if signal:
                            logger.info(
                                "Headless combat_once recovery engaged combat (task=%s, step=%d, action=%s, signal=%s)",
                                type(self_task).__name__,
                                step,
                                action_desc,
                                signal,
                            )
                            self_task._in_combat = self_task.load_chars()
                            if self_task._in_combat:
                                self_task._headless_combat_stall_since = None
                                self_task._headless_combat_last_fail_at = 0.0
                            return self_task._in_combat

            _maybe_log_combat_stall(self_task, cap, "in_combat_stall")
            return result

        def _headless_walk_until_combat(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            direction = args[0] if args else kwargs.get("direction", "w")
            now = time.monotonic()
            self_task._headless_walk_direction = direction
            self_task._headless_walk_started_at = now
            self_task._headless_walk_last_relock_at = now
            self_task._headless_walk_relock_count = 0
            try:
                ret = orig_walk_until_combat(self_task, *args, **kwargs)
            finally:
                self_task._headless_walk_direction = None
                self_task._headless_walk_started_at = 0.0
                self_task._headless_walk_last_relock_at = 0.0
                self_task._headless_walk_relock_count = 0

            if not ret:
                cap = _get_active_capture()
                if cap is not None and cap.connected():
                    _maybe_log_combat_stall(
                        self_task,
                        cap,
                        "walk_until_combat_timeout",
                        force_after_walk=True,
                    )
            else:
                self_task._headless_combat_stall_since = None
                self_task._headless_combat_last_fail_at = 0.0
            return ret

        def _headless_combat_once(self_task: Any, *args: Any, **kwargs: Any) -> Any:
            prev_flag = bool(getattr(self_task, "_headless_in_combat_once", False))
            self_task._headless_in_combat_once = True
            self_task._headless_combat_once_entered_at = time.monotonic()
            self_task._headless_combat_once_last_recovery_at = 0.0
            self_task._headless_combat_once_recovery_step = 0
            try:
                return orig_combat_once(self_task, *args, **kwargs)
            finally:
                self_task._headless_in_combat_once = prev_flag
                self_task._headless_combat_once_entered_at = 0.0
                self_task._headless_combat_once_last_recovery_at = 0.0
                self_task._headless_combat_once_recovery_step = 0

        _patch(CombatCheck, "find_target", _headless_find_target)
        _patch(CombatCheck, "target_enemy", _headless_target_enemy)
        _patch(CombatCheck, "_update_combat_detect_state", _headless_update_combat_detect_state)
        _patch(CombatCheck, "_try_enter_combat", _headless_try_enter_combat)
        _patch(BaseCombatTask, "walk_until_combat", _headless_walk_until_combat)
        _patch(BaseCombatTask, "combat_once", _headless_combat_once)
        installed["nte_combat_cloud_guard"] = True
    except Exception as e:
        logger.debug("Skipping CombatCheck/BaseCombatTask headless cloud hook: %s", e)
        installed["nte_combat_cloud_guard"] = False

    # 9. Guard BaseNTETask._get_health_snapshot / is_health_changed against None frames from next_frame() timeouts
    try:
        from src.tasks.BaseNTETask import BaseNTETask

        orig_get_health_snapshot = _ORIGINALS.get(
            (BaseNTETask, "_get_health_snapshot"), BaseNTETask._get_health_snapshot
        )
        orig_is_health_changed = _ORIGINALS.get(
            (BaseNTETask, "is_health_changed"), BaseNTETask.is_health_changed
        )

        def _headless_get_health_snapshot(self_task: Any, frame: Any) -> Any:
            if frame is None:
                frame = getattr(self_task, "frame", None)
            if frame is None:
                return None
            return orig_get_health_snapshot(self_task, frame)

        def _headless_is_health_changed(self_task: Any, frame: Any) -> Any:
            if frame is None:
                frame = getattr(self_task, "frame", None)
            if frame is None:
                return None
            return orig_is_health_changed(self_task, frame)

        _patch(BaseNTETask, "_get_health_snapshot", _headless_get_health_snapshot)
        _patch(BaseNTETask, "is_health_changed", _headless_is_health_changed)
        installed["nte_health_snapshot_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseNTETask health snapshot guard hook: %s", e)
        installed["nte_health_snapshot_guard"] = False

    # 10. Prevent premature BaseChar.click_skill/click_ultimate combat aborts under cloud latency:
    #     check not in_team / not available() BEFORE declaring TIMEOUT, give skill timeout slack,
    #     and do not abort combat_once while enemies remain visibly present.
    try:
        from src.char.BaseChar import BaseChar, _AvailableActionStatus

        orig_check_avail_result = _ORIGINALS.get(
            (BaseChar, "_check_available_action_result"),
            BaseChar._check_available_action_result,
        )
        orig_finish_skill_action = _ORIGINALS.get(
            (BaseChar, "_finish_skill_action"),
            BaseChar._finish_skill_action,
        )
        orig_finish_ult_action = _ORIGINALS.get(
            (BaseChar, "_finish_ultimate_action"),
            BaseChar._finish_ultimate_action,
        )

        def _headless_check_available_action_result(
            self_char: Any,
            action_type: Any,
            result: Any,
            start: Any,
            time_out: Any,
            available: Any,
        ) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_check_avail_result(
                    self_char, action_type, result, start, time_out, available
                )

            now = self_char.clock.now()
            elapsed = now - start
            effective_timeout = max(float(time_out or 0.0), HEADLESS_SKILL_TIME_OUT_SEC)

            # Check release / animation transitions BEFORE timeout so a skill that already cast
            # (e.g. CD 15.1 / 15.8 on screen) is never misclassified as TIMEOUT after a stall.
            if not self_char.task.is_in_team():
                if not result.sent:
                    return _AvailableActionStatus.UNAVAILABLE
                self_char.logger.debug(f"{action_type} in_animation, sent={result.sent}")
                self_char.task.in_animation = True
                result.animation_start = result.action_time or now
                return _AvailableActionStatus.ANIMATION
            if not available():
                if not result.sent:
                    return _AvailableActionStatus.UNAVAILABLE
                self_char.logger.debug(f"{action_type} not available, sent={result.sent}")
                return _AvailableActionStatus.RELEASED
            if elapsed > effective_timeout:
                result.timed_out = True
                return _AvailableActionStatus.TIMEOUT

            self_char.check_combat()
            return _AvailableActionStatus.CONTINUE

        def _headless_finish_skill_action(self_char: Any, result: Any, post_sleep: float = 0) -> bool:
            cap = _get_active_capture()
            if (
                cap is not None
                and cap.connected()
                and getattr(result, "timed_out", False)
                and _has_visible_combat_enemy(self_char.task)
            ):
                logger.warning(
                    "Headless click_skill timed out while enemies remain visible (char=%s); "
                    "continuing combat instead of aborting combat_once",
                    getattr(self_char, "ufn_name", repr(self_char)),
                )
                return False
            return orig_finish_skill_action(self_char, result, post_sleep=post_sleep)

        def _headless_finish_ultimate_action(self_char: Any, result: Any, send_click: bool) -> bool:
            cap = _get_active_capture()
            if (
                cap is not None
                and cap.connected()
                and getattr(result, "timed_out", False)
                and _has_visible_combat_enemy(self_char.task)
            ):
                logger.warning(
                    "Headless click_ultimate timed out while enemies remain visible (char=%s); "
                    "continuing combat instead of aborting combat_once",
                    getattr(self_char, "ufn_name", repr(self_char)),
                )
                return False
            return orig_finish_ult_action(self_char, result, send_click)

        _patch(BaseChar, "_check_available_action_result", _headless_check_available_action_result)
        _patch(BaseChar, "_finish_skill_action", _headless_finish_skill_action)
        _patch(BaseChar, "_finish_ultimate_action", _headless_finish_ultimate_action)
        installed["nte_skill_timeout_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseChar skill timeout guard hook: %s", e)
        installed["nte_skill_timeout_guard"] = False

    # 11. Harden post-combat reward claiming in AnomalyTask & AnomalyPilgrimage:
    #     bounded-pulse walk + atomic release_and_press('f') + overshoot step-back +
    #     lalt+click fallback + fast reset (no wasted click when in_team=True) +
    #     early abort on domain auto-exit + in-domain first-miss diagnostic screenshot.
    try:
        from src.tasks.onetime.AnomalyTask import AnomalyTask

        orig_anomaly_do_combat_and_claim = _ORIGINALS.get(
            (AnomalyTask, "do_combat_and_claim"), AnomalyTask.do_combat_and_claim
        )

        def _headless_anomaly_do_combat_and_claim(self_task: Any, double: bool) -> bool:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_anomaly_do_combat_and_claim(self_task, double)

            self_task.log_info("开始执行战斗流程")
            self_task.walk_until_combat(run=True, delay=1)
            self_task.combat_once()

            # Guard against premature combat exit (e.g. target_enemy interrupted by dodge
            # while enemies remain alive): re-enter combat_once() before hunting for a chest.
            for reentry in range(HEADLESS_ANOMALY_COMBAT_REENTRY_MAX):
                if _is_domain_exited(self_task, confirm_frame=False):
                    break
                has_chest = False
                try:
                    has_chest = bool(self_task.find_interac()) or bool(self_task.find_treasure())
                except Exception:
                    has_chest = False
                if has_chest:
                    break
                if _has_visible_combat_enemy(self_task):
                    logger.warning(
                        "Headless anomaly combat re-entry (%d/%d): enemy UI still visible after combat_once()",
                        reentry + 1,
                        HEADLESS_ANOMALY_COMBAT_REENTRY_MAX,
                    )
                    self_task.combat_once()
                    continue
                break

            self_task.log_info("战斗结束，正在前往领取奖励")

            claim_started_at = time.monotonic()
            domain_exited = [False]
            in_domain_diag_emitted = [False]
            last_telemetry: list[dict[str, Any]] = [{}]

            def action() -> Any:
                if _is_domain_exited(self_task, confirm_frame=True):
                    domain_exited[0] = True
                    last_telemetry[0] = {
                        "in_domain": False,
                        "elapsed_ms": int((time.monotonic() - claim_started_at) * 1000),
                    }
                    logger.info(
                        "Headless anomaly claim aborted early: already exited domain (find_exit=False)"
                    )
                    return _ABORT_DOMAIN_EXITED

                walk_info = _headless_pulse_walk_to_target(
                    self_task,
                    find_function=self_task.find_treasure,
                    end_condition=self_task.find_interac,
                    time_out=HEADLESS_CLAIM_WALK_TIMEOUT_SEC,
                    y_offset=0.1,
                    x_threshold=0.15,
                    fallback_walk=self_task.walk_to_treasure,
                    press_f_on_hit=True,
                    check_domain_exit=True,
                )
                if walk_info.get("exited_domain"):
                    domain_exited[0] = True
                    last_telemetry[0] = {
                        "walked": False,
                        "last_dir": walk_info.get("last_direction"),
                        "pulses": walk_info.get("pulses", 0),
                        "in_domain": False,
                        "elapsed_ms": int((time.monotonic() - claim_started_at) * 1000),
                    }
                    logger.info(
                        "Headless anomaly claim aborted early during walk: exited domain (find_exit=False)"
                    )
                    return _ABORT_DOMAIN_EXITED

                claims_found, telemetry = _headless_interact_and_wait_claim(
                    self_task,
                    claim_check=self_task.find_all_claim,
                    walk_info=walk_info,
                    timeout_sec=HEADLESS_CLAIM_WAIT_TIMEOUT_SEC,
                )
                in_domain_now = not _is_domain_exited(self_task, confirm_frame=True)
                telemetry["in_domain"] = in_domain_now
                telemetry["elapsed_ms"] = int((time.monotonic() - claim_started_at) * 1000)
                last_telemetry[0] = telemetry

                if claims_found:
                    return claims_found

                if not in_domain_now:
                    domain_exited[0] = True
                    logger.info(
                        "Headless anomaly claim aborted early after interact wait: exited domain (find_exit=False)"
                    )
                    return _ABORT_DOMAIN_EXITED

                if not in_domain_diag_emitted[0]:
                    in_domain_diag_emitted[0] = True
                    _emit_claim_miss_diagnostic(
                        self_task,
                        cap,
                        reason="anomaly_claim_miss_in_domain",
                        logs_dir=logs_dir,
                        extra=telemetry,
                    )
                return None

            def reset() -> None:
                if domain_exited[0] or _is_domain_exited(self_task, confirm_frame=True):
                    domain_exited[0] = True
                    return
                if self_task.find_all_claim():
                    return
                in_team = True
                try:
                    if callable(getattr(self_task, "is_in_team", None)):
                        in_team = bool(self_task.is_in_team())
                except Exception:
                    in_team = True
                if not in_team:
                    # Only click empty area to dismiss an unexpected overlay/modal when not in team HUD.
                    self_task.operate_click(0.839, 0.347, after_sleep=2)
                    return
                # Already in team HUD: avoid wasting 15-25s and triggering a basic attack;
                # instead rotate camera to re-acquire the chest if neither interactable nor treasure is visible.
                has_interac = False
                has_treasure = False
                try:
                    has_interac = bool(self_task.find_interac())
                except Exception:
                    has_interac = False
                if not has_interac:
                    try:
                        has_treasure = bool(self_task.find_treasure())
                    except Exception:
                        has_treasure = False
                if not has_interac and not has_treasure:
                    rot = getattr(self_task, "rotate_and_find_treasure", None)
                    if callable(rot):
                        rot()

            self_task.rotate_and_find_treasure()
            claims = self_task.retry_on_action(action, reset_action=reset)
            if not claims or claims is _ABORT_DOMAIN_EXITED:
                if not in_domain_diag_emitted[0]:
                    _emit_claim_miss_diagnostic(
                        self_task,
                        cap,
                        reason=(
                            "anomaly_claim_domain_exited"
                            if claims is _ABORT_DOMAIN_EXITED
                            else "anomaly_claim_miss"
                        ),
                        logs_dir=logs_dir,
                        extra=last_telemetry[0] or None,
                    )
                return False

            if double:
                box = max(claims, key=lambda x: x.x)
            else:
                box = min(claims, key=lambda x: x.x)
            btn = box.copy(x_offset=box.width * 3)
            self_task.operate_click(btn)
            return True

        _patch(AnomalyTask, "do_combat_and_claim", _headless_anomaly_do_combat_and_claim)
        installed["nte_anomaly_claim_guard"] = True
    except Exception as e:
        logger.debug("Skipping AnomalyTask reward claim guard hook: %s", e)
        installed["nte_anomaly_claim_guard"] = False

    try:
        from src.tasks.onetime.AnomalyPilgrimage import AnomalyPilgrimage

        orig_pilgrimage_claim = _ORIGINALS.get(
            (AnomalyPilgrimage, "claim_target_reward"), AnomalyPilgrimage.claim_target_reward
        )

        def _headless_pilgrimage_claim_target_reward(self_task: Any) -> bool:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_pilgrimage_claim(self_task)

            claim_box = self_task.box_of_screen(*self_task.REWARD_CLAIM_BOX, hcenter=True)
            exit_box = self_task.box_of_screen(*self_task.REWARD_EXIT_BOX, hcenter=True)
            retry_box = self_task.box_of_screen(*self_task.REWARD_RETRY_BOX, hcenter=True)

            def reward_confirmed() -> Any:
                return self_task.find_confirm(box=exit_box) and self_task.find_confirm(box=retry_box)

            if reward_confirmed():
                return True
            if not self_task.find_confirm(box=claim_box):
                self_task.rotate_and_find(
                    find=self_task.find_boss_claim,
                    interrupt=self_task.find_interac,
                    count=8,
                    recenter_delay=0.05,
                )
                walk_info = _headless_pulse_walk_to_target(
                    self_task,
                    find_function=self_task.find_boss_claim,
                    end_condition=self_task.find_interac,
                    time_out=HEADLESS_CLAIM_WALK_TIMEOUT_SEC,
                    y_offset=0.05,
                    x_threshold=0.1,
                    fallback_walk=lambda: self_task.walk_to_box(
                        find_function=self_task.find_boss_claim,
                        end_condition=self_task.find_interac,
                        x_threshold=0.1,
                    ),
                    press_f_on_hit=True,
                    check_domain_exit=False,
                )
                claimed_ui, telemetry = _headless_interact_and_wait_claim(
                    self_task,
                    claim_check=lambda: self_task.find_confirm(box=claim_box),
                    walk_info=walk_info,
                    timeout_sec=HEADLESS_CLAIM_WAIT_TIMEOUT_SEC,
                )
                if not claimed_ui:
                    _emit_claim_miss_diagnostic(
                        self_task,
                        cap,
                        reason="pilgrimage_claim_miss",
                        logs_dir=logs_dir,
                        extra=telemetry,
                    )
                    return False
            self_task.wait_click_confirm(range=self_task.REWARD_CLAIM_BOX, raise_if_not_found=False)
            return bool(self_task.wait_until(reward_confirmed, time_out=20, settle_time=0.5))

        _patch(AnomalyPilgrimage, "claim_target_reward", _headless_pilgrimage_claim_target_reward)
        installed["nte_pilgrimage_claim_guard"] = True
    except Exception as e:
        logger.debug("Skipping AnomalyPilgrimage reward claim guard hook: %s", e)
        installed["nte_pilgrimage_claim_guard"] = False

    # 12. Give BaseNTETask.click_map_teleport extra headroom under headless cloud latency
    #     so FountainTask map zoom/icon detection doesn't starve on its 5s default timeout.
    try:
        from src.tasks.BaseNTETask import BaseNTETask

        orig_click_map_teleport = _ORIGINALS.get(
            (BaseNTETask, "click_map_teleport"), BaseNTETask.click_map_teleport
        )

        def _headless_click_map_teleport(
            self_task: Any,
            box: Any,
            zoom: Any = "low",
            threshold: float = 0.7,
            time_out: float = 5,
        ) -> Any:
            cap = _get_active_capture()
            if cap is not None and cap.connected():
                time_out = max(float(time_out), HEADLESS_MAP_TELEPORT_TIMEOUT_SEC)
            return orig_click_map_teleport(
                self_task,
                box,
                zoom=zoom,
                threshold=threshold,
                time_out=time_out,
            )

        _patch(BaseNTETask, "click_map_teleport", _headless_click_map_teleport)
        installed["nte_map_teleport_timeout"] = True
    except Exception as e:
        logger.debug("Skipping click_map_teleport timeout hook: %s", e)
        installed["nte_map_teleport_timeout"] = False

    # 12b. Prevent BaseNTETask.open_map() double-'m' toggle under headless cloud latency:
    #      upstream sends 'm' with interval=2s, which fires a 2nd 'm' when send_key('m') takes
    #      1.5-3.2s and closes the map right as map_zoom_in renders.
    try:
        from src.Labels import Labels
        from src.tasks.BaseNTETask import BaseNTETask

        orig_open_map = _ORIGINALS.get((BaseNTETask, "open_map"), BaseNTETask.open_map)

        def _headless_open_map(self_task: Any, zoom: Any = "mid") -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_open_map(self_task, zoom=zoom)

            def _wait_open() -> None:
                self_task.wait_until(
                    lambda: self_task.find_one(Labels.map_zoom_in),
                    time_out=30,
                    pre_action=lambda: self_task.send_key("m", interval=HEADLESS_OPEN_MAP_KEY_INTERVAL_SEC),
                    settle_time=0.4,
                    raise_if_not_found=True,
                )

            def _apply_zoom() -> None:
                if zoom is None:
                    return
                if isinstance(zoom, str):
                    if zoom == "max":
                        self_task.operate_click(0.050, 0.372)
                    elif zoom == "mid":
                        self_task.operate_click(0.050, 0.526)
                    elif zoom == "low":
                        self_task.operate_click(0.050, 0.590)
                    elif zoom == "min":
                        self_task.operate_click(0.050, 0.680)
                elif callable(zoom):
                    zoom()

            _wait_open()
            self_task.sleep(1)
            _apply_zoom()
            self_task.sleep(0.5)
            # Guard against a late toggle closing the map right after zoom click.
            if not self_task.find_one(Labels.map_zoom_in):
                logger.info("Headless BaseNTETask.open_map detected map closed after zoom; reopening once")
                _wait_open()
                self_task.sleep(1)
                _apply_zoom()
                self_task.sleep(0.5)

        _patch(BaseNTETask, "open_map", _headless_open_map)
        installed["nte_open_map_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseNTETask.open_map guard hook: %s", e)
        installed["nte_open_map_guard"] = False

    # 13. Harden CinemaDateTask._open_date_invite under Welink cloud NPC dialogue:
    #     after 2 plain clicks on '请给我两张票吧', escalate to alternating send_key('f')
    #     and lalt+click, and cleanly exit the NPC dialogue on timeout before re-raising.
    try:
        from src.Labels import Labels
        from src.tasks.daily.CinemaDateTask import CinemaDateTask

        orig_cinema_open_date_invite = _ORIGINALS.get(
            (CinemaDateTask, "_open_date_invite"), CinemaDateTask._open_date_invite
        )
        orig_cinema_find_selectable_target = _ORIGINALS.get(
            (CinemaDateTask, "_find_selectable_target"), CinemaDateTask._find_selectable_target
        )
        orig_cinema_run_date = _ORIGINALS.get(
            (CinemaDateTask, "run_cinema_date"), CinemaDateTask.run_cinema_date
        )

        def _headless_cinema_find_selectable_target(self_task: Any) -> Any:
            boxes = orig_cinema_find_selectable_target(self_task)
            if boxes:
                return boxes
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return boxes
            frame = getattr(self_task, "frame", None)
            if frame is None:
                return boxes
            try:
                from src.utils import image_utils as iu

                search_box = self_task.box_of_screen(0.907, 0.232, 0.947, 0.907, hcenter=True)
                fallback = iu.find_color_enriched_regions(
                    HEADLESS_CINEMA_SELECTABLE_GREEN_COLOR, search_box, frame
                )
                if fallback:
                    logger.info(
                        "Headless CinemaDateTask._find_selectable_target cloud color fallback matched %d target(s)",
                        len(fallback),
                    )
                return fallback
            except Exception as exc:
                logger.debug("CinemaDateTask cloud color fallback skipped: %s", exc)
                return boxes

        def _headless_cinema_open_date_invite(self_task: Any) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_cinema_open_date_invite(self_task)

            box = self_task.box_of_screen(0.960, 0.031, 0.984, 0.073, hcenter=True)

            def in_panel() -> Any:
                return self_task.find_one(Labels.close_button, box=box)

            dialog_attempts = [0]
            last_dialog_action_at: list[float | None] = [None]

            def action() -> None:
                if self_task.is_in_team():
                    self_task.send_interac(handle_claim=False)
                    return
                if in_panel():
                    return
                now_t = _task_now(self_task)
                if (
                    last_dialog_action_at[0] is not None
                    and (now_t - last_dialog_action_at[0]) < HEADLESS_CINEMA_DIALOG_CLICK_INTERVAL_SEC
                ):
                    return
                last_dialog_action_at[0] = now_t
                dialog_attempts[0] += 1
                attempt = dialog_attempts[0]
                if attempt <= HEADLESS_CINEMA_DIALOG_PLAIN_CLICKS:
                    self_task.operate_click(0.715, 0.543)
                elif (attempt - HEADLESS_CINEMA_DIALOG_PLAIN_CLICKS) % 2 == 1:
                    logger.info(
                        "Headless CinemaDateTask._open_date_invite escalating to send_key('f') (attempt=%d)",
                        attempt,
                    )
                    self_task.send_key("f", after_sleep=0.3)
                else:
                    logger.info(
                        "Headless CinemaDateTask._open_date_invite escalating to lalt+click (attempt=%d)",
                        attempt,
                    )
                    if not _lalt_click(self_task, 0.715, 0.543):
                        self_task.operate_click(0.715, 0.543)

            try:
                self_task.wait_until(in_panel, pre_action=action, time_out=20, raise_if_not_found=True)
            except Exception as err:
                if type(err).__name__ != "TaskDisabledException":
                    try:
                        if not self_task.is_in_team() and not in_panel() and _is_in_npc_dialog(self_task):
                            for exit_step in (1, 2):
                                acted = _try_escape_npc_dialog(self_task, step=exit_step)
                                if not acted:
                                    break
                                logger.info(
                                    "Headless CinemaDateTask._open_date_invite timeout cleanup: %s (step=%d)",
                                    acted,
                                    exit_step,
                                )
                                sleep_fn = getattr(self_task, "sleep", None)
                                if callable(sleep_fn):
                                    sleep_fn(0.6)
                                next_frame_fn = getattr(self_task, "next_frame", None)
                                if callable(next_frame_fn):
                                    next_frame_fn()
                                if self_task.is_in_team() or not _is_in_npc_dialog(self_task):
                                    break
                    except Exception as cleanup_err:
                        logger.debug("CinemaDateTask timeout dialog cleanup skipped: %s", cleanup_err)
                raise

            self_task.wait_until(self_task._find_selectable_target, time_out=20, raise_if_not_found=True)
            self_task.sleep(0.5)

        def _headless_cinema_run_date(self_task: Any, target: str = "") -> Any:
            ret = orig_cinema_run_date(self_task, target)
            if ret is not False:
                return ret
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return ret
            try:
                if callable(getattr(self_task, "next_frame", None)):
                    self_task.next_frame()
                if not _is_in_cinema_theater(self_task):
                    return ret
                logger.info(
                    "Headless CinemaDateTask.run_cinema_date still inside cinema theater after upstream "
                    "30s wait; running cloud-RTT-safe LALT+hover+click exit recovery."
                )
                deadline = _task_now(self_task) + HEADLESS_CINEMA_EXIT_RECOVERY_TIMEOUT_SEC
                step = 0
                while _task_now(self_task) < deadline:
                    if self_task.is_in_team():
                        self_task.sleep(1.0)
                        if self_task.is_in_team():
                            logger.info(
                                "Headless CinemaDateTask.run_cinema_date exited cinema theater cleanly (steps=%d)",
                                step,
                            )
                            return not bool(getattr(self_task, "fallback_target", False))
                    step += 1
                    acted = _click_cinema_exit_icon(self_task, step=step)
                    logger.info(
                        "Headless CinemaDateTask cinema exit attempt %d via %s",
                        step,
                        acted or "none",
                    )
                    self_task.sleep(1.5)
                    if callable(getattr(self_task, "next_frame", None)):
                        self_task.next_frame()
                if self_task.is_in_team():
                    return not bool(getattr(self_task, "fallback_target", False))
            except Exception as exit_err:
                logger.debug("CinemaDateTask cloud exit recovery skipped: %s", exit_err)
            return ret

        _patch(CinemaDateTask, "_open_date_invite", _headless_cinema_open_date_invite)
        _patch(CinemaDateTask, "_find_selectable_target", _headless_cinema_find_selectable_target)
        _patch(CinemaDateTask, "run_cinema_date", _headless_cinema_run_date)
        installed["nte_cinema_dialog_guard"] = True
    except Exception as e:
        logger.debug("Skipping CinemaDateTask dialog guard hook: %s", e)
        installed["nte_cinema_dialog_guard"] = False

    # 14. Escape stuck NPC dialogues inside BaseNTETask.is_main(esc=True):
    #     ESC cannot close NPC dialogues in NTE, so after >= 4s stuck on a dialogue screen
    #     under ensure_main(esc=True), select '离开' / bottom option (or space to advance)
    #     so one dialog stall cannot cascade across all remaining DailyRoutineTask subtasks.
    try:
        from src.tasks.BaseNTETask import BaseNTETask

        orig_is_main = _ORIGINALS.get((BaseNTETask, "is_main"), BaseNTETask.is_main)

        def _reset_dialog_escape_state(task_obj: Any, *, include_cinema: bool = False) -> None:
            task_obj._headless_dialog_stuck_since = None
            task_obj._headless_dialog_last_seen_at = None
            task_obj._headless_dialog_last_escape_at = None
            task_obj._headless_dialog_escape_step = 0
            if include_cinema:
                task_obj._headless_cinema_stuck_since = None
                task_obj._headless_cinema_last_seen_at = None
                task_obj._headless_cinema_last_escape_at = None
                task_obj._headless_cinema_escape_step = 0

        def _headless_is_main(
            self_task: Any,
            esc: bool = True,
            in_world: bool = True,
            check_exit: bool = False,
        ) -> Any:
            cap = _get_active_capture()
            # Pre-check stuck cinema theater BEFORE orig_is_main presses ESC: inside the cinema
            # theater, ESC toggles the Phone menu (hiding the top-left exit icon) instead of exiting.
            if (
                esc
                and check_exit
                and cap is not None
                and cap.connected()
                and _is_in_cinema_theater(self_task)
            ):
                now_c = _task_now(self_task)
                c_since = getattr(self_task, "_headless_cinema_stuck_since", None)
                c_last = getattr(self_task, "_headless_cinema_last_seen_at", None)
                if (
                    c_since is None
                    or c_last is None
                    or (now_c - float(c_last)) > HEADLESS_DIALOG_STUCK_GAP_RESET_SEC
                ):
                    self_task._headless_cinema_stuck_since = now_c
                    self_task._headless_cinema_last_seen_at = now_c
                    self_task._headless_cinema_last_escape_at = None
                    self_task._headless_cinema_escape_step = 0
                else:
                    self_task._headless_cinema_last_seen_at = now_c
                    if (now_c - float(c_since)) >= HEADLESS_CINEMA_IS_MAIN_ESCAPE_DELAY_SEC:
                        c_last_esc = getattr(self_task, "_headless_cinema_last_escape_at", None)
                        if (
                            c_last_esc is None
                            or (now_c - float(c_last_esc)) >= HEADLESS_DIALOG_ESCAPE_INTERVAL_SEC
                        ):
                            c_step = int(getattr(self_task, "_headless_cinema_escape_step", 0) or 0) + 1
                            self_task._headless_cinema_escape_step = c_step
                            self_task._headless_cinema_last_escape_at = now_c
                            acted = _click_cinema_exit_icon(self_task, step=c_step)
                            if acted:
                                logger.info(
                                    "Headless BaseNTETask.is_main escaping stuck cinema theater via %s "
                                    "(task=%s, stuck=%.1fs, step=%d)",
                                    acted,
                                    type(self_task).__name__,
                                    now_c - float(c_since),
                                    c_step,
                                )
                                sleep_fn = getattr(self_task, "sleep", None)
                                if callable(sleep_fn):
                                    sleep_fn(1.0)
                        return False

            ret = orig_is_main(self_task, esc=esc, in_world=in_world, check_exit=check_exit)
            if ret:
                _reset_dialog_escape_state(self_task, include_cinema=True)
                return ret

            if not esc or cap is None or not cap.connected():
                _reset_dialog_escape_state(self_task, include_cinema=True)
                return ret

            in_npc_dialog = _is_in_npc_dialog(self_task)
            in_exit_modal = False if in_npc_dialog else _is_exit_anomaly_modal(self_task)
            if not in_npc_dialog and not in_exit_modal:
                _reset_dialog_escape_state(self_task)
                return ret

            now_t = _task_now(self_task)
            if in_exit_modal and check_exit:
                last_escape = getattr(self_task, "_headless_dialog_last_escape_at", None)
                if last_escape is not None and (now_t - float(last_escape)) < HEADLESS_DIALOG_ESCAPE_INTERVAL_SEC:
                    return ret
                step = int(getattr(self_task, "_headless_dialog_escape_step", 0) or 0) + 1
                self_task._headless_dialog_escape_step = step
                self_task._headless_dialog_last_escape_at = now_t
                acted = _click_exit_anomaly_confirm(self_task)
                if acted:
                    logger.info(
                        "Headless BaseNTETask.is_main confirming exit-anomaly modal via %s (task=%s, check_exit=True, step=%d)",
                        acted,
                        type(self_task).__name__,
                        step,
                    )
                    sleep_fn = getattr(self_task, "sleep", None)
                    if callable(sleep_fn):
                        sleep_fn(1.0)
                return ret

            stuck_since = getattr(self_task, "_headless_dialog_stuck_since", None)
            last_seen = getattr(self_task, "_headless_dialog_last_seen_at", None)
            if (
                stuck_since is None
                or last_seen is None
                or (now_t - float(last_seen)) > HEADLESS_DIALOG_STUCK_GAP_RESET_SEC
            ):
                self_task._headless_dialog_stuck_since = now_t
                self_task._headless_dialog_last_seen_at = now_t
                self_task._headless_dialog_last_escape_at = None
                self_task._headless_dialog_escape_step = 0
                return ret

            self_task._headless_dialog_last_seen_at = now_t
            if (now_t - float(stuck_since)) < HEADLESS_DIALOG_ESCAPE_DELAY_SEC:
                return ret

            last_escape = getattr(self_task, "_headless_dialog_last_escape_at", None)
            if last_escape is not None and (now_t - float(last_escape)) < HEADLESS_DIALOG_ESCAPE_INTERVAL_SEC:
                return ret

            step = int(getattr(self_task, "_headless_dialog_escape_step", 0) or 0) + 1
            self_task._headless_dialog_escape_step = step
            self_task._headless_dialog_last_escape_at = now_t
            if in_exit_modal:
                acted = _click_exit_anomaly_confirm(self_task)
                if acted:
                    logger.info(
                        "Headless BaseNTETask.is_main escaping stuck exit-anomaly modal via %s (task=%s, stuck=%.1fs, step=%d)",
                        acted,
                        type(self_task).__name__,
                        now_t - float(stuck_since),
                        step,
                    )
                    sleep_fn = getattr(self_task, "sleep", None)
                    if callable(sleep_fn):
                        sleep_fn(1.0)
            else:
                acted = _try_escape_npc_dialog(self_task, step=step)
                if acted:
                    logger.info(
                        "Headless BaseNTETask.is_main escaping stuck NPC dialog via %s (task=%s, stuck=%.1fs, step=%d)",
                        acted,
                        type(self_task).__name__,
                        now_t - float(stuck_since),
                        step,
                    )
            return ret

        _patch(BaseNTETask, "is_main", _headless_is_main)
        installed["nte_main_dialog_escape"] = True
    except Exception as e:
        logger.debug("Skipping BaseNTETask.is_main NPC dialog escape hook: %s", e)
        installed["nte_main_dialog_escape"] = False

    # 15. Harden BaseNTETask.find_exit() & exit_anomaly() under cloud H.264/YUV420 compression:
    #     - Add a cloud fallback threshold (0.50 masked / 0.52 grayscale) on find_exit() so
    #       chroma-bled exit icons (0.61-0.67 vs overworld <=0.27) never cause false-negative
    #       domain-exit checks that leave the player trapped inside the domain.
    #     - Check for the exit-confirm button BEFORE sending ESC, use a 3s confirm timeout
    #       instead of 1s, and guarantee at least 2 full check cycles before giving up.
    try:
        from src.tasks.BaseNTETask import BaseNTETask

        orig_find_exit = _ORIGINALS.get((BaseNTETask, "find_exit"), BaseNTETask.find_exit)
        orig_exit_anomaly = _ORIGINALS.get((BaseNTETask, "exit_anomaly"), BaseNTETask.exit_anomaly)

        def _headless_find_exit(self_task: Any, box: Any = None) -> Any:
            matched = orig_find_exit(self_task, box=box)
            if matched:
                return matched
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return matched
            try:
                from src.Labels import Labels
                from src.tasks.BaseNTETask import exit_mask

                search_box = (
                    box
                    if box is not None
                    else self_task.box_of_screen(0.004, 0.012, 0.061, 0.097)
                )
                matched = self_task.find_best_match_in_box(
                    search_box,
                    [Labels.exit_1, Labels.exit_2],
                    threshold=HEADLESS_EXIT_MASK_FALLBACK_THRESHOLD,
                    mask_function=exit_mask,
                )
                if matched:
                    return matched
                return self_task.find_best_match_in_box(
                    search_box,
                    [Labels.exit_1, Labels.exit_2],
                    threshold=HEADLESS_EXIT_GRAY_FALLBACK_THRESHOLD,
                    use_gray_scale=True,
                )
            except Exception as exc:
                logger.debug("Headless BaseNTETask.find_exit fallback skipped: %s", exc)
                return None

        def _headless_exit_anomaly(self_task: Any) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_exit_anomaly(self_task)

            deadline = _task_now(self_task) + HEADLESS_EXIT_ANOMALY_TIMEOUT_SEC
            cycles = 0
            while cycles < HEADLESS_EXIT_ANOMALY_MIN_CYCLES or _task_now(self_task) < deadline:
                cycles += 1
                if self_task.is_in_team() and not self_task.find_exit():
                    if self_task.wait_until(
                        lambda: self_task.is_in_team() and not self_task.find_exit(),
                        settle_time=0.5,
                        time_out=1,
                    ):
                        return True

                # Check if the exit confirmation modal is ALREADY visible before sending ESC.
                confirm_box = self_task.box_of_screen(*HEADLESS_EXIT_ANOMALY_CONFIRM_BOX, hcenter=True)
                has_modal = bool(self_task.find_confirm(box=confirm_box)) or _is_exit_anomaly_modal(self_task)
                if not has_modal:
                    self_task.send_key("esc", after_sleep=1)

                clicked = self_task.wait_click_confirm(
                    range=HEADLESS_EXIT_ANOMALY_CONFIRM_BOX,
                    raise_if_not_found=False,
                    time_out=HEADLESS_EXIT_ANOMALY_CONFIRM_TIMEOUT_SEC,
                )
                if not clicked and _is_exit_anomaly_modal(self_task):
                    acted = _click_exit_anomaly_confirm(self_task)
                    if acted:
                        logger.info(
                            "Headless BaseNTETask.exit_anomaly confirmed modal via %s (cycle=%d)",
                            acted,
                            cycles,
                        )
                        clicked = True
                if clicked:
                    self_task.sleep(2)
            return False

        _patch(BaseNTETask, "find_exit", _headless_find_exit)
        _patch(BaseNTETask, "exit_anomaly", _headless_exit_anomaly)
        installed["nte_exit_anomaly_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseNTETask.exit_anomaly guard hook: %s", e)
        installed["nte_exit_anomaly_guard"] = False

    # 16. Harden FurnitureTask.open_claim_page(), click_furniture() & claim_mammon() under headless cloud:
    #     - Confirm furniture panel actually opened across settled frames in open_claim_page(),
    #       and reopen it inside switch_page() if is_in_team() is still True.
    #     - Align the right-panel claim/go click with the matched box_right item's y-coordinate
    #       when it is not in row 1 (falling back to upstream (0.938, 0.283)/(0.938, 0.303)).
    #     - Reuse bounded pulse-walk + interact-wait (_headless_pulse_walk_to_target /
    #       _headless_interact_and_wait_claim) for Mammon's post-combat treasure chest, and emit
    #       a bounded diagnostic snapshot + OCR if the entry confirm times out.
    try:
        from src.tasks.daily.FurnitureTask import FurnitureTask, _MammonRecordFound

        orig_open_claim_page = _ORIGINALS.get(
            (FurnitureTask, "open_claim_page"), FurnitureTask.open_claim_page
        )
        orig_click_furniture = _ORIGINALS.get(
            (FurnitureTask, "click_furniture"), FurnitureTask.click_furniture
        )
        orig_claim_mammon = _ORIGINALS.get(
            (FurnitureTask, "claim_mammon"), FurnitureTask.claim_mammon
        )

        def _headless_open_claim_page(self_task: Any) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_open_claim_page(self_task)

            def open_panel() -> Any:
                try:
                    self_task.send_key_down("lalt")
                    self_task.sleep(0.25)
                    self_task.operate_click(0.465, 0.056)
                    self_task.sleep(0.1)
                finally:
                    self_task.send_key_up("lalt")
                return self_task.wait_until(
                    lambda: not self_task.is_in_team(),
                    time_out=HEADLESS_FURNITURE_PANEL_CONFIRM_TIMEOUT_SEC,
                    settle_time=HEADLESS_FURNITURE_PANEL_SETTLE_SEC,
                    raise_if_not_found=False,
                )

            self_task.retry_on_action(open_panel, attempt=10, raise_if_failed=True)

            confirm_box = self_task.box_of_screen(0.913, 0.887, 0.967, 0.976)

            def switch_page() -> Any:
                if self_task.is_in_team():
                    logger.info(
                        "Headless FurnitureTask.open_claim_page detected in_team=True during switch_page; reopening panel"
                    )
                    open_panel()
                    if self_task.is_in_team():
                        return None
                self_task.operate_click(0.924, 0.174)
                self_task.sleep(1)
                return self_task.find_confirm(box=confirm_box)

            return self_task.retry_on_action(switch_page, attempt=10, raise_if_failed=True)

        def _headless_click_furniture(self_task: Any, furniture: Any) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_click_furniture(self_task, furniture)

            self_task.operate(
                lambda: self_task.scroll(0.8566, 0.4701, 40),
                block=True,
            )

            box_left = self_task.box_of_screen(0.024, 0.181, 0.278, 0.775, hcenter=True)
            self_task.wait_until(
                lambda: self_task.find_sift_feature(furniture, box=box_left),
                raise_if_not_found=True,
            )
            self_task.sleep(0.5)
            box_right = self_task.box_of_screen(0.738, 0.236, 0.805, 0.959, hcenter=True)
            matched_right: list[Any] = [None]

            def action() -> Any:
                box = self_task.find_sift_feature(furniture, box=box_left, small_target_scene_scale=3)
                if box:
                    self_task.operate_click(box)
                    self_task.sleep(0.5)
                    rbox = self_task.find_sift_feature(furniture, box=box_right, small_target_scene_scale=3)
                    if rbox:
                        matched_right[0] = rbox
                        return True
                self_task.sleep(0.5)
                return None

            self_task.retry_on_action(action, attempt=10, raise_if_failed=True)

            y1, y2 = 0.283, 0.303
            rbox = matched_right[0]
            screen_h = float(getattr(self_task, "height", 0) or 0)
            matched_row_cy = 0.300
            if rbox is not None and screen_h > 0:
                try:
                    ry = float(getattr(rbox, "y", 0))
                    rh = float(getattr(rbox, "height", 0))
                    row_cy = (ry + rh / 2.0) / screen_h
                    if 0.24 <= row_cy <= 0.94:
                        matched_row_cy = row_cy
                    if 0.24 <= row_cy <= 0.94 and abs(row_cy - 0.293) > 0.045:
                        y1 = max(0.24, row_cy - 0.010)
                        y2 = min(0.95, row_cy + 0.010)
                        logger.info(
                            "Headless FurnitureTask.click_furniture aligning right-panel click to matched row y=%.3f (%.3f/%.3f)",
                            row_cy,
                            y1,
                            y2,
                        )
                except Exception:
                    pass
            self_task._headless_mammon_row_y = matched_row_cy

            self_task.sleep(0.5)
            self_task.operate(
                lambda: (
                    self_task.click(0.938, y1, move=True),
                    self_task.sleep(0.1),
                    self_task.click(0.938, y2, move=True),
                ),
                block=True,
            )
            self_task.sleep(0.5)
            return self_task.after_claim_action(furniture)

        def _headless_claim_mammon(self_task: Any) -> bool:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return bool(orig_claim_mammon(self_task))

            def check_record() -> None:
                mammon_record = self_task.ocr(0.634, 0.609, 0.762, 0.674, name="mammon_record")
                if self_task.parse_ocr_number(mammon_record) > 0:
                    raise _MammonRecordFound("mammon has record")

            try:
                run_mammon = self_task.wait_click_confirm(
                    range=(0.628, 0.712, 0.682, 0.815),
                    time_out=10,
                    raise_if_not_found=False,
                    on_found=check_record,
                )
            except _MammonRecordFound:
                return True

            if not run_mammon:
                if _is_mammon_challenge_disabled(self_task):
                    return True
                _emit_mammon_entry_miss_diagnostic(self_task, cap, logs_dir=logs_dir)
                return False

            if self_task.walk_until_combat(run=True):
                self_task.combat_once()
                self_task.rotate_and_find_treasure()
                confirm_box = self_task.box_of_screen(0.4168, 0.8153, 0.4609, 0.9049, hcenter=True)
                mammon_diag_emitted = [False]

                def action() -> bool:
                    if self_task.find_confirm(box=confirm_box):
                        return bool(
                            self_task.wait_click_confirm(
                                range=confirm_box,
                                raise_if_not_found=False,
                                time_out=10,
                            )
                        )
                    walk_info = _headless_pulse_walk_to_target(
                        self_task,
                        find_function=self_task.find_treasure,
                        end_condition=self_task.find_interac,
                        time_out=HEADLESS_CLAIM_WALK_TIMEOUT_SEC,
                        y_offset=0.1,
                        x_threshold=0.15,
                        fallback_walk=self_task.walk_to_treasure,
                        press_f_on_hit=True,
                        check_domain_exit=True,
                    )
                    if walk_info.get("exited_domain"):
                        return False
                    confirmed_btn, telemetry = _headless_interact_and_wait_claim(
                        self_task,
                        claim_check=lambda: self_task.find_confirm(box=confirm_box),
                        walk_info=walk_info,
                        timeout_sec=HEADLESS_CLAIM_WAIT_TIMEOUT_SEC,
                    )
                    if confirmed_btn:
                        return bool(
                            self_task.wait_click_confirm(
                                range=confirm_box,
                                raise_if_not_found=False,
                                time_out=10,
                            )
                        )
                    if not mammon_diag_emitted[0]:
                        mammon_diag_emitted[0] = True
                        _emit_claim_miss_diagnostic(
                            self_task,
                            cap,
                            reason="mammon_claim_miss",
                            logs_dir=logs_dir,
                            extra=telemetry,
                        )
                    return False

                if self_task.retry_on_action(action):
                    return True
            self_task.exit_anomaly()
            return False

        _patch(FurnitureTask, "open_claim_page", _headless_open_claim_page)
        _patch(FurnitureTask, "click_furniture", _headless_click_furniture)
        _patch(FurnitureTask, "claim_mammon", _headless_claim_mammon)
        installed["nte_furniture_mammon_guard"] = True
    except Exception as e:
        logger.debug("Skipping FurnitureTask Mammon guard hook: %s", e)
        installed["nte_furniture_mammon_guard"] = False

    # 17. Guard FountainTask.run_to_fountain() against wall-climbing stall under cloud latency:
    #     if slight overshoot causes the character to brush the East building wall and auto-climb
    #     (bottom-right X/SPACE climb prompts appear while holding 'w'), drop off with 'x',
    #     step left ('a') back onto the road, and resume forward sprint.
    try:
        from src.tasks.daily.FountainTask import FountainTask

        orig_run_to_fountain = _ORIGINALS.get(
            (FountainTask, "run_to_fountain"), FountainTask.run_to_fountain
        )

        def _headless_run_to_fountain(self_task: Any) -> Any:
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return orig_run_to_fountain(self_task)

            orig_wait_until = self_task.wait_until
            orig_sleep = self_task.sleep
            holding_w = [False]
            orig_send_down = self_task.send_key_down
            orig_send_up = self_task.send_key_up
            recoveries = [0]
            stall_recoveries = [0]

            def _tracked_down(key: Any, *args: Any, **kwargs: Any) -> Any:
                if str(key or "").strip().lower() == "w":
                    holding_w[0] = True
                return orig_send_down(key, *args, **kwargs)

            def _tracked_up(key: Any, *args: Any, **kwargs: Any) -> Any:
                if str(key or "").strip().lower() == "w":
                    holding_w[0] = False
                return orig_send_up(key, *args, **kwargs)

            def _recover_from_wall_climb() -> bool:
                if recoveries[0] >= HEADLESS_FOUNTAIN_CLIMB_MAX_RECOVERIES:
                    return False
                if not _is_fountain_wall_climbing(self_task):
                    return False
                recoveries[0] += 1
                logger.info(
                    "Headless FountainTask detected wall-climbing during forward run; recovering (%d/%d)",
                    recoveries[0],
                    HEADLESS_FOUNTAIN_CLIMB_MAX_RECOVERIES,
                )
                try:
                    orig_send_up("w")
                    # Drop off wall and wait long enough to land even from 2-3 stories up
                    self_task.send_key("x", down_time=0.10, after_sleep=1.15)
                    next_frame_fn = getattr(self_task, "next_frame", None)
                    if callable(next_frame_fn):
                        try:
                            next_frame_fn()
                        except Exception:
                            pass
                    if _is_fountain_wall_climbing(self_task):
                        self_task.send_key("x", down_time=0.10, after_sleep=0.90)
                    # Along the phone-booth -> fountain road (running SSE), the building facade
                    # is on the LEFT (East) and the open road is BACK (s) and RIGHT (d).
                    # Backing off with 's' then stepping RIGHT ('d') returns cleanly onto the road.
                    self_task.send_key("s", down_time=0.45, after_sleep=0.15)
                    self_task.send_key("d", down_time=1.20, after_sleep=0.20)
                    if recoveries[0] >= 2:
                        # Nudge camera slightly right so forward sprint aims down the open road
                        # instead of repeatedly drifting back into the East sidewalk/wall.
                        try:
                            inter = getattr(
                                getattr(getattr(self_task, "executor", None), "device_manager", None),
                                "interaction",
                                None,
                            )
                            delta_fn = getattr(inter, "send_mouse_delta", None)
                            if callable(delta_fn):
                                delta_fn(45, 0)
                        except Exception:
                            pass
                    orig_send_down("w", after_sleep=0.30)
                    self_task.send_key("lshift", after_sleep=0.20)
                except Exception as rec_err:
                    logger.debug("FountainTask climb recovery step error: %s", rec_err)
                return True

            def _guarded_sleep(seconds: Any, *args: Any, **kwargs: Any) -> Any:
                sec = float(seconds or 0.0)
                if not holding_w[0] or sec < 1.2:
                    return orig_sleep(seconds, *args, **kwargs)
                # Chunk long blind forward-run sleeps (e.g. FountainTask's 5s sprint)
                # so wall-climbing is caught within ~0.6s instead of climbing 3 stories up.
                remaining = sec
                next_frame_fn = getattr(self_task, "next_frame", None)
                while remaining > 0.0:
                    step = min(0.6, remaining)
                    orig_sleep(step, *args, **kwargs)
                    remaining -= step
                    if callable(next_frame_fn):
                        try:
                            next_frame_fn()
                        except Exception:
                            pass
                    _recover_from_wall_climb()
                return None

            def _sample_road_patch() -> Any:
                frame = getattr(self_task, "frame", None)
                if frame is None or not hasattr(frame, "shape") or len(frame.shape) < 3:
                    return None
                h, w = int(frame.shape[0]), int(frame.shape[1])
                if h < 100 or w < 100:
                    return None
                return frame[int(0.28 * h) : int(0.72 * h) : 8, int(0.30 * w) : int(0.70 * w) : 8].astype("float32")

            def _sample_minimap_patch() -> Any:
                frame = getattr(self_task, "frame", None)
                if frame is None or not hasattr(frame, "shape") or len(frame.shape) < 3:
                    return None
                h, w = int(frame.shape[0]), int(frame.shape[1])
                if h < 100 or w < 100:
                    return None
                # Top-left circular minimap (x=2.5%..14.5%, y=4.5%..26.5%): unaffected by
                # passing traffic or character leg animations, so running in place against
                # a bus-stop bench / NPC / car freezes the minimap completely.
                patch = frame[int(0.045 * h) : int(0.265 * h) : 4, int(0.025 * w) : int(0.145 * w) : 4].astype("float32")
                return patch

            def _guarded_wait_until(
                condition: Any,
                pre_action: Any = None,
                post_action: Any = None,
                time_out: Any = 0,
                settle_time: Any = -1,
                raise_if_not_found: bool = False,
                *args: Any,
                **kwargs: Any,
            ) -> Any:
                if not holding_w[0] or float(time_out or 0) < 15.0:
                    return orig_wait_until(
                        condition,
                        pre_action=pre_action,
                        post_action=post_action,
                        time_out=time_out,
                        settle_time=settle_time,
                        raise_if_not_found=raise_if_not_found,
                        *args,
                        **kwargs,
                    )

                last_check = [0.0]
                last_patch = [None]
                last_minimap = [None]
                stall_since = [0.0]

                def _climb_guard_post() -> Any:
                    res = post_action() if callable(post_action) else None
                    now_t = _task_now(self_task)
                    if (now_t - last_check[0]) < HEADLESS_FOUNTAIN_CLIMB_CHECK_INTERVAL_SEC:
                        return res
                    last_check[0] = now_t
                    if _recover_from_wall_climb():
                        last_patch[0] = None
                        last_minimap[0] = None
                        stall_since[0] = 0.0
                        return res

                    # Obstacle/bench/car stall guard: detect running in place via EITHER static
                    # minimap (immune to passing cars & leg animation!) OR static center road view.
                    if stall_recoveries[0] < HEADLESS_FOUNTAIN_STALL_MAX_RECOVERIES:
                        cur_patch = _sample_road_patch()
                        cur_minimap = _sample_minimap_patch()
                        prev_patch = last_patch[0]
                        prev_minimap = last_minimap[0]
                        last_patch[0] = cur_patch
                        last_minimap[0] = cur_minimap

                        road_diff = None
                        if (
                            cur_patch is not None
                            and prev_patch is not None
                            and prev_patch.shape == cur_patch.shape
                        ):
                            road_diff = float(abs(cur_patch - prev_patch).mean())
                        minimap_diff = None
                        if (
                            cur_minimap is not None
                            and prev_minimap is not None
                            and prev_minimap.shape == cur_minimap.shape
                        ):
                            minimap_diff = float(abs(cur_minimap - prev_minimap).mean())

                        stalled_now = (
                            (minimap_diff is not None and minimap_diff < HEADLESS_FOUNTAIN_MINIMAP_STALL_DIFF_MAX)
                            or (road_diff is not None and road_diff < HEADLESS_FOUNTAIN_STALL_DIFF_MAX)
                        )
                        if stalled_now:
                            if stall_since[0] <= 0.0:
                                stall_since[0] = now_t
                            elif (now_t - stall_since[0]) >= HEADLESS_FOUNTAIN_STALL_CHECK_SEC:
                                stall_recoveries[0] += 1
                                stall_since[0] = 0.0
                                last_patch[0] = None
                                last_minimap[0] = None
                                logger.info(
                                    "Headless FountainTask detected forward-run obstacle stall "
                                    "(minimap_diff=%s road_diff=%s); backing off & sidestepping (%d/%d)",
                                    f"{minimap_diff:.2f}" if minimap_diff is not None else "n/a",
                                    f"{road_diff:.2f}" if road_diff is not None else "n/a",
                                    stall_recoveries[0],
                                    HEADLESS_FOUNTAIN_STALL_MAX_RECOVERIES,
                                )
                                try:
                                    orig_send_up("w")
                                    self_task.send_key("s", down_time=0.40, after_sleep=0.12)
                                    self_task.send_key("d", down_time=1.20, after_sleep=0.15)
                                    self_task.send_key("space", down_time=0.08, after_sleep=0.25)
                                    orig_send_down("w", after_sleep=0.25)
                                    self_task.send_key("lshift", after_sleep=0.20)
                                except Exception as stall_err:
                                    logger.debug("FountainTask stall recovery error: %s", stall_err)
                        elif road_diff is not None or minimap_diff is not None:
                            stall_since[0] = 0.0
                    return res

                return orig_wait_until(
                    condition,
                    pre_action=pre_action,
                    post_action=_climb_guard_post,
                    time_out=time_out,
                    settle_time=settle_time,
                    raise_if_not_found=raise_if_not_found,
                    *args,
                    **kwargs,
                )

            had_down = "send_key_down" in getattr(self_task, "__dict__", {})
            had_up = "send_key_up" in getattr(self_task, "__dict__", {})
            had_wait = "wait_until" in getattr(self_task, "__dict__", {})
            had_sleep = "sleep" in getattr(self_task, "__dict__", {})
            self_task.send_key_down = _tracked_down
            self_task.send_key_up = _tracked_up
            self_task.wait_until = _guarded_wait_until
            self_task.sleep = _guarded_sleep
            try:
                return orig_run_to_fountain(self_task)
            finally:
                for attr, had_orig, orig_val in (
                    ("send_key_down", had_down, orig_send_down),
                    ("send_key_up", had_up, orig_send_up),
                    ("wait_until", had_wait, orig_wait_until),
                    ("sleep", had_sleep, orig_sleep),
                ):
                    try:
                        if had_orig:
                            setattr(self_task, attr, orig_val)
                        else:
                            delattr(self_task, attr)
                    except Exception:
                        pass

        _patch(FountainTask, "run_to_fountain", _headless_run_to_fountain)
        installed["nte_fountain_climb_guard"] = True
    except Exception as e:
        logger.debug("Skipping FountainTask wall-climb guard hook: %s", e)
        installed["nte_fountain_climb_guard"] = False

    # 18. Guard BaseNTETask.check_login() against mid-session disconnect back to the title screen.
    #     Upstream check_login() skips Labels.login_setting once scene.logged_in() became True at
    #     startup; if a teleport or cloud hiccup drops the client back to the "进入游戏" title
    #     screen mid-run, ensure_main() spams ESC and fails with "Main interface detection failed".
    try:
        from src.Labels import Labels as _NteLabels
        from src.tasks.BaseNTETask import BaseNTETask

        orig_check_login = _ORIGINALS.get((BaseNTETask, "check_login"), BaseNTETask.check_login)

        _RESTART_PROMPT_KEYWORDS = (
            "需要重启",
            "重启应用",
            "重新启动",
            "请重启",
            "资源更新",
            "更新完成",
            "版本更新",
            "热更新",
            "restart",
        )
        _RESTART_BTN_KEYWORDS = ("重启", "重新启动", "确定", "确认", "更新", "restart", "confirm")

        def _looks_like_update_restart_modal(frame: Any) -> bool:
            """Fast brightness pre-filter for NTE's centered white-band prompt modal with pill button."""
            if frame is None or getattr(frame, "ndim", 0) != 3:
                return False
            h, w = int(frame.shape[0]), int(frame.shape[1])
            if h < 180 or w < 320 or int(frame.shape[2]) < 3:
                return False
            band = frame[int(0.40 * h) : int(0.59 * h), int(0.10 * w) : int(0.90 * w), :3]
            hdr = frame[int(0.30 * h) : int(0.38 * h), int(0.10 * w) : int(0.90 * w), :3]
            btn = frame[int(0.62 * h) : int(0.69 * h), int(0.42 * w) : int(0.58 * w), :3]
            # Side dark bars flanking the pill button distinguish this modal from the full-height reward banner
            btn_left = frame[int(0.62 * h) : int(0.69 * h), int(0.10 * w) : int(0.32 * w), :3]
            if band.size == 0 or hdr.size == 0 or btn.size == 0 or btn_left.size == 0:
                return False
            band_white = float((band.min(axis=2) > 195).mean())
            hdr_mean = float(hdr.mean())
            btn_bright = float((btn.min(axis=2) > 175).mean())
            btn_left_mean = float(btn_left.mean())
            return band_white >= 0.70 and hdr_mean < 95.0 and btn_bright >= 0.25 and btn_left_mean < 95.0

        def _handle_update_restart_modal(self_task: Any) -> bool:
            frame = getattr(self_task, "frame", None)
            if not _looks_like_update_restart_modal(frame):
                return False
            now_mono = time.monotonic()
            last_probe = float(getattr(self_task, "_headless_restart_modal_probe_at", 0.0) or 0.0)
            if (now_mono - last_probe) < 2.0:
                return False
            setattr(self_task, "_headless_restart_modal_probe_at", now_mono)

            ocr_fn = getattr(self_task, "ocr", None)
            box_fn = getattr(self_task, "box_of_screen", None)
            if not callable(ocr_fn) or not callable(box_fn):
                return False

            msg_box = box_fn(0.25, 0.40, 0.75, 0.59, name="update_restart_msg")
            btn_box = box_fn(0.38, 0.60, 0.62, 0.71, name="update_restart_btn")
            msg_hits = ocr_fn(box=msg_box) or []
            msg_text = " ".join(str(getattr(b, "name", "") or "").strip() for b in msg_hits).strip()
            msg_lower = msg_text.lower()
            if not any(kw in msg_lower for kw in _RESTART_PROMPT_KEYWORDS):
                return False

            btn_hits = ocr_fn(box=btn_box) or []
            matched_btn = None
            btn_text = ""
            for b in btn_hits:
                name_str = str(getattr(b, "name", "") or "").strip()
                if any(kw in name_str.lower() for kw in _RESTART_BTN_KEYWORDS):
                    matched_btn = b
                    btn_text = name_str
                    break

            scene = getattr(self_task, "scene", None)
            if scene is not None and callable(getattr(scene, "set_logged_in", None)):
                scene.set_logged_in(False)

            logger.info(
                "Headless check_login: detected in-game hot-update/restart modal (msg=%r, btn=%r); "
                "clicking restart button and waiting for game to reload.",
                msg_text,
                btn_text or "fallback(0.50,0.656)",
            )
            if matched_btn is not None:
                self_task.operate_click(matched_btn, restore_cursor=False, after_sleep=3)
            else:
                self_task.operate_click(0.50, 0.656, restore_cursor=False, after_sleep=3)
            return True

        def _reconnect_safe_check_login(self_task: Any) -> Any:
            res = orig_check_login(self_task)
            if res:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            try:
                if _handle_update_restart_modal(self_task):
                    return True
                scene = getattr(self_task, "scene", None)
                if scene is not None and scene.logged_in() and self_task.find_one(_NteLabels.login_setting):
                    logger.info(
                        "Headless check_login: detected title screen (login_setting) after mid-session "
                        "disconnect; resetting logged_in and clicking 进入游戏."
                    )
                    scene.set_logged_in(False)
                    self_task.operate_click(0.499, 0.865, after_sleep=3)
                    return True
            except Exception as exc:
                logger.debug("Mid-session check_login recovery check failed: %s", exc)
            return res

        _patch(BaseNTETask, "check_login", _reconnect_safe_check_login)
        installed["nte_mid_session_relogin_guard"] = True
    except Exception as e:
        logger.debug("Skipping BaseNTETask.check_login mid-session recovery hook: %s", e)
        installed["nte_mid_session_relogin_guard"] = False

    # 19. Harden DailyClaimTask.claim_activity_rewards & claim_battle_pass_rewards under cloud latency.
    #     Upstream claim_activity_rewards scrolls 200 (80 wheel ticks = ~1.2s on WeLink sidecar),
    #     clicks the first '领取' button (0.2348, 0.7653) only ONCE without verifying it cleared,
    #     and fails immediately if that click was swallowed during scroll drain / panel fade-in.
    #     Similarly, claim_battle_pass_rewards clicks '全部领取' (0.6934, 0.8229) once right after
    #     switching tabs.
    try:
        from src.Labels import Labels as _NteLabels
        from src.tasks.daily.DailyClaimTask import DailyClaimTask

        orig_claim_activity = _ORIGINALS.get(
            (DailyClaimTask, "claim_activity_rewards"), DailyClaimTask.claim_activity_rewards
        )
        orig_claim_bp = _ORIGINALS.get(
            (DailyClaimTask, "claim_battle_pass_rewards"), DailyClaimTask.claim_battle_pass_rewards
        )

        def _bp_claim_all_still_visible(frame: Any) -> bool:
            """Return True when the bright pink '全部领取' pill is still present on the F2 BP tab."""
            if frame is None or getattr(frame, "ndim", 0) != 3:
                return False
            h, w = int(frame.shape[0]), int(frame.shape[1])
            if h < 100 or w < 100 or int(frame.shape[2]) < 3:
                return False
            roi = frame[int(0.79 * h) : int(0.86 * h), int(0.61 * w) : int(0.77 * w), :3]
            if roi.size == 0:
                return False
            pink = (roi[:, :, 2] > 200) & (roi[:, :, 1] < 130) & (roi[:, :, 0] > 90)
            return float(pink.mean()) >= 0.05

        def _save_activity_claim_diag(self_task: Any, tag: str) -> None:
            if logs_dir is None:
                return
            frame = getattr(self_task, "frame", None)
            if frame is None or getattr(frame, "ndim", 0) != 3:
                return
            try:
                import cv2 as _cv2

                shot_dir = Path(logs_dir) / "screenshots"
                shot_dir.mkdir(parents=True, exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S")
                out_path = shot_dir / f"activity_claim_{tag}_{ts}.jpg"
                _cv2.imwrite(str(out_path), frame, [_cv2.IMWRITE_JPEG_QUALITY, 85])
                logger.info("DailyClaimTask: saved diagnostic screenshot to %s", out_path.name)
                existing = sorted(
                    shot_dir.glob(f"activity_claim_{tag}_*.jpg"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                for stale in existing[10:]:
                    try:
                        stale.unlink()
                    except Exception:
                        pass
            except Exception as diag_err:
                logger.debug("DailyClaimTask: diagnostic screenshot save skipped: %s", diag_err)

        def _activity_100_claimed(self_task: Any) -> bool:
            box_100 = getattr(_NteLabels, "box_f1_activity_100", None)
            if box_100 is not None:
                if self_task.find_one(_NteLabels.f1_activity_claimed, box=box_100):
                    return True
                return False
            box_all = getattr(_NteLabels, "box_f1_activity_reward", None)
            if box_all is not None and self_task.find_one(_NteLabels.f1_activity_claimed, box=box_all):
                return True
            return False

        def _all_reachable_activity_rewards_claimed(self_task: Any) -> tuple[bool, int | None]:
            """Return (True, activity) when 100-activity is claimed OR 20<=activity<100 with all
            reachable daily missions and milestone reward boxes already claimed.

            Upstream DailyClaimTask.claim_activity_rewards() unconditionally asserts the 100-point
            checkmark, which falsely fails the routine when an account legitimately has < 100 daily
            activity (e.g. starting with 160 stamina so the 180-stamina +60 mission stops at 160/180,
            or only enabling Anomaly Zone + Daily Claim).
            """
            if _activity_100_claimed(self_task):
                return True, 100
            activity = self_task.ocr_daily_activity()
            if activity is None or activity < 20 or activity >= 100:
                return False, activity
            claim_box = getattr(_NteLabels, "box_f1_activity_claim", None)
            mission = (
                self_task.find_one(_NteLabels.f1_activity_mission, box=claim_box)
                if claim_box is not None
                else self_task.find_one(_NteLabels.f1_activity_mission)
            )
            if mission:
                return False, activity
            if self_task.get_activity_reward_box():
                return False, activity
            box_all = getattr(_NteLabels, "box_f1_activity_reward", None)
            if box_all is not None and not self_task.find_one(
                _NteLabels.f1_activity_claimed, box=box_all
            ):
                return False, activity
            return True, activity

        def _confirm_activity_claimed(self_task: Any) -> bool:
            ok, activity = _all_reachable_activity_rewards_claimed(self_task)
            if not ok:
                return False
            _clear_daily_failure_reason(self_task)
            if activity == 100:
                self_task.log_info("活跃度奖励已领取")
            else:
                self_task.log_info(
                    f"当前活跃度 {activity} (< 100)，所有已达标活跃度奖励已领取"
                )
            return True

        def _dismiss_activity_reward_popup_if_dimmed(self_task: Any) -> bool:
            """Dismiss semi-transparent '获得物品' reward popup over the F1 activity panel.

            Because TM_CCOEFF_NORMED is brightness-invariant, Labels.f1_activity_panel still matches
            through a dimmed popup backdrop while ocr_daily_activity() returns None (<210 luma),
            trapping upstream wait_until(not find_one(f1_activity_panel)) for 10s and leaving the
            overlay open so Labels.f1_activity_claimed cannot be confirmed.
            """
            dismissed = False
            dismiss_points = ((0.50, 0.85), (0.50, 0.90), (0.15, 0.88))
            for click_pt in dismiss_points:
                if not self_task.find_one(_NteLabels.f1_activity_panel):
                    break
                if self_task.ocr_daily_activity() is not None:
                    break
                logger.info(
                    "DailyClaimTask: F1 panel appears dimmed by reward popup (ocr_daily_activity=None); "
                    "clicking blank area %s to dismiss.",
                    click_pt,
                )
                self_task.operate_click(click_pt[0], click_pt[1], restore_cursor=False)
                self_task.sleep(0.8)
                if callable(getattr(self_task, "next_frame", None)):
                    self_task.next_frame()
                dismissed = True
            return dismissed

        def _reopen_f1_activity_panel_cleanly(self_task: Any) -> bool:
            """Exit any stuck overlay via ensure_main and reopen F1 Activity fresh to confirm/retry."""
            ensure_main = getattr(self_task, "ensure_main", None)
            open_f1 = getattr(self_task, "open_f1_activity", None)
            if not callable(ensure_main) or not callable(open_f1):
                return False
            logger.info(
                "DailyClaimTask: F1 activity panel still obscured/unconfirmed after dismiss clicks; "
                "reopening cleanly via ensure_main + open_f1_activity."
            )
            ensure_main(check_exit=True)
            open_f1()
            self_task.sleep(0.8)
            if callable(getattr(self_task, "next_frame", None)):
                self_task.next_frame()
            return bool(self_task.find_one(_NteLabels.f1_activity_panel))

        def _clear_daily_failure_reason(self_task: Any) -> None:
            setter = getattr(self_task, "set_daily_failure_reason", None)
            if callable(setter):
                try:
                    setter(None)
                except Exception:
                    pass

        def _cloud_safe_claim_activity_rewards(self_task: Any) -> Any:
            res = orig_claim_activity(self_task)
            if res:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            try:
                if callable(getattr(self_task, "next_frame", None)):
                    self_task.next_frame()
                _save_activity_claim_diag(self_task, "miss")

                if not self_task.find_one(_NteLabels.f1_activity_panel):
                    # Reward popup may have fully covered the badge; try one blank-area click first
                    self_task.operate_click(0.50, 0.85, restore_cursor=False)
                    self_task.sleep(0.8)
                    if callable(getattr(self_task, "next_frame", None)):
                        self_task.next_frame()

                # Phase 1: Dismiss any lingering semi-transparent reward popup left open by upstream
                if self_task.find_one(_NteLabels.f1_activity_panel):
                    _dismiss_activity_reward_popup_if_dimmed(self_task)
                    if _confirm_activity_claimed(self_task):
                        return True

                # Phase 1b: If F1 panel is still obscured (ocr_daily_activity=None or panel gone),
                # blank clicks failed to close the overlay — cleanly exit via ensure_main (ESC)
                # and reopen F1 Activity, then immediately re-check claimed state!
                panel_still_obscured = (
                    not self_task.find_one(_NteLabels.f1_activity_panel)
                    or self_task.ocr_daily_activity() is None
                )
                if panel_still_obscured:
                    if not _reopen_f1_activity_panel_cleanly(self_task):
                        return res
                    if _confirm_activity_claimed(self_task):
                        return True

                # Phase 2: Retry swallowed mission '领取' click and/or reward-box claim cleanly
                claim_box = getattr(_NteLabels, "box_f1_activity_claim", None)
                for attempt in range(3):
                    mission = (
                        self_task.find_one(_NteLabels.f1_activity_mission, box=claim_box)
                        if claim_box is not None
                        else self_task.find_one(_NteLabels.f1_activity_mission)
                    )
                    if mission:
                        logger.info(
                            "DailyClaimTask: f1_activity_mission still unclaimed after initial click; "
                            "retrying claim click (%d/3).",
                            attempt + 1,
                        )
                        self_task.sleep(0.6)
                        if hasattr(mission, "x") and hasattr(mission, "y"):
                            self_task.operate_click(mission)
                        else:
                            self_task.operate_click(0.2348, 0.7653)
                        self_task.sleep(2.0)
                        if callable(getattr(self_task, "next_frame", None)):
                            self_task.next_frame()

                    target = self_task.get_activity_reward_box()
                    if target:
                        logger.info(
                            "DailyClaimTask: clicking activity reward box and dismissing popup (%d/3).",
                            attempt + 1,
                        )
                        self_task.operate_click(target, interval=1)
                        self_task.sleep(1.0)
                        self_task.operate_click(0.50, 0.85, restore_cursor=False)
                        self_task.sleep(0.8)
                        if callable(getattr(self_task, "next_frame", None)):
                            self_task.next_frame()
                        _dismiss_activity_reward_popup_if_dimmed(self_task)
                        if (
                            not self_task.find_one(_NteLabels.f1_activity_panel)
                            or self_task.ocr_daily_activity() is None
                        ):
                            _reopen_f1_activity_panel_cleanly(self_task)
                        if _confirm_activity_claimed(self_task) or (
                            self_task.ocr_daily_activity() is not None
                            and not self_task.get_activity_reward_box()
                        ):
                            _clear_daily_failure_reason(self_task)
                            self_task.log_info("活跃度奖励已领取")
                            return True
                    elif _confirm_activity_claimed(self_task):
                        return True
                    elif not mission:
                        break
            except Exception as claim_err:
                logger.debug("DailyClaimTask activity retry guard failed: %s", claim_err)
            return res

        def _cloud_safe_claim_bp_rewards(self_task: Any) -> Any:
            res = orig_claim_bp(self_task)
            if not res:
                return res
            cap = _get_active_capture()
            if cap is None or not cap.connected():
                return res
            try:
                self_task.sleep(0.5)
                if callable(getattr(self_task, "next_frame", None)):
                    self_task.next_frame()
                if _bp_claim_all_still_visible(getattr(self_task, "frame", None)):
                    logger.info(
                        "DailyClaimTask: F2 Battle Pass '全部领取' button still visible; retrying click."
                    )
                    self_task.operate_click(0.6934, 0.8229)
                    self_task.sleep(1.0)
            except Exception as bp_err:
                logger.debug("DailyClaimTask battle-pass retry guard failed: %s", bp_err)
            return res

        _patch(DailyClaimTask, "claim_activity_rewards", _cloud_safe_claim_activity_rewards)
        _patch(DailyClaimTask, "claim_battle_pass_rewards", _cloud_safe_claim_bp_rewards)
        installed["nte_daily_claim_retry_guard"] = True
    except Exception as e:
        logger.debug("Skipping DailyClaimTask retry guard hook: %s", e)
        installed["nte_daily_claim_retry_guard"] = False

    _ACTIVE = True
    return installed
