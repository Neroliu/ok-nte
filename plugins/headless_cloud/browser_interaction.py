"""NTEInteraction-compatible BrowserInteraction subclass for ok-nte headless cloud mode."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("headless_cloud.browser_interaction")

CLICK_HOVER_SETTLE_SEC = 0.05
MIN_CLICK_HOLD_SEC = 0.05
MIN_KEY_HOLD_SEC = 0.05
MOUSE_DOWN_HOVER_SETTLE_SEC = 0.03
SCROLL_HOVER_SETTLE_SEC = 0.02
SCROLL_TICK_DELTA_PX = 120
SCROLL_TICK_DELAY_SEC = 0.012
SCROLL_MAX_TICKS = 80
REPEAT_CLICK_DIAG_THRESHOLD = 5
SLOW_INPUT_WARN_THRESHOLD_SEC = 1.5
SLOW_INPUT_WARN_COOLDOWN_SEC = 10.0

try:
    from ok.device.intercation import BrowserInteraction as _OkBrowserInteraction
except ImportError:
    try:
        from ok.device.interaction_methods.browser import BrowserInteraction as _OkBrowserInteraction  # type: ignore[no-redef]
    except ImportError:

        class _OkBrowserInteraction:  # type: ignore[no-redef]
            def __init__(self, capture: Any):
                self.capture = capture
                self.key_map: dict[str, str] = {}

            def _map_key(self, key: Any) -> str:
                return str(key)

            def _run_action(self, action_coro: Any) -> Any:
                if hasattr(self.capture, "run_in_loop"):
                    return self.capture.run_in_loop(action_coro)
                return None


class NteBrowserInteraction(_OkBrowserInteraction):
    """Bridges ok-script 3.x BrowserInteraction and ok-nte NTEInteraction call contracts."""

    def __init__(self, capture: Any):
        super().__init__(capture)
        self.cursor_position = None
        self._operating = False
        self._input_lock = threading.RLock()
        self.activated = True
        self._pressed_keys: dict[str, int] = {}
        self._mouse_button_down = False
        self._pointer_initialized = False
        self._last_pointer_pos: tuple[float, float] | None = None
        self._last_slow_input_warn_at: float = 0.0
        self._click_count: int = 0
        self._last_click_pos: tuple[int, int] | None = None
        self._repeat_click_count: int = 0
        self._repeat_diag_logged_pos: tuple[int, int] | None = None
        extra_map = {
            "escape": "Escape",
            "esc": "Escape",
            "lshift": "ShiftLeft",
            "rshift": "ShiftRight",
            "lctrl": "ControlLeft",
            "rctrl": "ControlRight",
            "lalt": "AltLeft",
            "ralt": "AltRight",
            "f1": "F1",
            "f2": "F2",
            "f3": "F3",
            "f4": "F4",
            "f5": "F5",
            "f6": "F6",
            "f7": "F7",
            "f8": "F8",
            "f9": "F9",
            "f10": "F10",
            "f11": "F11",
            "f12": "F12",
        }
        if isinstance(getattr(self, "key_map", None), dict):
            self.key_map.update(extra_map)
        else:
            self.key_map = extra_map

    def activate(self, hwnd: Any = None) -> None:
        self.activated = True

    def try_activate(self, force: bool = False) -> None:
        self.activated = True

    def block_input(self) -> None:
        pass

    def unblock_input(self) -> None:
        pass

    def on_destroy(self) -> None:
        pass

    def post(self, message: Any, wParam: Any = 0, lParam: Any = 0, hwnd: Any = None) -> bool:
        return True

    def operate(self, fun: Callable[[], Any], block: bool = False, restore_cursor: bool = True) -> Any:
        with self._input_lock:
            was_operating = self._operating
            self._operating = True
            try:
                return fun()
            finally:
                self._operating = was_operating

    def _run_action(self, action_coro: Any, *, op_name: str = "input") -> Any:
        begin_fn = getattr(self.capture, "begin_input_action", None)
        end_fn = getattr(self.capture, "end_input_action", None)
        if callable(begin_fn):
            begin_fn()
        t0 = time.monotonic()
        try:
            return super()._run_action(action_coro)
        finally:
            if callable(end_fn):
                end_fn()
            elapsed = time.monotonic() - t0
            if elapsed >= SLOW_INPUT_WARN_THRESHOLD_SEC:
                now = time.monotonic()
                if now - self._last_slow_input_warn_at >= SLOW_INPUT_WARN_COOLDOWN_SEC:
                    self._last_slow_input_warn_at = now
                    logger.warning(
                        "Slow headless browser %s took %.2fs (threshold=%.1fs)",
                        op_name,
                        elapsed,
                        SLOW_INPUT_WARN_THRESHOLD_SEC,
                    )

    def _normalize_key(self, key: Any) -> str:
        k = str(key).lower()
        return "esc" if k in ("esc", "escape") else k

    def send_key(self, key: Any, down_time: float = 0.02) -> None:
        mapped_key = self._map_key(key)
        hold_sec = max(MIN_KEY_HOLD_SEC, float(down_time or 0.0))

        async def _act() -> None:
            await self.capture.page.keyboard.press(mapped_key, delay=hold_sec * 1000.0)

        self._run_action(_act(), op_name=f"send_key({key})")

    def send_key_down(self, key: Any, activate: bool = True) -> bool:
        mapped_key = self._map_key(key)

        async def _act() -> None:
            await self.capture.page.keyboard.down(mapped_key)

        self._run_action(_act(), op_name=f"send_key_down({key})")
        norm = self._normalize_key(key)
        self._pressed_keys[norm] = self._pressed_keys.get(norm, 0) + 1
        return True

    def send_key_up(self, key: Any) -> None:
        norm = self._normalize_key(key)
        if norm in self._pressed_keys:
            self._pressed_keys[norm] -= 1
            if self._pressed_keys[norm] <= 0:
                del self._pressed_keys[norm]
        mapped_key = self._map_key(key)

        async def _act() -> None:
            await self.capture.page.keyboard.up(mapped_key)

        self._run_action(_act(), op_name=f"send_key_up({key})")

    def release_and_press(
        self,
        release_key: Any,
        press_key: Any,
        press_delay: float = MIN_KEY_HOLD_SEC,
    ) -> None:
        """Release a held key and press another key inside a single Playwright loop round-trip."""
        mapped_release: str | None = None
        if release_key is not None and str(release_key):
            norm = self._normalize_key(release_key)
            if norm in self._pressed_keys:
                self._pressed_keys[norm] -= 1
                if self._pressed_keys[norm] <= 0:
                    del self._pressed_keys[norm]
            mapped_release = self._map_key(release_key)
        mapped_press = self._map_key(press_key)
        hold_sec = max(MIN_KEY_HOLD_SEC, float(press_delay or 0.0))

        async def _act() -> None:
            kb = self.capture.page.keyboard
            if mapped_release:
                await kb.up(mapped_release)
            await kb.down(mapped_press)
            try:
                await asyncio.sleep(hold_sec)
            finally:
                await kb.up(mapped_press)

        self._run_action(_act(), op_name=f"release_and_press({release_key}->{press_key})")

    def _compute_pre_move(self, x: float, y: float) -> tuple[float, float]:
        fx, fy = float(x), float(y)
        dx = -1.0 if fx > 0 else 1.0
        dy = -1.0 if fy > 0 else 1.0
        vw = int(getattr(self.capture, "width", 0) or 0)
        vh = int(getattr(self.capture, "height", 0) or 0)
        pre_x = fx + dx
        pre_y = fy + dy
        if vw > 1:
            pre_x = max(0.0, min(float(vw - 1), pre_x))
        else:
            pre_x = max(0.0, pre_x)
        if vh > 1:
            pre_y = max(0.0, min(float(vh - 1), pre_y))
        else:
            pre_y = max(0.0, pre_y)
        return pre_x, pre_y

    async def _move_with_delta(self, x: float, y: float) -> None:
        fx, fy = float(x), float(y)
        mouse = self.capture.page.mouse
        prev = self._last_pointer_pos
        need_pre_move = prev is None or (
            int(round(prev[0])) == int(round(fx)) and int(round(prev[1])) == int(round(fy))
        )
        if need_pre_move:
            pre_x, pre_y = self._compute_pre_move(fx, fy)
            await mouse.move(pre_x, pre_y)
        await mouse.move(fx, fy)
        self._last_pointer_pos = (fx, fy)

    async def _log_click_diagnostic(self, x: float, y: float, reason: str) -> None:
        page = getattr(self.capture, "page", None)
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate):
            return
        try:
            info = await evaluate(
                """([cx, cy]) => {
                  const desc = (el) => {
                    if (!el) return 'null';
                    const tag = (el.tagName || '').toLowerCase();
                    const id = el.id ? '#' + el.id : '';
                    const cls = typeof el.className === 'string' && el.className.trim()
                      ? '.' + el.className.trim().split(/\\s+/).slice(0, 3).join('.')
                      : '';
                    return `${tag}${id}${cls}` || 'unknown';
                  };
                  const hit = document.elementFromPoint ? document.elementFromPoint(cx, cy) : null;
                  return {
                    hit: desc(hit),
                    active: desc(document.activeElement),
                    pointerLock: desc(document.pointerLockElement),
                    hasFocus: typeof document.hasFocus === 'function' ? document.hasFocus() : null,
                  };
                }""",
                [float(x), float(y)],
            )
            if isinstance(info, dict):
                logger.info(
                    "Browser click diagnostic (%s) at (%.0f, %.0f): hit=%s active=%s pointerLock=%s hasFocus=%s",
                    reason,
                    float(x),
                    float(y),
                    info.get("hit"),
                    info.get("active"),
                    info.get("pointerLock"),
                    info.get("hasFocus"),
                )
        except Exception as exc:
            logger.debug("Browser click diagnostic skipped (%s): %s", reason, exc)

    async def _ensure_pointer_inside_surface(self) -> None:
        if self._pointer_initialized:
            return
        vw = int(getattr(self.capture, "width", 0) or 1920)
        vh = int(getattr(self.capture, "height", 0) or 1080)
        cx = max(1, vw // 2)
        cy = max(1, vh // 2)
        await self._move_with_delta(float(cx), float(cy))
        await asyncio.sleep(MOUSE_DOWN_HOVER_SETTLE_SEC)
        self._pointer_initialized = True

    def move(self, x: int, y: int) -> None:
        async def _act() -> None:
            await self._move_with_delta(x, y)
            self._pointer_initialized = True

        self._run_action(_act(), op_name="move")

    def scroll(self, x: int, y: int, scroll_amount: int) -> None:
        raw_amount = int(scroll_amount)
        ticks = min(abs(raw_amount), SCROLL_MAX_TICKS)
        if ticks <= 0:
            return
        # Match upstream BrowserInteraction / Windows pydirect sign:
        # positive scroll_amount scrolls UP (negative deltaY); negative scrolls DOWN (positive deltaY).
        step_delta = -SCROLL_TICK_DELTA_PX if raw_amount > 0 else SCROLL_TICK_DELTA_PX

        async def _act() -> None:
            if x != -1 and y != -1:
                await self._move_with_delta(x, y)
                self._pointer_initialized = True
                await asyncio.sleep(SCROLL_HOVER_SETTLE_SEC)
            else:
                await self._ensure_pointer_inside_surface()
            mouse = self.capture.page.mouse
            for idx in range(ticks):
                await mouse.wheel(0, step_delta)
                if idx + 1 < ticks:
                    await asyncio.sleep(SCROLL_TICK_DELAY_SEC)

        self._run_action(_act(), op_name="scroll")
        time.sleep(0.02)

    def mouse_down(self, x: int = -1, y: int = -1, name: Any = None, key: str = "left") -> None:
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")

        async def _act() -> None:
            if x != -1 and y != -1:
                await self._move_with_delta(x, y)
                self._pointer_initialized = True
                await asyncio.sleep(MOUSE_DOWN_HOVER_SETTLE_SEC)
            else:
                await self._ensure_pointer_inside_surface()
            await self.capture.page.mouse.down(button=button)

        self._run_action(_act(), op_name=f"mouse_down({button})")
        self._mouse_button_down = True

    def mouse_up(self, name: Any = None, key: str = "left") -> None:
        if name in ("left", "right", "middle") and key == "left":
            key = str(name)
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")

        async def _act() -> None:
            await self.capture.page.mouse.up(button=button)

        self._run_action(_act(), op_name=f"mouse_up({button})")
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
        button = "right" if key == "right" else ("middle" if key == "middle" else "left")
        hold_sec = max(MIN_CLICK_HOLD_SEC, float(down_time or 0.0))

        diag_reason = ""
        if x != -1 and y != -1:
            with self._input_lock:
                self._click_count += 1
                pos = (int(round(x)), int(round(y)))
                if pos == self._last_click_pos:
                    self._repeat_click_count += 1
                else:
                    self._last_click_pos = pos
                    self._repeat_click_count = 1
                    self._repeat_diag_logged_pos = None

                if self._click_count == 1:
                    diag_reason = "first_click"
                elif self._repeat_click_count >= REPEAT_CLICK_DIAG_THRESHOLD and self._repeat_diag_logged_pos != pos:
                    diag_reason = f"repeated_click({self._repeat_click_count}x)"
                    self._repeat_diag_logged_pos = pos

        async def _act() -> None:
            mouse = self.capture.page.mouse
            if x != -1 and y != -1:
                await self._move_with_delta(x, y)
                self._pointer_initialized = True
                await asyncio.sleep(CLICK_HOVER_SETTLE_SEC)
            else:
                await self._ensure_pointer_inside_surface()
            await mouse.down(button=button)
            try:
                await asyncio.sleep(hold_sec)
            finally:
                await mouse.up(button=button)
            if diag_reason:
                await self._log_click_diagnostic(float(x), float(y), diag_reason)

        self._run_action(_act(), op_name=f"click({button})")

    def move_mouse_relative(self, dx: int, dy: int, *, steps: int = 5, delay: float = 0.005) -> bool:
        if hasattr(self.capture, "remote_mouse_delta"):
            return bool(self.capture.remote_mouse_delta(int(dx), int(dy), steps=steps, delay=delay))
        return False

    def smooth_drag(self, start: tuple[int, int], end: tuple[int, int], duration: float = 0.12) -> bool:
        if hasattr(self.capture, "remote_drag"):
            ok = bool(
                self.capture.remote_drag(
                    start[0],
                    start[1],
                    end[0],
                    end[1],
                    duration_ms=max(30, int(duration * 1000)),
                    steps=max(4, int(duration * 60)),
                )
            )
            self._last_pointer_pos = (float(end[0]), float(end[1])) if ok else None
            return ok
        time.sleep(max(0.0, duration))
        return False
