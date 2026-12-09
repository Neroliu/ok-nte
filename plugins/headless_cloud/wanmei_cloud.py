"""Wanmei Cloud Game (《异环云游戏》) state machine, SMS/captcha login, node select, queue & maintenance guard.

Tailored for https://yh.wanmei.com/cloud/ (WelinkCloudGame + WeLinkQueue + wmpoplogin0.0.2 + wanmeiCaptcha):
- Live WebRTC stream detection prioritizing ``#gameVideo`` / ``.game-container``
- Login detection via ``showLogon`` cookie and ``.login-after-panel`` / UID DOM state
- Stepwise phone + WanmeiCaptcha (smart AI verify / slider / pick-text) + SMS login APIs
- Auto-dismiss first-login free duration banner, browser notice, node picker & consume-duration confirm
- Queue progress tracking (``.queue-popup`` rank / queuesize / estimate)
- Two-stage (web DOM + in-game OCR) server maintenance detection
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import CloudLoginRequiredError, ServerMaintenanceError
from plugins.headless_cloud.config_overlay import DEFAULT_MAINTENANCE_KEYWORDS

logger = logging.getLogger("headless_cloud.wanmei")

LOBBY_AUTH_TEXTS = (
    "进入游戏",
    "退出登录",
    "免费时长",
    "付费时长",
    "剩余时长",
    "畅玩卡",
    "月卡特权",
)

QUEUE_TEXT_MARKERS = (
    "排队中",
    "高速排队中",
    "目前正排在第",
    "退出排队",
    "排队完成",
)

LOGIN_PROMPT_MARKERS = (
    "请输入手机号",
    "获取验证码",
    "重新获取(",
    "完美世界游戏用户协议",
    "请完成滑块验证",
    "点击按钮进行认证",
    "登录已失效",
    "请重新登录",
)

CONNECTION_ERROR_MARKERS = (
    "连接服务器超时",
    "服务器连接超时",
    "游戏启动异常",
    "游戏退出，请稍候重试",
    "网络异常，请稍候重试",
    "网络连接异常",
    "断开连接",
    "无启动参数",
)

# WanmeiCaptcha popup/slider/click-text & generic captcha containers
CAPTCHA_POPUP_SELECTORS = [
    ".sliderImgBox-sec",
    ".pickTextBox-sec",
    "[class*='sliderImgBox']",
    "[class*='pickTextBox']",
    "[class*='wanmeiCaptcha']",
    ".geetest_panel .geetest_panel_box",
    ".geetest_box",
    "[class*='captcha-popup']",
]

CAPTCHA_BAR_SELECTORS = [
    "#verify-bar .tester-preparebox",
    "#verify-bar .tester-box",
    "#verify-bar",
]

PHONE_INPUT_SELECTORS = [
    "#login-phone-input",
    "input[placeholder*='手机']",
    "input[type='tel']",
    "input[name*='phone']",
]

CODE_INPUT_SELECTORS = [
    "#phone-code-input",
    "input[placeholder*='验证码']",
    "input[name*='code']",
    "input[maxlength='6']",
]

PASSWORD_INPUT_SELECTORS = [
    "input[type='password']",
    "input[placeholder*='密码']",
]


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _extract_queue_info(text: str, dom_queue: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if isinstance(dom_queue, dict) and dom_queue.get("visible"):
        rank_raw = str(dom_queue.get("rank") or "").strip()
        size_raw = str(dom_queue.get("queuesize") or "").strip()
        est_raw = str(dom_queue.get("estimate") or "").strip()
        pos = int(rank_raw) if rank_raw.isdigit() else None
        total = int(size_raw) if size_raw.isdigit() else None
        return {
            "in_queue": True,
            "ready_to_enter": False,
            "position": pos,
            "total": total,
            "eta": f"{est_raw}分钟" if est_raw and est_raw != "--" else "",
            "node": str(dom_queue.get("node") or ""),
            "excerpt": str(dom_queue.get("text") or "")[:240],
        }

    norm = _normalize_text(text)
    if not any(m in norm for m in QUEUE_TEXT_MARKERS):
        return None
    pos = None
    total = None
    eta = ""
    m_pair = re.search(r"第\s*(\d+)\s*/\s*(\d+)\s*名", norm)
    if m_pair:
        pos = int(m_pair.group(1))
        total = int(m_pair.group(2))
    else:
        m_pos = re.search(r"(?:前面还有|当前排队|排在|第)\s*(\d+)\s*(?:人|位|名)?", norm)
        if m_pos:
            try:
                pos = int(m_pos.group(1))
            except ValueError:
                pos = None
    m_eta = re.search(r"预计等待\s*[>＞]?\s*([^\s，,。]{1,20})", norm)
    if m_eta:
        eta = m_eta.group(1)
    return {
        "in_queue": True,
        "ready_to_enter": "排队完成" in norm,
        "position": pos,
        "total": total,
        "eta": eta,
        "excerpt": norm[:240],
    }


class WanmeiCloudManager:
    """Manages 《异环云游戏》 (yh.wanmei.com/cloud) login, node selection, queue, game entry & maintenance."""

    def __init__(
        self,
        capture_getter: Callable[[], Any],
        settings_getter: Callable[[], dict[str, Any]],
        llm_vision_getter: Callable[[], Any] | None = None,
        logs_dir: str | Path = "logs",
        sessions_dir: str | Path = "configs/cloud_sessions",
    ):
        self._capture_getter = capture_getter
        self._settings_getter = settings_getter
        self._llm_vision_getter = llm_vision_getter
        self.logs_dir = Path(logs_dir)
        self.sessions_dir = Path(sessions_dir)

        self._lock = threading.Lock()
        self.state: str = "stopped"
        self.detail: str = ""
        self.url: str = ""
        self.uid: str = ""
        self.queue_info: dict[str, Any] | None = None
        self.maintenance_info: dict[str, Any] | None = None
        self.last_checked_at: float = 0.0
        self._last_login_stage: str = "idle"
        self._last_login_error: str = ""
        self._last_phone: str = ""

    def _capture(self) -> Any:
        return self._capture_getter()

    def _maintenance_keywords(self) -> list[str]:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        kws = mcfg.get("keywords") or DEFAULT_MAINTENANCE_KEYWORDS
        return [str(k).strip() for k in kws if str(k).strip()]

    def reset_maintenance(self) -> None:
        with self._lock:
            self.maintenance_info = None
            if self.state == "maintenance":
                self.state = "loading"

    def get_status(self) -> dict[str, Any]:
        cap = self._capture()
        connected = bool(cap is not None and cap.connected())
        with self._lock:
            state = self.state if connected or self.state == "maintenance" else "stopped"
            return {
                "state": state,
                "connected": connected,
                "logged_in": state in ("logged_in_lobby", "in_queue", "in_game"),
                "uid": self.uid,
                "url": self.url or (cap.get_current_url() if connected else ""),
                "detail": self.detail,
                "queue": self.queue_info,
                "maintenance": self.maintenance_info,
                "last_checked_at": self.last_checked_at,
                "login_stage": self._last_login_stage,
                "login_error": self._last_login_error,
            }

    # ── Maintenance detection ──

    def _match_maintenance_text(self, text: str) -> str | None:
        if not text:
            return None
        lower = text.lower()
        for kw in self._maintenance_keywords():
            if kw.lower() in lower:
                idx = lower.find(kw.lower())
                start = max(0, idx - 30)
                end = min(len(text), idx + len(kw) + 60)
                return _normalize_text(text[start:end])
        return None

    def check_web_maintenance(self, *, confirm: bool = False) -> str | None:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        if not mcfg.get("enabled", True):
            return None
        cap = self._capture()
        if cap is None or not cap.connected():
            return None

        checks = int(mcfg.get("confirm_checks", 2)) if confirm else 1
        interval = float(mcfg.get("confirm_interval", 2.0))
        matched_detail: str | None = None

        for i in range(max(1, checks)):
            http_err = getattr(cap, "_last_http_error", None)
            if isinstance(http_err, dict) and int(http_err.get("status", 0)) in (502, 503, 504):
                matched_detail = f"HTTP {http_err.get('status')} ({http_err.get('url', '')})"
            else:
                text = cap.get_visible_text()
                matched_detail = self._match_maintenance_text(text)
            if not matched_detail:
                return None
            if i + 1 < checks:
                time.sleep(max(0.2, interval))

        screenshot_path = ""
        if matched_detail and mcfg.get("save_screenshot", True):
            screenshot_path = self._save_maintenance_screenshot()

        with self._lock:
            self.state = "maintenance"
            self.detail = matched_detail
            self.maintenance_info = {
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "stage": "web",
                "detail": matched_detail,
                "screenshot_path": screenshot_path,
            }
        return matched_detail

    def check_ingame_ocr_maintenance(self, ocr_boxes: list[Any], _task: Any = None) -> str | None:
        mcfg = (self._settings_getter() or {}).get("maintenance") or {}
        if not mcfg.get("enabled", True):
            return None
        joined = " ".join(str(getattr(b, "name", b) or "") for b in (ocr_boxes or []))
        matched = self._match_maintenance_text(joined)
        if not matched:
            return None
        screenshot_path = self._save_maintenance_screenshot() if mcfg.get("save_screenshot", True) else ""
        with self._lock:
            self.state = "maintenance"
            self.detail = matched
            self.maintenance_info = {
                "detected_at": datetime.now().isoformat(timespec="seconds"),
                "stage": "ingame_ocr",
                "detail": matched,
                "screenshot_path": screenshot_path,
            }
        return matched

    def _save_maintenance_screenshot(self) -> str:
        cap = self._capture()
        if cap is None or not cap.connected():
            return ""
        try:
            jpg = cap.capture_jpeg(quality=80)
            if not jpg:
                return ""
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            path = self.logs_dir / f"maintenance_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
            path.write_bytes(jpg)
            return str(path)
        except Exception:
            return ""

    # ── Wanmei-specific DOM probe ──

    def _probe_wanmei_dom(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {}
        script = """() => {
            const isVis = (el) => {
                if (!el) return false;
                if (el.classList && el.classList.contains('hide')) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 2 && r.height > 2;
            };
            const afterPanel = document.querySelector('.login-after-panel');
            const beforePanel = document.querySelector('.login-before-panel');
            const popLogin = document.getElementById('pop-login');
            const uidSpan = document.querySelector('.login-after-panel .uid-panel span') || document.querySelector('.userInfo-panel [data-name="uid"]');
            const uid = uidSpan ? String(uidSpan.textContent || '').trim() : '';
            const queuePop = document.querySelector('.queue-popup');
            const queueVisible = isVis(queuePop);
            const nodePop = document.querySelector('.nodelist-popup');
            const consumePop = document.querySelector('.consume-duration-popup');
            const enterPop = document.querySelector('.enter-game-popup');
            const firstLogin = document.querySelector('.first-login-panel');
            const gameLoading = document.querySelector('.game-loading-layer');
            const gameContainer = document.querySelector('.game-container');
            const codeBtn = document.getElementById('phone-code-btn');
            const codeBtnText = codeBtn ? String(codeBtn.textContent || '').trim() : '';
            let smsCountdown = 0;
            const mCd = codeBtnText.match(/(\\d+)\\s*s/);
            if (mCd) smsCountdown = parseInt(mCd[1], 10) || 0;
            const wm = window.wmpoplogin || null;
            const hasSecCode = !!(wm && wm.secCode && wm.appId);
            const hasShowLogon = document.cookie.includes('showLogon=');
            const clauseAgreed = !!document.querySelector('.contract-privacy.active');
            return {
                login_after_visible: isVis(afterPanel),
                login_before_visible: isVis(beforePanel),
                pop_login_visible: isVis(popLogin),
                uid: uid && uid !== '--' ? uid : '',
                has_show_logon: hasShowLogon,
                has_sec_code: hasSecCode,
                clause_agreed: clauseAgreed,
                sms_countdown: smsCountdown,
                code_btn_text: codeBtnText,
                first_login_visible: isVis(firstLogin),
                node_popup_visible: isVis(nodePop),
                consume_popup_visible: isVis(consumePop),
                enter_popup_visible: isVis(enterPop),
                game_loading_visible: isVis(gameLoading),
                game_container_visible: isVis(gameContainer),
                queue: {
                    visible: queueVisible,
                    rank: queuePop ? String((queuePop.querySelector('[data-name="rank"]') || {}).textContent || '').trim() : '',
                    queuesize: queuePop ? String((queuePop.querySelector('[data-name="queuesize"]') || {}).textContent || '').trim() : '',
                    estimate: queuePop ? String((queuePop.querySelector('[data-name="estimate"]') || {}).textContent || '').trim() : '',
                    node: queuePop ? String((queuePop.querySelector('[data-name="node"] .name') || {}).textContent || '').trim() : '',
                    text: queuePop ? String(queuePop.innerText || '').trim() : '',
                }
            };
        }"""
        try:
            res = cap.evaluate_js(script)
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}

    def _collect_page_snapshot(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"connected": False}

        url = cap.get_current_url()
        has_stream = bool(cap.has_live_game_stream())
        auth = cap.get_auth_signals()
        dom = self._probe_wanmei_dom()
        frame_texts: list[str] = []
        main_text = ""
        try:
            frames = cap.evaluate_all_frames(
                "() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 4000) : ''"
            )
            for item in frames:
                t = str(item.get("result") or "")
                if t:
                    frame_texts.append(t)
                    if item.get("is_main"):
                        main_text = t
        except Exception:
            main_text = cap.get_visible_text()
            if main_text:
                frame_texts.append(main_text)

        dialog_msg = str(getattr(cap, "_last_dialog_message", "") or "").strip()
        if dialog_msg:
            self._last_login_error = dialog_msg

        return {
            "connected": True,
            "url": url,
            "has_stream": has_stream,
            "auth": auth,
            "dom": dom,
            "main_text": _normalize_text(main_text),
            "combined_text": _normalize_text("\n".join(frame_texts)),
        }

    def inspect_state(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                self.state = "stopped"
                self.detail = "浏览器未启动"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        snap = self._collect_page_snapshot()
        url = snap.get("url", "")
        text = snap.get("combined_text", "")
        has_stream = bool(snap.get("has_stream"))
        auth = snap.get("auth") or {}
        dom = snap.get("dom") or {}

        uid = str(dom.get("uid") or "")
        if uid:
            with self._lock:
                self.uid = uid

        # 1. Maintenance check (unless already streaming live game)
        if not has_stream:
            maint = self._match_maintenance_text(text)
            if maint:
                self.check_web_maintenance(confirm=False)
                return self.get_status()

        # 2. Live WebRTC game stream active
        if has_stream:
            with self._lock:
                self.state = "in_game"
                self.url = url
                self.detail = "已进入《异环云游戏》实时画面"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        # 3. Queue state
        q_info = _extract_queue_info(text, dom.get("queue"))
        if q_info is not None:
            with self._lock:
                self.state = "in_queue"
                self.url = url
                self.detail = q_info["excerpt"][:120] or "云游戏排队中"
                self.queue_info = q_info
                self.last_checked_at = time.time()
            return self.get_status()

        # 4. Explicit logged-in lobby / loading game
        is_logged_in_dom = bool(dom.get("login_after_visible") or dom.get("has_show_logon") or dom.get("game_loading_visible"))
        pop_login_visible = bool(dom.get("pop_login_visible"))
        login_before_visible = bool(dom.get("login_before_visible"))

        if dom.get("game_loading_visible"):
            with self._lock:
                self.state = "logged_in_lobby"
                self.url = url
                self.detail = "游戏启动中，正在等待《异环》云游戏画面加载"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        if pop_login_visible or (login_before_visible and not is_logged_in_dom):
            with self._lock:
                self.state = "need_login"
                self.url = url
                self.detail = "需要完成完美世界通行证手机号验证码登录"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        login_prompt_hit = any(m in text for m in LOGIN_PROMPT_MARKERS)
        lobby_hit = any(m in text for m in LOBBY_AUTH_TEXTS)
        session_expired = "登录已失效" in text or "请重新登录" in text

        if session_expired or (login_prompt_hit and not is_logged_in_dom and not ("退出登录" in text or "进入游戏" in text)):
            with self._lock:
                self.state = "need_login"
                self.url = url
                self.detail = "需要完成完美世界通行证登录（手机号 + 人机验证 + 短信验证码）"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        if is_logged_in_dom or lobby_hit or bool(auth.get("has_token")):
            with self._lock:
                self.state = "logged_in_lobby"
                self.url = url
                self.detail = f"已登录《异环云游戏》大厅{f' (UID: {uid})' if uid else ''}，等待进入游戏"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        with self._lock:
            self.state = "loading"
            self.url = url
            self.detail = text[:120] if text else "《异环云游戏》页面加载中"
            self.queue_info = None
            self.last_checked_at = time.time()
        return self.get_status()

    # ── UI button click helpers ──

    def _click_text_button(self, labels: list[str] | tuple[str, ...]) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"clicked": False, "label": ""}
        script = """(labels) => {
            const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
            const isVisible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 10 && r.height >= 10;
            };
            const nodes = Array.from(document.querySelectorAll('button, [role="button"], a, div, span'));
            for (const want of labels) {
                let best = null;
                let bestLen = 1e9;
                for (const el of nodes) {
                    if (!isVisible(el)) continue;
                    const txt = norm(el.innerText || el.textContent);
                    if (!txt || !txt.includes(want)) continue;
                    if (txt.length > want.length + 18) continue;
                    if (txt.length < bestLen) {
                        best = el;
                        bestLen = txt.length;
                    }
                }
                if (best) {
                    const r = best.getBoundingClientRect();
                    best.click();
                    return { clicked: true, label: want, x: r.left + r.width / 2, y: r.top + r.height / 2 };
                }
            }
            return { clicked: false, label: '' };
        }"""
        frames = cap.evaluate_all_frames(script, list(labels))
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("clicked"):
                return res
        return {"clicked": False, "label": ""}

    def _handle_wanmei_popups(self) -> bool:
        """Handle Wanmei cloud game popups: daily reward, browser notice, node picker, duration confirm."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return False

        script = """() => {
            const isVis = (el) => {
                if (!el) return false;
                if (el.classList && el.classList.contains('hide')) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 10 && r.height > 10;
            };
            // 1. Daily first-login free duration reward banner
            const firstLogin = document.querySelector('.first-login-panel');
            if (isVis(firstLogin)) {
                firstLogin.click();
                return 'dismiss_first_login';
            }
            // 2. Browser compatibility notice popup (.enter-game-popup)
            const enterPop = document.querySelector('.enter-game-popup');
            if (isVis(enterPop)) {
                const btn = enterPop.querySelector('.btn.confirm');
                if (btn) { btn.click(); return 'confirm_enter_popup'; }
            }
            // 3. Node selection popup (.nodelist-popup): pick healthiest node (speed-0 > speed-1 > first)
            const nodePop = document.querySelector('.nodelist-popup');
            if (isVis(nodePop)) {
                const item =
                    nodePop.querySelector('.scroll-panel .item-panel.speed-0') ||
                    nodePop.querySelector('.scroll-panel .item-panel.speed-1') ||
                    nodePop.querySelector('.scroll-panel .item-panel');
                if (item) {
                    item.click();
                    const confirmBtn = nodePop.querySelector('.btn.confirm');
                    if (confirmBtn) confirmBtn.click();
                    return 'select_node_and_confirm';
                }
            }
            // 4. Consume duration confirmation popup (.consume-duration-popup)
            const consumePop = document.querySelector('.consume-duration-popup');
            if (isVis(consumePop)) {
                const btn = consumePop.querySelector('.btn.confirm, [data-btn="confirm"]');
                if (btn) { btn.click(); return 'confirm_consume_duration'; }
            }
            return '';
        }"""
        try:
            action = cap.evaluate_js(script)
            if action:
                logger.info("Handled Wanmei cloud popup: %s", action)
                return True
        except Exception:
            pass

        snap = self._collect_page_snapshot()
        text = snap.get("combined_text", "")
        if any(m in text for m in CONNECTION_ERROR_MARKERS):
            res = self._click_text_button(["重试连接", "重新连接", "确定", "知道了"])
            return bool(res.get("clicked"))
        return False

    # ── Enter game & queue polling ──

    def enter_game(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        account_tag: str = "default",
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器尚未启动")

        cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
        max_wait = float(timeout if timeout is not None else cloud_cfg.get("queue_timeout", 3600))
        deadline = time.monotonic() + max(10.0, max_wait)
        last_start_click = 0.0
        loading_since = time.monotonic()

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "state": self.state, "message": "已取消进入游戏"}

            st = self.inspect_state()
            state = st.get("state")

            if state == "maintenance":
                info = self.maintenance_info or {}
                raise ServerMaintenanceError(
                    "检测到《异环云游戏》服务器正在维护",
                    detail=str(info.get("detail") or self.detail),
                    screenshot_path=str(info.get("screenshot_path") or ""),
                )

            if state == "in_game":
                self.save_session_snapshot(account_tag=account_tag)
                cap.focus_game_surface()
                return {"ok": True, "state": "in_game", "message": "已成功进入《异环云游戏》"}

            if state == "need_login":
                raise CloudLoginRequiredError("《异环云游戏》登录态不存在或已过期，请先通过 Web 控制台完成手机号登录")

            if self._handle_wanmei_popups():
                time.sleep(1.0)
                continue

            if state == "logged_in_lobby":
                if time.monotonic() - last_start_click >= 4.0:
                    clicked_dom = cap.evaluate_js(
                        """() => {
                            const btn = document.querySelector('.login-after-panel .start-game-btn');
                            if (!btn) return false;
                            const st = window.getComputedStyle(btn);
                            if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
                            btn.click();
                            return true;
                        }"""
                    )
                    if clicked_dom:
                        logger.info("Clicked Wanmei cloud .start-game-btn")
                        last_start_click = time.monotonic()
                    else:
                        clicked = self._click_text_button(["进入游戏", "开始游戏", "立即体验"])
                        if clicked.get("clicked"):
                            logger.info("Clicked cloud game start button: %s", clicked.get("label"))
                            last_start_click = time.monotonic()
            elif state == "in_queue":
                q = self.queue_info or {}
                logger.info("Waiting in《异环云游戏》queue: rank=%s/%s eta=%s", q.get("position"), q.get("total"), q.get("eta"))
            elif state == "loading":
                if time.monotonic() - loading_since > 25.0:
                    self._click_text_button(["进入游戏", "开始游戏", "重新加载"])
                    loading_since = time.monotonic()

            time.sleep(1.5)

        return {"ok": False, "state": self.state, "message": f"等待进入《异环云游戏》超时 ({int(max_wait)}s)"}

    # ── Session persistence snapshot ──

    def save_session_snapshot(self, account_tag: str = "default") -> Path | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        try:
            state = cap.export_storage_state()
            if not state:
                return None
            safe = re.sub(r'[\\/:*?"<>|\s]+', "_", (account_tag or "default").strip()) or "default"
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            out = self.sessions_dir / f"{safe}.json"
            out.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            return out
        except Exception as e:
            logger.debug("Saving session snapshot failed: %s", e)
            return None

    # ── Captcha & QR Code helpers ──

    def _find_visible_box(self, selectors: list[str], *, min_w: float = 50.0, min_h: float = 30.0) -> dict[str, Any] | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        script = """([selectors, minW, minH]) => {
            for (const sel of selectors) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width >= minW && r.height >= minH) {
                        return { selector: sel, x: r.left, y: r.top, width: r.width, height: r.height };
                    }
                }
            }
            return null;
        }"""
        frames = cap.evaluate_all_frames(script, [selectors, min_w, min_h])
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("width", 0) >= min_w:
                ox, oy = item.get("offset") or [0.0, 0.0]
                return {
                    "selector": res["selector"],
                    "frame_url": item.get("url", ""),
                    "x": float(res["x"]) + float(ox),
                    "y": float(res["y"]) + float(oy),
                    "width": float(res["width"]),
                    "height": float(res["height"]),
                }
        return None

    def _find_qrcode_element(self) -> dict[str, Any] | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        script = """() => {
            const isVisible = (el) => {
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 90 && r.height >= 90 && r.width <= 480 && r.height <= 480;
            };
            const isSquare = (r) => Math.abs(r.width - r.height) <= Math.max(24, r.width * 0.25);
            const qrHints = ['qr', 'qrcode', 'scan'];
            const candidates = Array.from(document.querySelectorAll('canvas, img'));
            for (const el of candidates) {
                if (!isVisible(el)) continue;
                const r = el.getBoundingClientRect();
                if (!isSquare(r)) continue;
                const meta = (
                    String(el.id || '') + ' ' +
                    String(el.className || '') + ' ' +
                    String(el.alt || '') + ' ' +
                    String(el.parentElement ? el.parentElement.className : '')
                ).toLowerCase();
                if (qrHints.some((h) => meta.includes(h))) {
                    let dataUrl = '';
                    try {
                        if (el.tagName === 'CANVAS') dataUrl = el.toDataURL('image/png');
                        else if (String(el.src || '').startsWith('data:image/')) dataUrl = el.src;
                    } catch (e) {}
                    return { tag: el.tagName, x: r.left, y: r.top, width: r.width, height: r.height, data_url: dataUrl };
                }
            }
            return null;
        }"""
        frames = cap.evaluate_all_frames(script)
        for item in frames:
            res = item.get("result")
            if isinstance(res, dict) and res.get("width", 0) >= 90:
                ox, oy = item.get("offset") or [0.0, 0.0]
                return {
                    "tag": res.get("tag", ""),
                    "frame_url": item.get("url", ""),
                    "x": float(res["x"]) + float(ox),
                    "y": float(res["y"]) + float(oy),
                    "width": float(res["width"]),
                    "height": float(res["height"]),
                    "data_url": str(res.get("data_url") or ""),
                }
        return None

    def login_get_qrcode(self, *, refresh_if_expired: bool = True) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "available": False, "message": "无头浏览器尚未启动"}
        qr = self._find_qrcode_element()
        if qr is None:
            return {
                "ok": False,
                "available": False,
                "message": "《异环云游戏》网页版当前采用手机号 + 人机验证 + 短信验证码登录，未提供扫码二维码",
                "state": self.inspect_state().get("state"),
            }
        return {
            "ok": True,
            "available": True,
            "message": "已获取登录二维码",
            "box": {"x": qr["x"], "y": qr["y"], "width": qr["width"], "height": qr["height"]},
            "expired": False,
            "data_url_present": bool(qr.get("data_url")),
        }

    def login_get_qrcode_image(self) -> bytes | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        qr = self._find_qrcode_element()
        if qr is None:
            return None
        data_url = str(qr.get("data_url") or "")
        if data_url.startswith("data:image/") and "," in data_url:
            try:
                return base64.b64decode(data_url.split(",", 1)[1])
            except Exception:
                pass
        return cap.capture_clip_png(qr["x"] - 8, qr["y"] - 8, qr["width"] + 16, qr["height"] + 16)

    # ── Stepwise Phone / WanmeiCaptcha / SMS Login (aligned with OK-WW & OK-EF API) ──

    def login_status(self) -> dict[str, Any]:
        st = self.inspect_state()
        cap = self._capture()
        connected = bool(cap is not None and cap.connected())
        dom = self._probe_wanmei_dom() if connected else {}
        captcha_box = self._find_visible_box(CAPTCHA_POPUP_SELECTORS, min_w=80, min_h=60) if connected else None
        phone_vis = cap.has_visible_selector_in_frames(PHONE_INPUT_SELECTORS) if connected else {"found": False}
        auth = cap.get_auth_signals() if connected else {}

        logged_in = st.get("state") in ("logged_in_lobby", "in_queue", "in_game")
        captcha_verified = bool(dom.get("has_sec_code"))
        sms_countdown = int(dom.get("sms_countdown") or 0)
        dialog_visible = bool(dom.get("pop_login_visible") or phone_vis.get("found"))
        stage = (
            "logged_in"
            if logged_in
            else (
                "captcha"
                if captcha_box
                else (
                    "code_sent"
                    if sms_countdown > 0
                    else ("login_dialog" if dialog_visible else self._last_login_stage)
                )
            )
        )
        return {
            "ok": True,
            "logged_in": logged_in,
            "uid": str(dom.get("uid") or self.uid),
            "has_token": bool(auth.get("has_token") or dom.get("has_show_logon")),
            "state": st.get("state"),
            "stage": stage,
            "login_dialog_visible": dialog_visible,
            "captcha_verified": captcha_verified,
            "qrcode_available": False,
            "captcha_required": bool(captcha_box),
            "captcha": {
                "active": bool(captcha_box),
                "box": captcha_box,
                "hint": "请完成完美人机验证（滑块/点选）" if captcha_box else "",
            },
            "sms_countdown": sms_countdown,
            "error_message": self._last_login_error,
            "message": "已登录" if logged_in else (st.get("detail") or "未登录"),
        }

    def login_open(self, *, force: bool = False, timeout: float = 8.0, poll_interval: float = 0.4) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}

        st = self.login_status()
        if st.get("logged_in") and not force:
            return {**st, "ok": True, "message": "当前已处于登录状态"}

        # Clear stale dialog error
        if hasattr(cap, "_last_dialog_message"):
            cap._last_dialog_message = ""
        self._last_login_error = ""

        # Trigger Wanmei login modal via .login-before-panel .start-btn or wmpoplogin.reload() + #pop-login
        cap.evaluate_js(
            """() => {
                const startBtn = document.querySelector('.login-before-panel .start-btn');
                if (startBtn) {
                    const st = window.getComputedStyle(startBtn);
                    if (st && st.display !== 'none' && st.visibility !== 'hidden') {
                        startBtn.click();
                        return true;
                    }
                }
                if (window.wmpoplogin && typeof window.wmpoplogin.reload === 'function') {
                    window.wmpoplogin.reload();
                }
                const pop = document.getElementById('pop-login');
                if (pop) {
                    pop.style.display = 'block';
                    return true;
                }
                return false;
            }"""
        )

        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            cur = self.login_status()
            if cur.get("logged_in") or cur.get("login_dialog_visible"):
                self._last_login_stage = cur.get("stage", "login_dialog")
                return {**cur, "ok": True, "message": "登录弹窗已就绪"}
            time.sleep(max(0.15, float(poll_interval)))

        cur = self.login_status()
        return {**cur, "ok": False, "message": "未检测到登录弹窗，请通过实时画面点击开始游戏"}

    def login_input_phone(self, phone: str, *, agree: bool = True) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clean = re.sub(r"\D", "", str(phone or ""))
        if len(clean) < 7:
            return {"ok": False, "message": "请输入有效的手机号"}

        res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self.login_open(force=False, timeout=4.0)
            res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._last_login_error = "未找到手机号输入框"
            return {"ok": False, "message": self._last_login_error}

        self._last_phone = clean
        if agree:
            cap.evaluate_js(
                """() => {
                    const p = document.querySelector('#pop-login .contract-privacy');
                    if (p && !p.classList.contains('active')) {
                        p.click();
                    }
                    return true;
                }"""
            )
        self._last_login_stage = "phone_entered"
        self._last_login_error = ""
        return {**self.login_status(), "ok": True, "message": "已填入手机号并勾选用户协议"}

    def login_send_code(self, *, timeout: float = 5.0, poll_interval: float = 0.4) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        if hasattr(cap, "_last_dialog_message"):
            cap._last_dialog_message = ""
        self._last_login_error = ""

        # Wanmei login requires completing #verify-bar captcha BEFORE clicking #phone-code-btn.
        dom = self._probe_wanmei_dom()
        if not dom.get("has_sec_code"):
            # Click the WanmeiCaptcha smart verification bar first
            bar = self._find_visible_box(CAPTCHA_BAR_SELECTORS, min_w=40, min_h=20)
            if bar is not None:
                cap.remote_click(bar["x"] + bar["width"] / 2, bar["y"] + bar["height"] / 2)
            else:
                cap.evaluate_js(
                    """() => {
                        const el = document.querySelector('#verify-bar .tester-preparebox, #verify-bar .tester-box, #verify-bar');
                        if (el) { el.click(); return true; }
                        return false;
                    }"""
                )
            # Wait briefly to see if smart AI verify auto-succeeds or opens a puzzle popup
            wait_cap = time.monotonic() + min(3.5, max(1.5, float(timeout) * 0.6))
            while time.monotonic() < wait_cap:
                st_mid = self.login_status()
                if st_mid.get("captcha_required"):
                    self._last_login_stage = "captcha"
                    return {
                        **st_mid,
                        "ok": True,
                        "message": "已触发完美人机验证，请在左侧画面完成滑块/点选后再点获取验证码",
                    }
                if st_mid.get("captcha_verified"):
                    break
                time.sleep(0.3)

        # Click #phone-code-btn once secCode is ready (or attempt click to surface exact error)
        clicked = cap.evaluate_js(
            """() => {
                const btn = document.getElementById('phone-code-btn');
                if (btn && !btn.disabled) {
                    btn.click();
                    return true;
                }
                return false;
            }"""
        )
        if not clicked:
            res_btn = self._click_text_button(["获取验证码", "发送验证码", "重新获取"])
            if not res_btn.get("clicked"):
                self._last_login_error = "未找到获取验证码按钮（可能正在倒计时）"
                return {**self.login_status(), "ok": False, "message": self._last_login_error}

        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            st = self.login_status()
            if st.get("captcha_required"):
                self._last_login_stage = "captcha"
                return {**st, "ok": True, "message": "已触发人机验证，请完成滑块/点选验证"}
            if int(st.get("sms_countdown") or 0) > 0:
                self._last_login_stage = "code_sent"
                return {**st, "ok": True, "message": f"短信验证码已发送（{st['sms_countdown']}s 后可重发）"}
            time.sleep(max(0.15, float(poll_interval)))

        st = self.login_status()
        err = st.get("error_message") or ""
        if err and "已发送" not in err:
            return {**st, "ok": False, "message": err}
        self._last_login_stage = "code_sent"
        return {**st, "ok": True, "message": "已触发发送短信验证码"}

    def login_get_captcha(self) -> dict[str, Any]:
        st = self.login_status()
        return {
            "ok": True,
            "captcha_required": bool(st.get("captcha_required")),
            "captcha_verified": bool(st.get("captcha_verified")),
            "captcha": st.get("captcha"),
            "message": "检测到人机验证" if st.get("captcha_required") else "当前无活跃人机验证",
        }

    def login_get_captcha_image(self) -> bytes | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        box = self._find_visible_box(CAPTCHA_POPUP_SELECTORS, min_w=80, min_h=60)
        if box is None:
            return None
        return cap.capture_clip_png(box["x"], box["y"], box["width"], box["height"])

    def login_interact_captcha(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        p = params or {}
        act = (action or "").strip().lower()
        box = self._find_visible_box(CAPTCHA_POPUP_SELECTORS, min_w=80, min_h=60)
        ox = float(box["x"]) if (box and p.get("relative_to_box")) else 0.0
        oy = float(box["y"]) if (box and p.get("relative_to_box")) else 0.0

        if act == "refresh":
            cap.evaluate_js(
                """() => {
                    if (window.wmpoplogin && typeof window.wmpoplogin.getCapTicket === 'function') {
                        window.wmpoplogin.getCapTicket();
                        return true;
                    }
                    return false;
                }"""
            )
            self._click_text_button(["请点击重试", "刷新", "换一张"])
        elif act == "click":
            cap.remote_click(float(p["x"]) + ox, float(p["y"]) + oy)
        elif act == "drag":
            cap.remote_drag(
                float(p["x1"]) + ox,
                float(p["y1"]) + oy,
                float(p["x2"]) + ox,
                float(p["y2"]) + oy,
                duration_ms=int(p.get("duration_ms", 420)),
                steps=int(p.get("steps", 20)),
            )
        else:
            return {"ok": False, "message": f"不支持的验证码操作: {action}"}

        if wait_after > 0:
            time.sleep(min(5.0, float(wait_after)))
        return {**self.login_status(), "ok": True, "message": f"已执行人机验证操作: {act}"}

    def login_input_code(self, code: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        clean = str(code or "").strip()
        if not clean:
            return {"ok": False, "message": "验证码不能为空"}
        res = cap.find_frame_and_fill(CODE_INPUT_SELECTORS, clean)
        if not res.get("ok"):
            self._last_login_error = "未找到验证码输入框"
            return {"ok": False, "message": self._last_login_error}
        self._last_login_stage = "code_entered"
        return {**self.login_status(), "ok": True, "message": "已填入短信验证码"}

    def login_input_password(self, password: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "message": "无头浏览器尚未启动"}
        if not password:
            return {"ok": False, "message": "密码不能为空"}
        res = cap.find_frame_and_fill(PASSWORD_INPUT_SELECTORS, password)
        if not res.get("ok"):
            self._last_login_error = "《异环云游戏》当前使用手机号短信验证码登录，未找到密码输入框"
            return {"ok": False, "message": self._last_login_error}
        self._last_login_stage = "password_entered"
        return {**self.login_status(), "ok": True, "message": "已填入密码"}

    def login_submit(
        self,
        *,
        account_tag: str = "default",
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "logged_in": False, "message": "无头浏览器尚未启动"}
        if hasattr(cap, "_last_dialog_message"):
            cap._last_dialog_message = ""
        self._last_login_error = ""

        # Ensure user agreement is checked and click #login-submit
        cap.evaluate_js(
            """() => {
                const p = document.querySelector('#pop-login .contract-privacy');
                if (p && !p.classList.contains('active')) p.click();
                const btn = document.getElementById('login-submit');
                if (btn) { btn.click(); return true; }
                return false;
            }"""
        )

        deadline = time.monotonic() + max(1.0, float(timeout))
        while time.monotonic() < deadline:
            st = self.login_status()
            if st.get("logged_in"):
                self.save_session_snapshot(account_tag=account_tag)
                self._last_login_stage = "logged_in"
                self._last_login_error = ""
                return {**st, "ok": True, "logged_in": True, "message": "《异环云游戏》登录成功"}
            if st.get("captcha_required"):
                return {**st, "ok": False, "logged_in": False, "message": "需要完成人机验证"}
            time.sleep(max(0.2, float(poll_interval)))

        st = self.login_status()
        err = st.get("error_message") or "等待登录态生效超时，请检查验证码或人机验证"
        return {**st, "ok": False, "logged_in": False, "message": err}

    def sms_send_code(self, phone: str) -> dict[str, Any]:
        open_res = self.login_open(force=False, timeout=5.0)
        if open_res.get("logged_in"):
            return open_res
        p_res = self.login_input_phone(phone, agree=True)
        if not p_res.get("ok"):
            return p_res
        return self.login_send_code(timeout=5.0)

    def sms_verify_code(
        self,
        code: str,
        *,
        account_tag: str = "default",
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        c_res = self.login_input_code(code)
        if not c_res.get("ok"):
            return {**c_res, "logged_in": False}
        return self.login_submit(account_tag=account_tag, timeout=timeout, poll_interval=poll_interval)
