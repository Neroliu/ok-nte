"""Wanmei Cloud Game (《异环云游戏》) state machine, dual-mode SMS login, node select, queue & maintenance guard.

Tailored for https://yh.wanmei.com/cloud/ (WelinkCloudGame + WeLinkQueue + wmpoplogin0.0.2 + wanmeiCaptcha):
- Mode 1 (NTEUID-style direct Wanmei Passport + official browser WanmeiCaptcha):
  Prepares ``capTicket`` & ``areaCodes`` from ``https://id.wanmei.com``, lets the user solve
  the official ``WanmeiCaptcha`` widget directly in their own browser (zero CAPTCHA bypass),
  exchanges SMS login for ``.wanmei.com`` cookies, and injects them into headless Chromium.
- Mode 2 (OK-WW-aligned stepwise browser login API):
  Full ``/api/cloudgame/login/*`` contract (standardized ``stage`` codes, ``drag`` / ``clicks`` /
  ``click`` / ``refresh`` human CAPTCHA forwarding, ``phone_masked``, ``sms_countdown``, strict
  post-submit verification, and maintenance guards) compatible with ``CloudGameUID``.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from plugins.headless_cloud import (
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    ServerMaintenanceError,
)
from plugins.headless_cloud.config_overlay import DEFAULT_CLOUD_URL, DEFAULT_MAINTENANCE_KEYWORDS
from plugins.headless_cloud.headless_browser import sanitize_account_tag
from plugins.headless_cloud.wanmei_auth import (
    WANMEI_CAP_APP_ID,
    WANMEI_CAPTCHA_SCRIPT_URL,
    WanmeiAuthError,
    WanmeiPassportSessionStore,
    mask_phone,
)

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
    "获取节点列表失败",
    "数据返回异常",
)

FATAL_ENVIRONMENT_ERROR_MARKERS = (
    "当前环境不满足云游戏运行要求",
    "暂不支持当前浏览器",
    "浏览器不支持",
    "不支持WebRTC",
)

CAPTCHA_POPUP_SELECTORS = [
    ".sliderImgBox-sec",
    ".pickTextBox-sec",
    "[id^='sliderImgBox_sec']",
    "[id^='pickTextBox_sec']",
    "[class*='sliderImgBox']",
    "[class*='pickTextBox']",
    "[class*='moveCaptcha']",
    "[class*='slideCaptcha']",
    "[class*='wanmeiCaptcha']",
    "[class*='wm-captcha']",
    "[class*='wm_captcha']",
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


CLOUD_NO_PLAYTIME_MESSAGE = "云游戏无畅玩卡且可用游戏时长为 0，已自动停止任务"

_PASS_NAME_RE = r"(?:尊享畅玩卡|超级畅玩卡|云游戏畅玩卡|畅玩卡|体验卡|无限畅玩卡|无限畅玩会员|无限畅玩|畅玩会员|会员畅玩|月卡特权|月卡)"
_PROMO_PREFIX_RE = re.compile(r"(?:立即|去|点击)?(?:开通|购买|充值|赠送|售价|立享|升级|解锁|享)\s*$")
_PROMO_PRICE_SUFFIX_RE = re.compile(r"^\s*(?:仅需|仅售|只要|元|¥|￥|起|体验)")

_PASS_DAYS_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,10}}(?:剩余|还剩|有效期剩余)\s*(\d{{1,4}})\s*天"
)
_PASS_BARE_DAYS_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,6}}(\d{{1,4}})\s*天(?:后到期|有效|剩余)?"
)
_PASS_EXPIRE_DATE_RE = re.compile(
    rf"({_PASS_NAME_RE})[^\n]{{0,18}}?(?:有效期至|到期时间|到期日|有效至|至)\s*(\d{{4}})\s*[-/.年]\s*(\d{{1,2}})\s*[-/.月]\s*(\d{{1,2}})\s*日?"
)
_PASS_DATE_EXPIRE_RE = re.compile(
    rf"({_PASS_NAME_RE})[^\n]{{0,14}}?(\d{{4}})\s*[-/.年]\s*(\d{{1,2}})\s*[-/.月]\s*(\d{{1,2}})\s*日?\s*(?:到期|过期|截止)"
)
_PASS_ACTIVE_WORD_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,8}}(已开通|生效中|使用中|有效期内|会员有效|有效|无限时长|不限时)"
)
_PASS_ACTIVE_BEFORE_RE = re.compile(
    rf"(正在使用)[\s]{{0,4}}({_PASS_NAME_RE})"
)
_PASS_INACTIVE_AFTER_RE = re.compile(
    rf"({_PASS_NAME_RE})[\s:：()（）\[\]【】]{{0,10}}(未开通|未购买|已过期|已到期|立即开通|去开通|点击开通|开通)"
)
_PASS_INACTIVE_BEFORE_RE = re.compile(
    rf"(未开通|暂无|无|立即开通|去开通|点击开通|开通)[\s]{{0,4}}({_PASS_NAME_RE})"
)

_DUR_UNIT_RE = (
    r"(?:\d{1,3}:\d{2}:\d{2}"
    r"|\d+\s*天\s*\d+\s*(?:小时|时|h)\s*\d+\s*(?:分钟|分|m)"
    r"|\d+\s*(?:小时|时|hrs?|h)\s*\d+\s*(?:分钟|分|mins?|m)(?:\s*\d+\s*(?:秒钟|秒|secs?|s))?"
    r"|\d+\s*(?:小时|时|hrs?|h)"
    r"|\d+\s*(?:分钟|分|mins?|m)"
    r"|\d+\s*(?:秒钟|秒|secs?|s))"
)
_DUR_OR_ZERO_RE = rf"(?:{_DUR_UNIT_RE}|\d{{1,3}}:\d{{2}}(?=\s|$|[，。,、|/|;；)）])|0(?=\s|$|[，。,、|/|;；)）]))"

_FREE_TIME_RE = re.compile(
    rf"(?:每日免费时长|免费剩余时长|免费游戏时长|免费时长|赠送时长|体验时长|试玩时长|免费剩余)\s*[:：为]?\s*({_DUR_OR_ZERO_RE})",
    re.IGNORECASE,
)
_PAID_TIME_RE = re.compile(
    rf"(?:付费剩余时长|付费游戏时长|付费时长|购买时长|充值时长|计费时长|时长卡剩余|云币时长|付费剩余)\s*[:：为]?\s*({_DUR_OR_ZERO_RE})",
    re.IGNORECASE,
)
_COIN_TIME_RE = re.compile(
    rf"(?:鸣潮币|云币)\s*[:：]?\s*({_DUR_UNIT_RE})",
    re.IGNORECASE,
)
_REMAIN_TIME_RE = re.compile(
    rf"(?:剩余可用时长|总可用时长|可用游戏时长|剩余游戏时长|云游戏时长|可用时长|剩余时长|当前时长|剩余时间)\s*[:：为]?\s*({_DUR_OR_ZERO_RE})",
    re.IGNORECASE,
)

_EXPLICIT_ZERO_DURATION_MARKERS = (
    "时长不足",
    "游戏时长不足",
    "云游戏时长不足",
    "可用时长不足",
    "剩余时长不足",
    "剩余时长为0",
    "剩余时长为 0",
    "可用时长为0",
    "可用时长为 0",
    "可用游戏时长为0",
    "可用游戏时长为 0",
    "时长已用完",
    "游戏时长已用完",
    "时长已耗尽",
    "可用时长已耗尽",
    "请购买时长",
    "请先购买时长",
    "暂无可用时长",
    "无可用时长",
    "当前无可用时长",
)
_FREE_EXHAUSTED_MARKERS = (
    "免费时长已用完",
    "免费时长已耗尽",
    "今日免费时长已用完",
    "免费体验时长已用完",
)


def default_cloud_quota(*, supported: bool = True) -> dict[str, Any]:
    """Return the unified unchecked cloud_quota payload."""
    return {
        "supported": bool(supported),
        "checked": False,
        "has_pass": None,
        "pass_name": "",
        "pass_days_left": None,
        "pass_expire_text": "",
        "remaining_minutes": None,
        "free_minutes": None,
        "paid_minutes": None,
        "remaining_text": "",
        "can_play": None,
        "exhausted": False,
        "raw_summary": "",
    }


def _format_minutes_cn(minutes: int) -> str:
    mins = max(0, int(minutes))
    if mins == 0:
        return "0分钟"
    hours, rem = divmod(mins, 60)
    if hours > 0 and rem > 0:
        return f"{hours}小时{rem}分钟"
    if hours > 0:
        return f"{hours}小时"
    return f"{rem}分钟"


def _parse_duration_to_minutes(expr: str, *, allow_bare_zero: bool = False) -> int | None:
    s = (expr or "").strip()
    if not s:
        return None
    m_hms = re.fullmatch(r"(\d{1,3}):(\d{2}):(\d{2})", s)
    if m_hms:
        total_sec = int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))
        return 0 if total_sec == 0 else (total_sec + 59) // 60
    m_hm = re.fullmatch(r"(\d{1,3}):(\d{2})", s)
    if m_hm:
        return int(m_hm.group(1)) * 60 + int(m_hm.group(2))
    m_units = re.fullmatch(
        r"(?:(\d+)\s*天)?\s*(?:(\d+)\s*(?:小时|时|hrs?|h))?\s*(?:(\d+)\s*(?:分钟|分|mins?|m))?\s*(?:(\d+)\s*(?:秒钟|秒|secs?|s))?",
        s,
        re.IGNORECASE,
    )
    if m_units and any(g is not None for g in m_units.groups()):
        days = int(m_units.group(1) or 0)
        hours = int(m_units.group(2) or 0)
        mins = int(m_units.group(3) or 0)
        secs = int(m_units.group(4) or 0)
        total_sec = days * 86400 + hours * 3600 + mins * 60 + secs
        return 0 if total_sec == 0 else (total_sec + 59) // 60
    if allow_bare_zero and re.fullmatch(r"0(?:\.0+)?", s):
        return 0
    return None


def _coerce_nonneg_minutes(val: Any, *, is_seconds: bool = False) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num < 0:
        return None
    if is_seconds:
        sec = int(round(num))
        return 0 if sec == 0 else (sec + 59) // 60
    return int(round(num))


def parse_cloud_quota_from_text(text: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse pass status and remaining playtime into the unified ``cloud_quota`` schema."""
    quota = default_cloud_quota(supported=True)
    extra_dict = extra if isinstance(extra, dict) else {}
    parts: list[str] = []
    if isinstance(text, str) and text.strip():
        parts.append(text)
    extra_text = extra_dict.get("extra_text")
    if isinstance(extra_text, str) and extra_text.strip():
        parts.append(extra_text)
    raw_combined = "\n".join(parts)
    norm_lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in raw_combined.splitlines()]
    combined = "\n".join(ln for ln in norm_lines if ln)

    snippets: list[str] = []
    has_pass: bool | None = None
    pass_name = ""
    pass_days_left: int | None = None
    pass_expire_text = ""

    # 1. Active pass detection
    m_days = _PASS_DAYS_RE.search(combined)
    if m_days:
        has_pass = True
        pass_name = m_days.group(1)
        pass_days_left = int(m_days.group(2))
        pass_expire_text = f"剩余{pass_days_left}天"
        snippets.append(m_days.group(0).replace("\n", " ").strip())

    if has_pass is None:
        for m_exp in list(_PASS_EXPIRE_DATE_RE.finditer(combined)) + list(_PASS_DATE_EXPIRE_RE.finditer(combined)):
            try:
                exp_date = date(int(m_exp.group(2)), int(m_exp.group(3)), int(m_exp.group(4)))
            except ValueError:
                continue
            delta = (exp_date - datetime.now().date()).days
            pass_name = m_exp.group(1)
            if delta >= 0:
                has_pass = True
                pass_days_left = delta
                pass_expire_text = f"有效期至{exp_date.isoformat()}"
            else:
                has_pass = False
                pass_days_left = 0
                pass_expire_text = f"已过期({exp_date.isoformat()})"
            snippets.append(m_exp.group(0).replace("\n", " ").strip())
            break

    if has_pass is None:
        for m_bd in _PASS_BARE_DAYS_RE.finditer(combined):
            prefix = combined[max(0, m_bd.start() - 10):m_bd.start()]
            suffix = combined[m_bd.end():min(len(combined), m_bd.end() + 10)]
            if _PROMO_PREFIX_RE.search(prefix) or _PROMO_PRICE_SUFFIX_RE.search(suffix):
                continue
            has_pass = True
            pass_name = m_bd.group(1)
            pass_days_left = int(m_bd.group(2))
            pass_expire_text = f"剩余{pass_days_left}天"
            snippets.append(m_bd.group(0).replace("\n", " ").strip())
            break

    if has_pass is None:
        for m_act in _PASS_ACTIVE_WORD_RE.finditer(combined):
            prefix = combined[max(0, m_act.start() - 10):m_act.start()]
            if _PROMO_PREFIX_RE.search(prefix):
                continue
            has_pass = True
            pass_name = m_act.group(1)
            pass_expire_text = m_act.group(2)
            snippets.append(m_act.group(0).replace("\n", " ").strip())
            break

    if has_pass is None:
        m_act_b = _PASS_ACTIVE_BEFORE_RE.search(combined)
        if m_act_b:
            has_pass = True
            pass_name = m_act_b.group(2)
            pass_expire_text = "生效中"
            snippets.append(m_act_b.group(0).replace("\n", " ").strip())

    # 2. Inactive / no-pass detection
    if has_pass is None:
        m_inact = _PASS_INACTIVE_AFTER_RE.search(combined)
        if m_inact:
            has_pass = False
            pass_name = m_inact.group(1)
            status_word = m_inact.group(2)
            pass_expire_text = "已过期" if status_word in ("已过期", "已到期") else "未开通"
            snippets.append(m_inact.group(0).replace("\n", " ").strip())
        else:
            m_inact_b = _PASS_INACTIVE_BEFORE_RE.search(combined)
            if m_inact_b:
                has_pass = False
                pass_name = m_inact_b.group(2)
                pass_expire_text = "未开通"
                snippets.append(m_inact_b.group(0).replace("\n", " ").strip())

    # 3. Playtime parsing
    free_minutes: int | None = None
    paid_minutes: int | None = None
    remaining_minutes: int | None = None

    m_free = _FREE_TIME_RE.search(combined)
    if m_free:
        free_minutes = _parse_duration_to_minutes(m_free.group(1), allow_bare_zero=True)
        if free_minutes is not None:
            snippets.append(m_free.group(0).replace("\n", " ").strip())

    m_paid = _PAID_TIME_RE.search(combined) or _COIN_TIME_RE.search(combined)
    if m_paid:
        paid_minutes = _parse_duration_to_minutes(m_paid.group(1), allow_bare_zero=True)
        if paid_minutes is not None:
            snippets.append(m_paid.group(0).replace("\n", " ").strip())

    m_rem = _REMAIN_TIME_RE.search(combined)
    if m_rem:
        remaining_minutes = _parse_duration_to_minutes(m_rem.group(1), allow_bare_zero=True)
        if remaining_minutes is not None:
            snippets.append(m_rem.group(0).replace("\n", " ").strip())

    # 4. Merge structured extra probe values
    if isinstance(extra_dict.get("has_pass"), bool) and has_pass is None:
        has_pass = extra_dict["has_pass"]
        if not pass_name:
            pass_name = str(extra_dict.get("pass_name") or ("畅玩卡" if has_pass else ""))
    if pass_days_left is None and extra_dict.get("pass_days_left") is not None and not isinstance(extra_dict.get("pass_days_left"), bool):
        try:
            d_val = int(extra_dict["pass_days_left"])
            if d_val >= 0:
                pass_days_left = d_val
                if not pass_expire_text:
                    pass_expire_text = f"剩余{d_val}天"
                if has_pass is None and d_val > 0:
                    has_pass = True
                    if not pass_name:
                        pass_name = str(extra_dict.get("pass_name") or "畅玩卡")
        except (TypeError, ValueError):
            pass
    if not pass_expire_text and isinstance(extra_dict.get("pass_expire_text"), str):
        pass_expire_text = extra_dict["pass_expire_text"].strip()

    if free_minutes is None:
        free_minutes = _coerce_nonneg_minutes(extra_dict.get("free_minutes"))
    if free_minutes is None:
        free_minutes = _coerce_nonneg_minutes(extra_dict.get("free_seconds"), is_seconds=True)
    if paid_minutes is None:
        paid_minutes = _coerce_nonneg_minutes(extra_dict.get("paid_minutes"))
    if paid_minutes is None:
        paid_minutes = _coerce_nonneg_minutes(extra_dict.get("paid_seconds"), is_seconds=True)
    if remaining_minutes is None:
        remaining_minutes = _coerce_nonneg_minutes(extra_dict.get("remaining_minutes"))
    if remaining_minutes is None:
        remaining_minutes = _coerce_nonneg_minutes(extra_dict.get("remaining_seconds"), is_seconds=True)

    if free_minutes is not None or paid_minutes is not None:
        part_sum = (free_minutes or 0) + (paid_minutes or 0)
        if remaining_minutes is None:
            remaining_minutes = part_sum
        else:
            remaining_minutes = max(remaining_minutes, part_sum)

    # 5. Explicit zero-duration prompts
    explicit_prompt_hit = ""
    for marker in _EXPLICIT_ZERO_DURATION_MARKERS:
        if marker in combined:
            explicit_prompt_hit = marker
            break
    if not explicit_prompt_hit and extra_dict.get("zero_duration_prompt"):
        explicit_prompt_hit = str(extra_dict.get("zero_duration_prompt"))

    free_exhausted_hit = ""
    for marker in _FREE_EXHAUSTED_MARKERS:
        if marker in combined:
            free_exhausted_hit = marker
            break

    if explicit_prompt_hit:
        snippets.append(explicit_prompt_hit)
    elif free_exhausted_hit:
        snippets.append(free_exhausted_hit)

    # 6. Compute checked, exhausted (zero-false-positive), and can_play
    checked = any(
        (
            has_pass is not None,
            remaining_minutes is not None,
            free_minutes is not None,
            paid_minutes is not None,
            bool(explicit_prompt_hit),
            bool(free_exhausted_hit),
        )
    )

    exhausted = False
    if checked and has_pass is not True:
        if explicit_prompt_hit:
            exhausted = True
            if remaining_minutes is None:
                remaining_minutes = 0
        elif free_exhausted_hit and (remaining_minutes is None or remaining_minutes == 0):
            exhausted = True
            if remaining_minutes is None:
                remaining_minutes = 0
        elif has_pass is False and remaining_minutes == 0:
            exhausted = True

    can_play: bool | None = None
    if exhausted:
        can_play = False
    elif has_pass is True or (remaining_minutes is not None and remaining_minutes > 0):
        can_play = True

    remaining_text = _format_minutes_cn(remaining_minutes) if remaining_minutes is not None else ""
    dedup_snippets: list[str] = []
    for sn in snippets:
        if sn and sn not in dedup_snippets:
            dedup_snippets.append(sn)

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
            "raw_summary": " | ".join(dedup_snippets)[:240],
        }
    )
    return quota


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
        self.passport_store = WanmeiPassportSessionStore()

        self._lock = threading.Lock()
        self.state: str = "stopped"
        self.detail: str = ""
        self.url: str = ""
        self.uid: str = ""
        self.queue_info: dict[str, Any] | None = None
        self.maintenance_info: dict[str, Any] | None = None
        self.cloud_quota: dict[str, Any] = default_cloud_quota()
        self.last_checked_at: float = 0.0
        self._last_login_stage: str = "idle"
        self._last_login_error: str = ""
        self._last_phone: str = ""
        self._last_dom: dict[str, Any] = {}
        self._last_auth: dict[str, Any] = {}
        self._ingame_metrics_logged: bool = False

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
                "cloud_quota": dict(self.cloud_quota),
                "last_checked_at": self.last_checked_at,
                "login_stage": self._last_login_stage,
                "login_error": self._last_login_error,
            }

    @staticmethod
    def _login_result(
        ok: bool,
        logged_in: bool,
        stage: str,
        message: str,
        **extra: Any,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": bool(ok),
            "logged_in": bool(logged_in),
            "stage": stage,
            "message": message,
        }
        result.update(extra)
        return result

    def _login_stopped(self, stage: str = "browser_not_running", message: str = "无头浏览器未启动") -> dict[str, Any]:
        return self._login_result(
            False,
            False,
            stage,
            message,
            connected=False,
            state="stopped",
            captcha_required=False,
            captcha={"active": False, "box": None, "hint": ""},
            sms_countdown=0,
            error_message="",
            login_dialog_visible=False,
            has_token=False,
            uid=self.uid,
        )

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
            http_status = 0
            http_url = ""
            http_recent = True
            if isinstance(http_err, tuple) and len(http_err) >= 2:
                try:
                    http_status = int(http_err[0] or 0)
                except (TypeError, ValueError):
                    http_status = 0
                http_url = str(http_err[1] or "")
                if len(http_err) >= 3 and isinstance(http_err[2], (int, float)):
                    http_recent = (time.monotonic() - float(http_err[2])) <= 60.0
            elif isinstance(http_err, dict):
                try:
                    http_status = int(http_err.get("status", 0) or 0)
                except (TypeError, ValueError):
                    http_status = 0
                http_url = str(http_err.get("url", "") or "")

            if http_recent and http_status in (502, 503, 504):
                matched_detail = f"HTTP {http_status} ({http_url})"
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
            const homeLayer = document.querySelector('.home-layer');
            const loadingLayer = document.querySelector('.loading-layer');
            const startGameBtn = afterPanel ? afterPanel.querySelector('a[class*="start-game"]') : null;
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
            const welinkEl = document.querySelector('#gameVideo #WelinkGameVideo') || document.querySelector('#game-video #WelinkGameVideo');
            const phoneInp = document.getElementById('login-phone-input');
            const codeBtn = document.getElementById('phone-code-btn');
            const codeBtnText = codeBtn ? String(codeBtn.textContent || '').trim() : '';
            let smsCountdown = 0;
            const mCd = codeBtnText.match(/(\\d+)\\s*s/);
            if (mCd) smsCountdown = parseInt(mCd[1], 10) || 0;
            const wm = window.wmpoplogin || null;
            const hasSecCode = !!(wm && wm.secCode && wm.appId);
            const testerBox = document.querySelector('#verify-bar .tester-box');
            let verifyBarState = 'missing';
            if (testerBox) {
                const cls = String(testerBox.className || '');
                if (cls.includes('done')) verifyBarState = 'done';
                else if (cls.includes('fail')) verifyBarState = 'fail';
                else if (cls.includes('testing')) verifyBarState = 'testing';
                else if (cls.includes('prepared')) verifyBarState = 'prepared';
                else if (cls.includes('loading')) verifyBarState = 'loading';
                else verifyBarState = 'present';
            }
            const hasShowLogon = document.cookie.includes('showLogon=');
            const clauseAgreed = !!document.querySelector('.contract-privacy.active');
            const remindPop = document.querySelector('.remind-popup');
            const textPrompt = document.getElementById('text-prompt');
            const remindVisible = isVis(remindPop);
            const remindScroll = remindPop ? remindPop.querySelector('.scroll-panel') : null;
            const remindText = remindVisible ? String((remindScroll ? remindScroll.innerText : remindPop.innerText) || '').trim().slice(0, 240) : '';
            const textPromptVisible = isVis(textPrompt);
            const textPromptText = textPromptVisible ? String(textPrompt.innerText || '').trim().slice(0, 240) : '';
            const promptText = remindText || textPromptText;
            let welinkVideo = { present: false };
            if (welinkEl) {
                const wr = welinkEl.getBoundingClientRect();
                welinkVideo = {
                    present: true,
                    tag: String(welinkEl.tagName || '').toLowerCase(),
                    visible: isVis(welinkEl),
                    left: Math.round(wr.left || 0),
                    top: Math.round(wr.top || 0),
                    width: Math.round(wr.width || 0),
                    height: Math.round(wr.height || 0),
                    ready_state: typeof welinkEl.readyState === 'number' ? welinkEl.readyState : -1,
                    video_width: typeof welinkEl.videoWidth === 'number' && welinkEl.videoWidth > 0 ? welinkEl.videoWidth : (welinkEl.width || 0),
                    video_height: typeof welinkEl.videoHeight === 'number' && welinkEl.videoHeight > 0 ? welinkEl.videoHeight : (welinkEl.height || 0),
                    has_src_object: !!welinkEl.srcObject,
                };
            }
            const scr = window.screen || {};
            const screenMetrics = {
                width: Math.round(Number(scr.width || 0)),
                height: Math.round(Number(scr.height || 0)),
                avail_width: Math.round(Number(scr.availWidth || 0)),
                avail_height: Math.round(Number(scr.availHeight || 0)),
            };
            const viewportMetrics = {
                width: Math.round(Number(window.innerWidth || 0)),
                height: Math.round(Number(window.innerHeight || 0)),
            };
            const quotaExtra = { extra_text: '' };
            try {
                const qSnippets = [];
                const seenQ = new Set();
                const qNodes = Array.from(document.querySelectorAll(
                    '[class*="time"], [class*="quota"], [class*="card"], [class*="vip"], [class*="pass"], [class*="duration"], [class*="coin"]'
                )).slice(0, 80);
                for (const node of qNodes) {
                    if (!isVis(node)) continue;
                    for (const attr of ['title', 'aria-label']) {
                        const av = (node.getAttribute && node.getAttribute(attr)) || '';
                        const clean = String(av).replace(/\\s+/g, ' ').trim();
                        if (clean && clean.length <= 120 && !seenQ.has(clean)) {
                            seenQ.add(clean);
                            qSnippets.push(clean);
                        }
                    }
                }
                quotaExtra.extra_text = qSnippets.join('\\n');
                const storages = [];
                try { if (window.localStorage) storages.push(window.localStorage); } catch (e) {}
                try { if (window.sessionStorage) storages.push(window.sessionStorage); } catch (e) {}
                const scanObj = (obj, depth) => {
                    if (!obj || typeof obj !== 'object' || depth > 3) return;
                    for (const k of Object.keys(obj)) {
                        const v = obj[k];
                        const lk = String(k).toLowerCase();
                        if (typeof v === 'boolean') {
                            if (lk === 'haspass' || lk === 'has_pass' || lk === 'isunlimited' || lk === 'passactive') quotaExtra.has_pass = v;
                        } else if (typeof v === 'number' && Number.isFinite(v) && v >= 0) {
                            if (lk === 'freeminutes' || lk === 'free_minutes') quotaExtra.free_minutes = v;
                            else if (lk === 'paidminutes' || lk === 'paid_minutes') quotaExtra.paid_minutes = v;
                            else if (lk === 'remainminutes' || lk === 'remaining_minutes') quotaExtra.remaining_minutes = v;
                            else if (lk === 'freeseconds' || lk === 'free_seconds') quotaExtra.free_seconds = v;
                            else if (lk === 'paidseconds' || lk === 'paid_seconds') quotaExtra.paid_seconds = v;
                            else if (lk === 'remainseconds' || lk === 'remaining_seconds') quotaExtra.remaining_seconds = v;
                            else if (lk === 'passdaysleft' || lk === 'pass_days_left' || lk === 'carddaysleft') quotaExtra.pass_days_left = v;
                        } else if (v && typeof v === 'object' && !Array.isArray(v)) {
                            scanObj(v, depth + 1);
                        }
                    }
                };
                for (const st of storages) {
                    try {
                        const len = Math.min(st.length || 0, 60);
                        for (let i = 0; i < len; i += 1) {
                            const sk = st.key(i);
                            if (!sk) continue;
                            const lsk = String(sk).toLowerCase();
                            if (!/(quota|time|duration|pass|card|vip|cloud|user|account|wanmei|nte|yh)/.test(lsk)) continue;
                            const raw = st.getItem(sk);
                            if (!raw || raw.length > 32768 || raw[0] !== '{') continue;
                            try { scanObj(JSON.parse(raw), 0); } catch (e) {}
                        }
                    } catch (e) {}
                }
            } catch (e) {}
            return {
                login_after_visible: isVis(afterPanel),
                login_before_visible: isVis(beforePanel),
                pop_login_visible: isVis(popLogin),
                ready_state: String(document.readyState || ''),
                wmpoplogin_ready: !!(wm),
                phone_value: phoneInp ? String(phoneInp.value || '').trim() : '',
                uid: uid && uid !== '--' ? uid : '',
                has_show_logon: hasShowLogon,
                has_sec_code: hasSecCode,
                verify_bar_state: verifyBarState,
                clause_agreed: clauseAgreed,
                sms_countdown: smsCountdown,
                code_btn_text: codeBtnText,
                prompt_text: promptText,
                remind_popup_visible: remindVisible,
                remind_popup_text: remindText,
                text_prompt_visible: textPromptVisible,
                text_prompt_text: textPromptText,
                quota_extra: quotaExtra,
                home_layer_visible: homeLayer ? isVis(homeLayer) : null,
                loading_layer_visible: isVis(loadingLayer),
                start_game_btn_visible: startGameBtn ? isVis(startGameBtn) : false,
                queue_popup_present: !!queuePop,
                first_login_visible: isVis(firstLogin),
                node_popup_visible: isVis(nodePop),
                consume_popup_visible: isVis(consumePop),
                enter_popup_visible: isVis(enterPop),
                game_loading_visible: isVis(gameLoading),
                game_container_visible: isVis(gameContainer),
                screen: screenMetrics,
                viewport: viewportMetrics,
                welink_video: welinkVideo,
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
        has_stream = bool(cap.has_live_webrtc_video())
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
        if dialog_msg and "已发送" not in dialog_msg:
            if not (dom.get("has_sec_code") and "滑块" in dialog_msg):
                self._last_login_error = dialog_msg

        raw_text = "\n".join(frame_texts)
        return {
            "connected": True,
            "url": url,
            "has_stream": has_stream,
            "auth": auth,
            "dom": dom,
            "dialog_msg": dialog_msg,
            "main_text": _normalize_text(main_text),
            "raw_text": raw_text,
            "combined_text": _normalize_text(raw_text),
        }

    def _update_cloud_quota(
        self,
        text: str,
        *,
        extra: dict[str, Any] | None = None,
        logged_in: bool,
        in_game: bool = False,
    ) -> dict[str, Any]:
        if not logged_in:
            q = default_cloud_quota()
            with self._lock:
                self.cloud_quota = q
            return dict(q)
        parsed = parse_cloud_quota_from_text(text, extra=extra)
        with self._lock:
            if parsed.get("checked"):
                self.cloud_quota = parsed
            elif not in_game and not self.cloud_quota.get("checked"):
                self.cloud_quota = parsed
            return dict(self.cloud_quota)

    def inspect_state(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            with self._lock:
                self.state = "stopped"
                self.detail = "浏览器未启动"
                self.queue_info = None
                self.cloud_quota = default_cloud_quota()
                self.last_checked_at = time.time()
                self._ingame_metrics_logged = False
            return self.get_status()

        snap = self._collect_page_snapshot()
        url = snap.get("url", "")
        text = snap.get("combined_text", "")
        raw_text = snap.get("raw_text", "") or text
        has_stream = bool(snap.get("has_stream"))
        auth = snap.get("auth") or {}
        dom = snap.get("dom") or {}
        prompt_text = str(dom.get("prompt_text") or "").strip()
        dialog_msg = str(snap.get("dialog_msg") or "").strip()
        quota_source_text = "\n".join(p for p in (raw_text, prompt_text, dialog_msg) if p)
        quota_extra = dom.get("quota_extra") if isinstance(dom.get("quota_extra"), dict) else None

        uid = str(dom.get("uid") or "")
        with self._lock:
            self._last_dom = dict(dom) if isinstance(dom, dict) else {}
            self._last_auth = dict(auth) if isinstance(auth, dict) else {}
            if uid:
                self.uid = uid

        # 1. Maintenance check (unless already streaming live game)
        if not has_stream:
            maint = self._match_maintenance_text(text)
            if maint:
                self._ingame_metrics_logged = False
                self.check_web_maintenance(confirm=False)
                return self.get_status()

        # 2. Live WebRTC game stream active
        if has_stream:
            self._update_cloud_quota(quota_source_text, extra=quota_extra, logged_in=True, in_game=True)
            with self._lock:
                entered_in_game = self.state != "in_game"
                self.state = "in_game"
                self.url = url
                self.detail = "已进入《异环云游戏》实时画面"
                self.queue_info = None
                self.last_checked_at = time.time()
            if entered_in_game or not self._ingame_metrics_logged:
                self._log_ingame_display_metrics(cap, dom)
                self._ingame_metrics_logged = True
                try:
                    cap.focus_game_surface()
                except Exception as exc:
                    logger.debug("focus_game_surface on in_game transition failed: %s", exc)
            return self.get_status()

        self._ingame_metrics_logged = False

        # 3. Queue state
        q_info = _extract_queue_info(text, dom.get("queue"))
        if q_info is not None:
            self._update_cloud_quota(quota_source_text, extra=quota_extra, logged_in=True, in_game=False)
            with self._lock:
                self.state = "in_queue"
                self.url = url
                self.detail = q_info["excerpt"][:120] or "云游戏排队中"
                self.queue_info = q_info
                self.last_checked_at = time.time()
            return self.get_status()

        # 3.5 Guard against mid-navigation / reloading empty DOM causing false-positive logged_in
        if not dom and not text:
            with self._lock:
                self.state = "loading"
                self.url = url
                self.detail = "《异环云游戏》页面加载中"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        # 4. Strict login state check (never report logged_in while #pop-login is open)
        pop_login_visible = bool(dom.get("pop_login_visible"))
        login_before_visible = bool(dom.get("login_before_visible"))
        is_logged_in_dom = bool(
            (
                dom.get("login_after_visible")
                or dom.get("has_show_logon")
                or dom.get("game_loading_visible")
                or dom.get("game_container_visible")
            )
            and not pop_login_visible
        )

        if (dom.get("game_loading_visible") or dom.get("game_container_visible")) and not pop_login_visible:
            self._update_cloud_quota(quota_source_text, extra=quota_extra, logged_in=True, in_game=False)
            with self._lock:
                self.state = "logged_in_lobby"
                self.url = url
                self.detail = "游戏启动中，正在等待《异环》云游戏画面加载"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        if pop_login_visible or (login_before_visible and not is_logged_in_dom):
            self._update_cloud_quota("", logged_in=False)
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
            self._update_cloud_quota("", logged_in=False)
            with self._lock:
                self.state = "need_login"
                self.url = url
                self.detail = "需要完成完美世界通行证登录（手机号 + 人机验证 + 短信验证码）"
                self.queue_info = None
                self.last_checked_at = time.time()
            return self.get_status()

        if is_logged_in_dom or lobby_hit or bool(auth.get("has_token")):
            self._update_cloud_quota(quota_source_text, extra=quota_extra, logged_in=True, in_game=False)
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

    def _persist_wanmei_session_cookies(self, *, ttl_days: int = 30) -> dict[str, Any]:
        """Promote non-persistent Wanmei session cookies so they survive Chromium restarts."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"ok": False, "promoted": 0, "names": []}
        fn = getattr(cap, "promote_session_cookies", None)
        if not callable(fn):
            return {"ok": True, "promoted": 0, "names": []}
        try:
            res = fn(domains=("wanmei.com",), ttl_days=ttl_days)
            return res if isinstance(res, dict) else {"ok": False, "promoted": 0, "names": []}
        except Exception as exc:
            logger.debug("Promoting Wanmei session cookies failed: %s", exc)
            return {"ok": False, "promoted": 0, "names": []}

    def _is_settled_logged_in(self, st: dict[str, Any], dom: dict[str, Any] | None = None) -> bool:
        """Return True only when the page has genuinely settled into an authenticated Wanmei state."""
        if not st.get("logged_in"):
            return False
        state = st.get("state")
        if state in ("in_game", "in_queue"):
            return True
        if st.get("login_dialog_visible"):
            return False
        d = dom if isinstance(dom, dict) else self._last_dom
        if not d:
            return False
        if d.get("pop_login_visible"):
            return False
        if d.get("login_after_visible") or d.get("game_loading_visible") or d.get("game_container_visible"):
            return True
        if d.get("has_show_logon") and not d.get("login_before_visible"):
            return True
        return False

    def wait_for_auth_hydration(
        self,
        *,
        timeout: float = 5.0,
        poll_interval: float = 0.25,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Wait briefly for ``yh.wanmei.com/cloud/`` SPA & cookie auth hydration before declaring ``need_login``.

        In raw HTML, ``.login-before-panel`` is visible by default while ``.login-after-panel``
        starts with ``.hide`` until ``wmpoplogin0.0.2.js`` + ``index-min.js`` run after
        ``domcontentloaded`` and toggle visibility based on ``showLogon``. Polling immediately
        (e.g. 33ms after navigation) risks a false ``need_login`` before JS/cookies settle.
        """
        cap = self._capture()
        if cap is None or not cap.connected():
            return self.inspect_state()

        start_mono = time.monotonic()
        max_wait = max(0.0, float(timeout))
        deadline = start_mono + max_wait
        step = max(0.05, min(0.5, float(poll_interval)))
        nav_at = float(getattr(cap, "_last_navigated_at", 0.0) or 0.0)
        anchor_mono = nav_at if (nav_at > 0.0 and (start_mono - nav_at) < max_wait) else start_mono
        min_need_login_grace = min(max_wait, 2.0)

        consecutive_need_login = 0
        lobby_hydration_deadline: float | None = None
        st = self.inspect_state()

        while True:
            if stop_event is not None and stop_event.is_set():
                return st
            state = st.get("state")
            dom = dict(self._last_dom)

            if state in ("in_game", "in_queue", "maintenance", "stopped"):
                return st

            if state == "logged_in_lobby":
                if (
                    dom.get("login_after_visible")
                    or dom.get("game_loading_visible")
                    or dom.get("game_container_visible")
                    or not dom.get("login_before_visible")
                ):
                    return st
                # Logged in via cookie (has_show_logon), wait briefly for .login-after-panel hydration
                now = time.monotonic()
                if lobby_hydration_deadline is None:
                    lobby_hydration_deadline = min(deadline, now + 1.5)
                if now >= lobby_hydration_deadline:
                    return st
            elif state == "need_login":
                consecutive_need_login += 1
                now = time.monotonic()
                elapsed = now - anchor_mono
                pop_open = bool(dom.get("pop_login_visible"))
                ready_state = str(dom.get("ready_state") or "")
                wm_ready = bool(dom.get("wmpoplogin_ready"))
                has_readiness_info = "ready_state" in dom
                page_settled = pop_open or (not has_readiness_info) or (ready_state == "complete" and wm_ready)
                if elapsed >= min_need_login_grace and consecutive_need_login >= 2 and page_settled:
                    return st
            else:
                consecutive_need_login = 0

            if time.monotonic() >= deadline:
                return st
            time.sleep(min(step, max(0.01, deadline - time.monotonic())))
            st = self.inspect_state()

    # ── UI button click & popup helpers ──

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

    @staticmethod
    def _is_wanmei_game_launching(dom: dict[str, Any] | None) -> bool:
        """Return True once Wanmei has hidden ``.home-layer`` and entered ``.game-container`` / ``.game-loading-layer``."""
        if not isinstance(dom, dict) or not dom:
            return False
        if dom.get("game_loading_visible") or dom.get("game_container_visible"):
            return True
        if dom.get("home_layer_visible") is False:
            return True
        return False

    @classmethod
    def _is_wanmei_game_starting(cls, dom: dict[str, Any] | None) -> bool:
        """Return True while Wanmei's start/loading/queue/game-container flow is already active.

        Re-clicking ``.start-game-btn`` while any of these indicators is active invokes ``Yn()``
        step 0 (``qn && qn.exitGame && qn.exitGame()``), killing the in-progress cloud session.
        """
        if not isinstance(dom, dict) or not dom:
            return False
        if cls._is_wanmei_game_launching(dom):
            return True
        if dom.get("loading_layer_visible"):
            return True
        if dom.get("queue_popup_present"):
            return True
        return False

    @staticmethod
    def _recent_browser_errors(cap: Any, limit: int = 4) -> list[str]:
        getter = getattr(cap, "get_recent_console_errors", None)
        if callable(getter):
            try:
                errs = getter(limit=limit)
                if isinstance(errs, list):
                    return [str(e) for e in errs if e]
            except Exception:
                pass
        return []

    def _handle_wanmei_popups_detail(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return {"handled": False, "action": "", "message": ""}

        script = """() => {
            const isVis = (el) => {
                if (!el) return false;
                if (el.classList && el.classList.contains('hide')) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 10 && r.height > 10;
            };
            const firstLogin = document.querySelector('.first-login-panel');
            if (isVis(firstLogin)) {
                firstLogin.click();
                return { action: 'dismiss_first_login', message: '' };
            }
            const enterPop = document.querySelector('.enter-game-popup');
            if (isVis(enterPop)) {
                const btn = enterPop.querySelector('.btn.confirm');
                if (btn) { btn.click(); return { action: 'confirm_enter_popup', message: '' }; }
            }
            const nodePop = document.querySelector('.nodelist-popup');
            if (isVis(nodePop)) {
                const item =
                    nodePop.querySelector('.scroll-panel .item-panel.speed-0') ||
                    nodePop.querySelector('.scroll-panel .item-panel.speed-1') ||
                    nodePop.querySelector('.scroll-panel .item-panel.speed-2') ||
                    nodePop.querySelector('.scroll-panel .item-panel');
                if (item) {
                    item.click();
                    const confirmBtn = nodePop.querySelector('.btn.confirm');
                    if (confirmBtn) confirmBtn.click();
                    return { action: 'select_node_and_confirm', message: '' };
                }
            }
            const consumePop = document.querySelector('.consume-duration-popup');
            if (isVis(consumePop)) {
                const btn = consumePop.querySelector('.btn.confirm, [data-btn="confirm"]');
                if (btn) { btn.click(); return { action: 'confirm_consume_duration', message: '' }; }
            }
            const remindPop = document.querySelector('.remind-popup');
            if (isVis(remindPop)) {
                const scroll = remindPop.querySelector('.scroll-panel');
                const msg = String((scroll ? scroll.innerText : remindPop.innerText) || '').replace(/\\s+/g, ' ').trim();
                const btn = remindPop.querySelector('.btn.confirm, [data-popup="close"]');
                if (btn) {
                    btn.click();
                    return { action: 'dismiss_remind_popup', message: msg };
                }
                return { action: 'remind_popup_open', message: msg };
            }
            return { action: '', message: '' };
        }"""
        try:
            raw = cap.evaluate_js(script)
            action = ""
            message = ""
            if isinstance(raw, dict):
                action = str(raw.get("action") or "").strip()
                message = str(raw.get("message") or "").strip()
            elif isinstance(raw, str):
                action = raw.strip()
            if action:
                if action in ("dismiss_remind_popup", "remind_popup_open"):
                    logger.warning("Wanmei cloud remind popup (%s): %s", action, message or "(empty)")
                else:
                    logger.info("Handled Wanmei cloud popup: %s", action)
                return {"handled": True, "action": action, "message": message}
        except Exception:
            pass

        snap = self._collect_page_snapshot()
        text = snap.get("combined_text", "")
        matched_err = next((m for m in CONNECTION_ERROR_MARKERS if m in text), "")
        if matched_err:
            res = self._click_text_button(["重试连接", "重新连接", "确定", "知道了"])
            if res.get("clicked"):
                logger.warning("Handled Wanmei cloud connection error (%s) via button %s", matched_err, res.get("label"))
                return {"handled": True, "action": "dismiss_connection_error", "message": matched_err}
        return {"handled": False, "action": "", "message": ""}

    def _handle_wanmei_popups(self) -> bool:
        return bool(self._handle_wanmei_popups_detail().get("handled"))

    def _log_ingame_display_metrics(
        self,
        cap: Any,
        dom: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Log screen, viewport, and #WelinkGameVideo geometry on entering in_game.

        Emits a WARNING if the video element is significantly letterboxed or pillarboxed
        relative to the browser viewport (e.g. headless 800x600 screen causing 4:3 pillarbox).
        """
        metrics: dict[str, Any] = {}
        d = dom if isinstance(dom, dict) else {}
        if isinstance(d.get("screen"), dict) and isinstance(d.get("viewport"), dict):
            scr = d["screen"]
            vp = d["viewport"]
            wv = d.get("welink_video") if isinstance(d.get("welink_video"), dict) else {}
            metrics = {
                "screen_width": int(scr.get("width") or 0),
                "screen_height": int(scr.get("height") or 0),
                "avail_width": int(scr.get("avail_width") or 0),
                "avail_height": int(scr.get("avail_height") or 0),
                "inner_width": int(vp.get("width") or 0),
                "inner_height": int(vp.get("height") or 0),
                "video": dict(wv),
            }
        elif cap is not None and cap.connected():
            probe_script = """() => {
                const scr = window.screen || {};
                const el =
                    document.querySelector('#gameVideo #WelinkGameVideo') ||
                    document.querySelector('#game-video #WelinkGameVideo') ||
                    document.getElementById('WelinkGameVideo') ||
                    document.querySelector('#gameVideo video, #gameVideo canvas, #game-video video, #game-video canvas');
                let video = { present: false };
                if (el) {
                    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : {};
                    video = {
                        present: true,
                        tag: String(el.tagName || '').toLowerCase(),
                        left: Math.round(Number(r.left || 0)),
                        top: Math.round(Number(r.top || 0)),
                        width: Math.round(Number(r.width || 0)),
                        height: Math.round(Number(r.height || 0)),
                        video_width: Math.round(Number(typeof el.videoWidth === 'number' && el.videoWidth > 0 ? el.videoWidth : (el.width || 0))),
                        video_height: Math.round(Number(typeof el.videoHeight === 'number' && el.videoHeight > 0 ? el.videoHeight : (el.height || 0))),
                    };
                }
                return {
                    screen_width: Math.round(Number(scr.width || 0)),
                    screen_height: Math.round(Number(scr.height || 0)),
                    avail_width: Math.round(Number(scr.availWidth || 0)),
                    avail_height: Math.round(Number(scr.availHeight || 0)),
                    inner_width: Math.round(Number(window.innerWidth || 0)),
                    inner_height: Math.round(Number(window.innerHeight || 0)),
                    video,
                };
            }"""
            try:
                res = cap.evaluate_js(probe_script)
                if isinstance(res, dict):
                    metrics = res
            except Exception as exc:
                logger.debug("Probing in_game display metrics failed: %s", exc)

        if not metrics:
            return {}

        sw = int(metrics.get("screen_width") or 0)
        sh = int(metrics.get("screen_height") or 0)
        aw = int(metrics.get("avail_width") or 0)
        ah = int(metrics.get("avail_height") or 0)
        iw = int(metrics.get("inner_width") or 0)
        ih = int(metrics.get("inner_height") or 0)
        vid = metrics.get("video") if isinstance(metrics.get("video"), dict) else {}
        vid_present = bool(vid.get("present"))
        vx = int(vid.get("left") or 0)
        vy = int(vid.get("top") or 0)
        vw = int(vid.get("width") or 0)
        vh = int(vid.get("height") or 0)
        ivw = int(vid.get("video_width") or 0)
        ivh = int(vid.get("video_height") or 0)
        vtag = str(vid.get("tag") or "unknown")

        if vid_present:
            logger.info(
                "Wanmei in_game display metrics: window.screen=%dx%d (avail=%dx%d), "
                "viewport=%dx%d, #WelinkGameVideo(%s) rect=(%d,%d,%dx%d) intrinsic=%dx%d",
                sw,
                sh,
                aw,
                ah,
                iw,
                ih,
                vtag,
                vx,
                vy,
                vw,
                vh,
                ivw,
                ivh,
            )
            if iw > 0 and ih > 0 and vw > 0 and vh > 0:
                w_ratio = vw / iw
                h_ratio = vh / ih
                reasons: list[str] = []
                if w_ratio < 0.95:
                    reasons.append(f"pillarboxed width={vw}/{iw} ({w_ratio:.1%})")
                if h_ratio < 0.95:
                    reasons.append(f"letterboxed height={vh}/{ih} ({h_ratio:.1%})")
                if ivw > 0 and ivh > 0:
                    vp_ar = iw / ih
                    vid_ar = ivw / ivh
                    ar_diff = abs(vid_ar - vp_ar) / vp_ar
                    if ar_diff > 0.05:
                        reasons.append(
                            f"intrinsic aspect mismatch {ivw}x{ivh} ({vid_ar:.3f}) vs viewport {iw}x{ih} ({vp_ar:.3f})"
                        )
                if reasons:
                    logger.warning(
                        "Wanmei #WelinkGameVideo appears letterboxed/pillarboxed relative to viewport: %s "
                        "(window.screen=%dx%d, viewport=%dx%d, rect=(%d,%d,%dx%d), intrinsic=%dx%d)",
                        "; ".join(reasons),
                        sw,
                        sh,
                        iw,
                        ih,
                        vx,
                        vy,
                        vw,
                        vh,
                        ivw,
                        ivh,
                    )
        else:
            logger.info(
                "Wanmei in_game display metrics: window.screen=%dx%d (avail=%dx%d), "
                "viewport=%dx%d, #WelinkGameVideo=not_found",
                sw,
                sh,
                aw,
                ah,
                iw,
                ih,
            )
        return metrics

    # ── Enter game & queue polling ──

    def enter_game(
        self,
        *,
        timeout: float | None = None,
        stop_event: threading.Event | None = None,
        account_tag: str = "default",
        poll_interval: float = 1.5,
        hydration_timeout: float = 5.0,
        on_quota: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            raise RuntimeError("无头浏览器尚未启动")

        def _check_and_report_quota(st_obj: dict[str, Any]) -> None:
            q = st_obj.get("cloud_quota")
            if not isinstance(q, dict):
                with self._lock:
                    q = dict(self.cloud_quota)
            if q.get("checked") and callable(on_quota):
                try:
                    on_quota(dict(q))
                except Exception as cb_err:
                    logger.debug("on_quota callback failed: %s", cb_err)
            if q.get("exhausted") is True:
                raise CloudPlaytimeExhaustedError(CLOUD_NO_PLAYTIME_MESSAGE, cloud_quota=q)

        poll_s = max(0.05, float(poll_interval))
        click_cooldown_s = 6.0 if poll_s >= 0.5 else max(0.15, poll_s * 4.0)
        node_cooldown_s = 8.0 if poll_s >= 0.5 else max(0.2, poll_s * 5.0)
        consume_cooldown_s = 15.0 if poll_s >= 0.5 else max(0.3, poll_s * 8.0)
        error_cooldown_s = 3.0 if poll_s >= 0.5 else max(0.1, poll_s * 2.0)

        cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
        max_wait = float(timeout if timeout is not None else cloud_cfg.get("queue_timeout", 3600))
        deadline = time.monotonic() + max(10.0, max_wait)
        last_start_click = 0.0
        start_cooldown_until = 0.0
        loading_since = time.monotonic()
        cookies_persisted = False
        was_launching_game = False
        starting_logged = False
        starting_since = 0.0
        last_starting_log = 0.0
        consecutive_remind_errors = 0
        last_remind_error = ""
        start_abort_count = 0

        # Wait for post-navigation SPA/cookie hydration before ever declaring need_login
        hydrated_st = self.wait_for_auth_hydration(
            timeout=min(max(0.0, float(hydration_timeout)), max(0.5, max_wait)),
            poll_interval=min(0.25, max(0.05, float(poll_interval))),
            stop_event=stop_event,
        )
        first_iter_st: dict[str, Any] | None = hydrated_st

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "state": self.state, "message": "已取消进入游戏"}

            if first_iter_st is not None:
                st = first_iter_st
                first_iter_st = None
            else:
                st = self.inspect_state()
            state = st.get("state")
            dom = dict(self._last_dom)

            if state == "maintenance":
                info = self.maintenance_info or {}
                raise ServerMaintenanceError(
                    "检测到《异环云游戏》服务器正在维护",
                    detail=str(info.get("detail") or self.detail),
                    screenshot_path=str(info.get("screenshot_path") or ""),
                )

            if state == "need_login":
                # If need_login appears mid-loop (not from initial hydration wait), re-confirm once
                if st is not hydrated_st and time.monotonic() < deadline:
                    time.sleep(min(0.6, max(0.05, float(poll_interval))))
                    st = self.inspect_state()
                    state = st.get("state")
                    dom = dict(self._last_dom)
                if state == "need_login":
                    auth = self._last_auth
                    logger.warning(
                        "Wanmei cloud confirmed need_login: url=%s ready_state=%s wmpoplogin=%s "
                        "has_show_logon=%s login_before=%s login_after=%s pop_login=%s cookie_keys=%s",
                        st.get("url"),
                        dom.get("ready_state"),
                        dom.get("wmpoplogin_ready"),
                        dom.get("has_show_logon"),
                        dom.get("login_before_visible"),
                        dom.get("login_after_visible"),
                        dom.get("pop_login_visible"),
                        auth.get("cookie_keys"),
                    )
                    raise CloudLoginRequiredError("《异环云游戏》登录态不存在或已过期，请先通过 Web 控制台完成手机号登录")

            _check_and_report_quota(st)

            if state == "in_game":
                if not self._ingame_metrics_logged:
                    self._log_ingame_display_metrics(cap, dom)
                    self._ingame_metrics_logged = True
                if not cookies_persisted:
                    self._persist_wanmei_session_cookies()
                    cookies_persisted = True
                self.save_session_snapshot(account_tag=account_tag)
                try:
                    cap.focus_game_surface()
                except Exception as exc:
                    logger.debug("focus_game_surface in enter_game failed: %s", exc)
                return {"ok": True, "state": "in_game", "message": "已成功进入《异环云游戏》"}

            # Fail fast on non-retryable browser/environment compatibility modals
            remind_text = str(dom.get("remind_popup_text") or dom.get("prompt_text") or "").strip()
            if remind_text:
                if any(m in remind_text for m in FATAL_ENVIRONMENT_ERROR_MARKERS):
                    logger.error("Wanmei cloud fatal environment error: %s", remind_text)
                    return {
                        "ok": False,
                        "state": self.state,
                        "message": f"《异环云游戏》浏览器环境不满足要求：{remind_text}",
                    }
                if "登录已失效" in remind_text or "请重新登录" in remind_text:
                    raise CloudLoginRequiredError(f"《异环云游戏》登录态已失效：{remind_text}")

            popup_res = self._handle_wanmei_popups_detail()
            if popup_res.get("handled"):
                action = str(popup_res.get("action") or "")
                pop_msg = str(popup_res.get("message") or "").strip()
                now_mono = time.monotonic()
                if action == "confirm_consume_duration":
                    # After confirming duration consumption, Wanmei calls durationInfo ->
                    # getMediaCodecType() -> POST cloud/game/start -> We()/Le()/startGame().
                    # Do NOT re-click .start-game-btn during this async launch window.
                    last_start_click = now_mono
                    start_cooldown_until = max(start_cooldown_until, now_mono + consume_cooldown_s)
                elif action in ("select_node_and_confirm", "confirm_enter_popup"):
                    last_start_click = now_mono
                    start_cooldown_until = max(start_cooldown_until, now_mono + node_cooldown_s)
                elif action in ("dismiss_remind_popup", "remind_popup_open", "dismiss_connection_error"):
                    consecutive_remind_errors += 1
                    if pop_msg:
                        last_remind_error = pop_msg
                    was_launching_game = False
                    starting_logged = False
                    recent_errs = self._recent_browser_errors(cap)
                    if recent_errs:
                        logger.warning(
                            "Wanmei cloud error popup #%d (%s); recent browser console errors: %s",
                            consecutive_remind_errors,
                            last_remind_error or action,
                            " | ".join(recent_errs),
                        )
                    if consecutive_remind_errors >= 5:
                        err_summary = last_remind_error or "云游戏多次弹窗报错"
                        return {
                            "ok": False,
                            "state": self.state,
                            "message": f"《异环云游戏》启动失败：{err_summary}",
                        }
                    start_cooldown_until = max(start_cooldown_until, now_mono + error_cooldown_s)
                time.sleep(min(1.0, poll_s))
                continue

            if state == "logged_in_lobby":
                if not cookies_persisted:
                    self._persist_wanmei_session_cookies()
                    cookies_persisted = True

                now_mono = time.monotonic()
                is_launching = self._is_wanmei_game_launching(dom)
                if self._is_wanmei_game_starting(dom):
                    if is_launching:
                        was_launching_game = True
                        consecutive_remind_errors = 0
                    if not starting_logged:
                        starting_logged = True
                        starting_since = now_mono
                        last_starting_log = now_mono
                        logger.info(
                            "Wanmei cloud game startup in progress (game_loading=%s, game_container=%s, "
                            "loading_layer=%s, queue_popup_present=%s); waiting for live stream",
                            bool(dom.get("game_loading_visible")),
                            bool(dom.get("game_container_visible")),
                            bool(dom.get("loading_layer_visible")),
                            bool(dom.get("queue_popup_present")),
                        )
                    elif now_mono - last_starting_log >= 15.0:
                        last_starting_log = now_mono
                        recent_errs = self._recent_browser_errors(cap)
                        logger.info(
                            "Still waiting for Wanmei cloud game stream (elapsed=%.0fs, game_loading=%s, "
                            "game_container=%s, welink_video=%s, console_errors=%s)",
                            now_mono - starting_since,
                            bool(dom.get("game_loading_visible")),
                            bool(dom.get("game_container_visible")),
                            dom.get("welink_video"),
                            recent_errs or [],
                        )
                else:
                    starting_logged = False
                    if was_launching_game:
                        was_launching_game = False
                        start_abort_count += 1
                        recent_errs = self._recent_browser_errors(cap)
                        logger.warning(
                            "Wanmei cloud exited startup back to lobby (attempt %d/5, elapsed=%.1fs, "
                            "prompt=%r, console_errors=%s)",
                            start_abort_count,
                            max(0.0, now_mono - starting_since),
                            remind_text,
                            recent_errs or [],
                        )
                        if start_abort_count >= 5:
                            err_detail = (
                                last_remind_error
                                or remind_text
                                or ("; ".join(recent_errs[-2:]) if recent_errs else "云游戏多次启动中断并返回大厅")
                            )
                            return {
                                "ok": False,
                                "state": self.state,
                                "message": f"《异环云游戏》启动异常：{err_detail}",
                            }
                        start_cooldown_until = max(start_cooldown_until, now_mono + error_cooldown_s)

                    if (
                        now_mono >= start_cooldown_until
                        and now_mono - last_start_click >= (4.0 if poll_s >= 0.5 else poll_s)
                        and dom.get("start_game_btn_visible") is not False
                    ):
                        clicked_dom = cap.evaluate_js(
                            """() => {
                                const isVis = (el) => {
                                    if (!el) return false;
                                    if (el.classList && el.classList.contains('hide')) return false;
                                    const st = window.getComputedStyle(el);
                                    if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                                    const r = el.getBoundingClientRect();
                                    return r.width > 10 && r.height > 10;
                                };
                                const home = document.querySelector('.home-layer');
                                if (home && !isVis(home)) return 'skip_busy';
                                if (
                                    isVis(document.querySelector('.game-loading-layer')) ||
                                    isVis(document.querySelector('.game-container')) ||
                                    isVis(document.querySelector('.loading-layer')) ||
                                    document.querySelector('.queue-popup') ||
                                    isVis(document.querySelector('.nodelist-popup')) ||
                                    isVis(document.querySelector('.consume-duration-popup')) ||
                                    isVis(document.querySelector('.enter-game-popup')) ||
                                    isVis(document.querySelector('.remind-popup'))
                                ) {
                                    return 'skip_busy';
                                }
                                const btn = document.querySelector('.login-after-panel .start-game-btn');
                                if (!btn) return 'not_found';
                                if (!isVis(btn)) return 'skip_busy';
                                btn.click();
                                return 'clicked';
                            }"""
                        )
                        if clicked_dom is True or clicked_dom == "clicked":
                            logger.info("Clicked Wanmei cloud .start-game-btn")
                            last_start_click = time.monotonic()
                            start_cooldown_until = max(start_cooldown_until, last_start_click + click_cooldown_s)
                        elif clicked_dom == "skip_busy":
                            logger.debug("Skipped clicking .start-game-btn because Wanmei start flow is busy/hidden")
                        else:
                            clicked = self._click_text_button(["进入游戏", "开始游戏", "立即体验"])
                            if clicked.get("clicked"):
                                logger.info("Clicked cloud game start button: %s", clicked.get("label"))
                                last_start_click = time.monotonic()
                                start_cooldown_until = max(start_cooldown_until, last_start_click + click_cooldown_s)
            elif state == "in_queue":
                was_launching_game = False
                starting_logged = False
                consecutive_remind_errors = 0
                q = self.queue_info or {}
                logger.info(
                    "Waiting in《异环云游戏》queue: rank=%s/%s eta=%s",
                    q.get("position"),
                    q.get("total"),
                    q.get("eta"),
                )
            elif state == "loading":
                if time.monotonic() - loading_since > 25.0:
                    self._click_text_button(["进入游戏", "开始游戏", "重新加载"])
                    loading_since = time.monotonic()

            time.sleep(poll_s)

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
            safe = sanitize_account_tag(account_tag)
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            out = self.sessions_dir / f"{safe}.json"
            out.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            return out
        except Exception as e:
            logger.debug("Saving session snapshot failed: %s", e)
            return None

    def save_cookies_snapshot(
        self,
        cookies: list[dict[str, Any]],
        *,
        account_tag: str = "default",
        ttl_days: int = 30,
    ) -> Path | None:
        """Persist Playwright-format cookie dicts directly to ``configs/cloud_sessions/{tag}.json``."""
        if not isinstance(cookies, list) or not cookies:
            return None
        try:
            persist_exp = time.time() + max(1, int(ttl_days)) * 86400.0
            prepared: list[dict[str, Any]] = []
            for raw_c in cookies:
                if not isinstance(raw_c, dict) or not raw_c.get("name"):
                    continue
                item = dict(raw_c)
                raw_exp = item.get("expires")
                try:
                    exp_val = float(raw_exp) if raw_exp is not None else -1.0
                except (TypeError, ValueError):
                    exp_val = -1.0
                if exp_val <= 0:
                    item["expires"] = persist_exp
                prepared.append(item)
            if not prepared:
                return None
            safe = sanitize_account_tag(account_tag)
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            out = self.sessions_dir / f"{safe}.json"
            payload = {"cookies": prepared, "origins": []}
            out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            return out
        except Exception as e:
            logger.debug("Saving cookies snapshot failed: %s", e)
            return None

    # ── Mode 1: NTEUID-style Direct Wanmei Passport SMS Login (official browser WanmeiCaptcha) ──

    def wanmei_login_prepare(self, session_id: str = "") -> dict[str, Any]:
        """Initialize or refresh a Wanmei Passport login session (areaCodes + capTicket)."""
        try:
            sess = self.passport_store.prepare(session_id=session_id)
        except WanmeiAuthError as exc:
            self._last_login_error = str(exc)
            return self._login_result(False, False, "prepare_failed", str(exc), error_message=str(exc))
        self._last_login_error = ""
        return self._login_result(
            True,
            False,
            "wanmei_prepared",
            "已就绪，请完成官方智能验证并获取短信验证码",
            session_id=sess.session_id,
            app_id=WANMEI_CAP_APP_ID,
            captcha_script_url=WANMEI_CAPTCHA_SCRIPT_URL,
            area_codes=sess.area_codes,
            cap_ticket=sess.cap_ticket,
            sms_countdown=sess.sms_countdown,
        )

    def wanmei_login_send_sms(
        self,
        *,
        session_id: str,
        phone: str,
        cap_ticket: str,
        sec_code: str,
        area_code_id: int = 1,
        app_id: str = "",
    ) -> dict[str, Any]:
        """Send SMS via id.wanmei.com using human-verified WanmeiCaptcha (capTicket + secCode)."""
        sess = self.passport_store.get(session_id)
        if sess is None:
            return self._login_result(
                False,
                False,
                "session_expired",
                "登录会话已过期，请刷新智能验证后重试",
                need_refresh_captcha=True,
            )
        try:
            sess.client.send_sms_code(
                phone=phone,
                cap_ticket=cap_ticket or sess.cap_ticket,
                sec_code=sec_code,
                area_code_id=int(area_code_id or 1),
                app_id=str(app_id or WANMEI_CAP_APP_ID),
            )
        except WanmeiAuthError as exc:
            self._last_login_error = str(exc)
            return self._login_result(
                False,
                False,
                "send_failed",
                str(exc),
                error_message=str(exc),
                need_refresh_captcha=True,
                session_id=sess.session_id,
            )

        sess.last_sms_sent_at = time.time()
        sess.phone_masked = mask_phone(phone)
        self._last_login_error = ""
        self._last_login_stage = "code_sent"
        return self._login_result(
            True,
            False,
            "code_sent",
            "短信验证码已发送，请查收并输入验证码",
            session_id=sess.session_id,
            phone_masked=sess.phone_masked,
            sms_countdown=60,
        )

    def wanmei_login_submit(
        self,
        *,
        session_id: str,
        phone: str,
        sms_code: str,
        cap_ticket: str,
        sec_code: str,
        area_code_id: int = 1,
        app_id: str = "",
        account_tag: str = "default",
        browser_starter: Callable[[str], Any] | None = None,
        timeout: float = 12.0,
    ) -> dict[str, Any]:
        """Complete SMS login on id.wanmei.com, inject cookies into Chromium, and verify cloud lobby."""
        sess = self.passport_store.get(session_id)
        if sess is None:
            return self._login_result(
                False,
                False,
                "session_expired",
                "登录会话已过期，请重新初始化验证",
                need_refresh_captcha=True,
            )
        try:
            auth_res = sess.client.login_by_sms(
                phone=phone,
                sms_code=sms_code,
                cap_ticket=cap_ticket or sess.cap_ticket,
                sec_code=sec_code,
                area_code_id=int(area_code_id or 1),
                app_id=str(app_id or WANMEI_CAP_APP_ID),
            )
        except WanmeiAuthError as exc:
            self._last_login_error = str(exc)
            return self._login_result(
                False,
                False,
                "login_failed",
                str(exc),
                error_message=str(exc),
                need_refresh_captcha=True,
                session_id=sess.session_id,
            )

        cookies = auth_res["cookies"]
        uid = str(auth_res.get("uid") or "")
        if uid:
            with self._lock:
                self.uid = uid

        # Ensure all Wanmei auth cookies have a future expires so Chromium / Native Mode persist them
        persist_exp = time.time() + 30.0 * 86400.0
        persistent_cookies: list[dict[str, Any]] = []
        for raw_c in cookies or []:
            if not isinstance(raw_c, dict):
                continue
            item = dict(raw_c)
            raw_exp = item.get("expires")
            try:
                exp_val = float(raw_exp) if raw_exp is not None else -1.0
            except (TypeError, ValueError):
                exp_val = -1.0
            if exp_val <= 0:
                item["expires"] = persist_exp
            persistent_cookies.append(item)

        # In native transport mode (when no browser is already connected), complete pure-HTTP
        # verification via WanmeiCloudNativeClient without booting Chromium!
        cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
        transport_mode = str(cloud_cfg.get("transport_mode") or "browser").strip().lower()
        cap = self._capture()
        if transport_mode == "native" and (cap is None or not cap.connected()):
            snap_path = self.save_cookies_snapshot(persistent_cookies, account_tag=account_tag)
            self.passport_store.remove(session_id)
            resolved_uid = uid
            cloud_quota: dict[str, Any] | None = None
            native_verified = False
            try:
                from plugins.headless_cloud.native_stream import WanmeiCloudHttpClient

                nc = WanmeiCloudHttpClient(
                    cookies=persistent_cookies,
                    timeout=min(10.0, max(3.0, float(timeout))),
                )
                try:
                    login_data = nc.login()
                    api_uid = str(
                        (login_data.get("userId") if isinstance(login_data, dict) else "")
                        or (login_data.get("uid") if isinstance(login_data, dict) else "")
                        or (login_data.get("wanmeiId") if isinstance(login_data, dict) else "")
                        or nc.uid
                        or nc.one_uid
                        or ""
                    ).strip()
                    if api_uid:
                        resolved_uid = api_uid
                    _, quota = nc.get_user_info()
                    if isinstance(quota, dict):
                        cloud_quota = quota
                    native_verified = True
                finally:
                    nc.close()
            except CloudLoginRequiredError as exc:
                self._last_login_error = str(exc)
                return self._login_result(
                    False,
                    False,
                    "login_unconfirmed",
                    f"完美通行证登录校验失败：{exc}",
                    uid=resolved_uid,
                    cookies_injected=False,
                    snapshot_saved=bool(snap_path),
                    native_mode=True,
                )
            except Exception as exc:
                logger.warning("Native Wanmei login post-verify skipped (snapshot already saved): %s", exc)

            if resolved_uid:
                with self._lock:
                    self.uid = resolved_uid
            if isinstance(cloud_quota, dict):
                with self._lock:
                    self.last_cloud_quota = dict(cloud_quota)
            self._last_login_stage = "logged_in"
            self._last_login_error = ""
            uid_suffix = f" (UID: {resolved_uid})" if resolved_uid else ""
            msg = (
                f"《异环云游戏》原生登录成功{uid_suffix}，会话快照已保存"
                if native_verified
                else f"完美通行证登录成功{uid_suffix}，会话快照已保存（原生模式可用）"
            )
            extra: dict[str, Any] = {
                "uid": resolved_uid,
                "has_token": True,
                "cookie_names": auth_res["cookie_names"],
                "cookies_injected": False,
                "snapshot_saved": bool(snap_path),
                "native_mode": True,
                "native_verified": native_verified,
            }
            if isinstance(cloud_quota, dict):
                extra["cloud_quota"] = cloud_quota
            return self._login_result(True, True, "logged_in", msg, **extra)

        # Ensure headless Chromium is running so we can persist cookies into its Profile
        if (cap is None or not cap.connected()) and callable(browser_starter):
            browser_starter(account_tag)
            cap = self._capture()

        if cap is None or not cap.connected():
            snap_path = self.save_cookies_snapshot(persistent_cookies, account_tag=account_tag)
            self.passport_store.remove(session_id)
            return self._login_result(
                True,
                True,
                "logged_in_cookies_ready",
                "完美通行证登录成功，会话快照已保存（浏览器未启动，原生模式可直接使用）",
                uid=uid,
                cookie_names=auth_res["cookie_names"],
                cookies_injected=False,
                snapshot_saved=bool(snap_path),
            )

        cur_url = str(cap.get_current_url() or "")
        target_url = str(((self._settings_getter() or {}).get("cloud") or {}).get("url") or DEFAULT_CLOUD_URL)
        on_cloud_page = "yh.wanmei.com" in cur_url.lower()

        inj = cap.inject_storage_session(cookies=persistent_cookies, reload=on_cloud_page)
        if not inj.get("ok"):
            return self._login_result(
                False,
                False,
                "cookie_inject_failed",
                "完美登录成功，但向无头浏览器注入 Cookie 失败",
                uid=uid,
                cookie_names=auth_res["cookie_names"],
                cookies_injected=False,
            )

        if not on_cloud_page:
            cap.goto_url(target_url)

        deadline = time.monotonic() + max(2.0, float(timeout))
        st = self.login_status()
        while time.monotonic() < deadline:
            st = self.login_status()
            if self._is_settled_logged_in(st, self._last_dom):
                self._persist_wanmei_session_cookies()
                self.save_session_snapshot(account_tag=account_tag)
                self.passport_store.remove(session_id)
                self._last_login_stage = "logged_in"
                self._last_login_error = ""
                resolved_uid = st.get("uid") or uid
                uid_suffix = f" (UID: {resolved_uid})" if resolved_uid else ""
                return self._login_result(
                    True,
                    True,
                    "logged_in",
                    f"《异环云游戏》登录成功{uid_suffix}，登录态已持久化",
                    state=st.get("state"),
                    uid=resolved_uid,
                    has_token=True,
                    cookies_injected=True,
                    cookie_names=auth_res["cookie_names"],
                )
            time.sleep(0.4)

        self.passport_store.remove(session_id)
        return self._login_result(
            False,
            False,
            "login_unconfirmed",
            "已向浏览器写入完美通行证 Cookie，但未检测到《异环云游戏》进入已登录大厅，请刷新页面确认",
            state=st.get("state"),
            uid=st.get("uid") or uid,
            cookies_injected=True,
            cookie_names=auth_res["cookie_names"],
        )

    # ── Captcha & QR Code helpers (for OK-WW browser login flow) ──

    def _find_visible_box(
        self,
        selectors: list[str],
        *,
        min_w: float = 50.0,
        min_h: float = 30.0,
    ) -> dict[str, Any] | None:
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

    def _find_captcha_details(self) -> dict[str, Any] | None:
        """Locate active Wanmei / GeeTest captcha popup, including position:fixed modals and slider geometry."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        script = """([selectors, minW, minH]) => {
            const isVis = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
                const r = el.getBoundingClientRect();
                return r.width > 2 && r.height > 2;
            };
            const isBackdrop = (r) =>
                r.width >= window.innerWidth * 0.88 && r.height >= window.innerHeight * 0.88;
            const pickModalPanel = (root) => {
                if (!root) return null;
                const rr = root.getBoundingClientRect();
                if (isVis(root) && rr.width >= minW && rr.height >= minH && !isBackdrop(rr)) {
                    return { el: root, rect: rr };
                }
                let best = null;
                let bestScore = 0;
                const nodes = root.querySelectorAll('*');
                for (const child of nodes) {
                    if (!isVis(child)) continue;
                    const cr = child.getBoundingClientRect();
                    if (cr.width < Math.max(minW, 160) || cr.height < Math.max(minH, 100)) continue;
                    if (isBackdrop(cr)) continue;
                    if (cr.width > 720 || cr.height > 720) continue;
                    const hasMedia = !!child.querySelector('canvas, img');
                    const score = (hasMedia ? 1000000 : 0) + cr.width * cr.height;
                    if (score > bestScore) {
                        best = { el: child, rect: cr };
                        bestScore = score;
                    }
                }
                return best;
            };

            let matched = null;
            let matchedSel = '';
            for (const sel of selectors) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    const st = window.getComputedStyle(el);
                    if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) continue;
                    const picked = pickModalPanel(el);
                    if (picked) {
                        matched = picked;
                        matchedSel = sel;
                        break;
                    }
                }
                if (matched) break;
            }

            // Fallback: when WanmeiCaptcha .tester-box is in .testing state, detect detached fixed popup on body
            if (!matched) {
                const tester = document.querySelector('#verify-bar .tester-box.testing');
                if (tester) {
                    let best = null;
                    let bestZ = -1;
                    for (const el of document.querySelectorAll('body > div, body > section')) {
                        if (!isVis(el) || el.id === 'pop-login') continue;
                        const st = window.getComputedStyle(el);
                        const pos = String(st.position || '');
                        if (pos !== 'fixed' && pos !== 'absolute') continue;
                        const z = parseInt(st.zIndex || '0', 10) || 0;
                        const picked = pickModalPanel(el);
                        if (!picked) continue;
                        if (!picked.el.querySelector('canvas, img')) continue;
                        if (z >= bestZ) {
                            best = picked;
                            bestZ = z;
                        }
                    }
                    if (best) {
                        matched = best;
                        matchedSel = 'wanmei-fixed-popup';
                    }
                }
            }

            if (!matched) return null;

            const panel = matched.el;
            const pr = matched.rect;
            const metaText = (
                matchedSel + ' ' +
                String(panel.id || '') + ' ' +
                String(panel.className || '') + ' ' +
                String(panel.textContent || '').slice(0, 200)
            ).toLowerCase();

            // Probe slider track & thumb inside the captcha popup
            let trackRect = null;
            let thumbRect = null;
            let refreshRect = null;
            const subNodes = Array.from(panel.querySelectorAll('*'));
            for (const el of subNodes) {
                if (!isVis(el)) continue;
                const r = el.getBoundingClientRect();
                const cls = (String(el.id || '') + ' ' + String(el.className || '') + ' ' + String(el.title || '')).toLowerCase();
                if (!refreshRect && r.width <= 56 && r.height <= 56 && (
                    cls.includes('refresh') || cls.includes('reload') || cls.includes('reset') || cls.includes('刷新')
                )) {
                    refreshRect = { x: r.left, y: r.top, width: r.width, height: r.height };
                }
                const inLowerHalf = (r.top + r.height / 2) >= (pr.top + pr.height * 0.55);
                if (inLowerHalf && r.width >= pr.width * 0.55 && r.height >= 16 && r.height <= 72) {
                    if (
                        cls.includes('track') || cls.includes('bar') || cls.includes('rail') ||
                        cls.includes('slide') || cls.includes('groove') || cls.includes('control') ||
                        cls.includes('bg') || cls.includes('btn-box')
                    ) {
                        if (!trackRect || r.top > trackRect.y) {
                            trackRect = { x: r.left, y: r.top, width: r.width, height: r.height };
                        }
                    }
                }
            }
            for (const el of subNodes) {
                if (!isVis(el)) continue;
                const r = el.getBoundingClientRect();
                const cls = (String(el.id || '') + ' ' + String(el.className || '')).toLowerCase();
                const inLowerHalf = (r.top + r.height / 2) >= (pr.top + pr.height * 0.55);
                if (!inLowerHalf) continue;
                if (r.width >= 20 && r.width <= 84 && r.height >= 20 && r.height <= 84) {
                    const nearLeft = r.left <= (trackRect ? trackRect.x + trackRect.width * 0.35 : pr.left + pr.width * 0.35);
                    if (nearLeft && (
                        cls.includes('btn') || cls.includes('thumb') || cls.includes('knob') ||
                        cls.includes('handle') || cls.includes('slider') || cls.includes('drag') ||
                        cls.includes('move') || cls.includes('block') || cls.includes('arrow')
                    )) {
                        if (!thumbRect || r.left < thumbRect.x) {
                            thumbRect = { x: r.left, y: r.top, width: r.width, height: r.height };
                        }
                    }
                }
            }

            let ctype = 'unknown';
            if (metaText.includes('picktext') || metaText.includes('依次点击') || metaText.includes('点选')) {
                ctype = 'clicks';
            } else if (
                metaText.includes('slider') || metaText.includes('move') ||
                metaText.includes('滑块') || metaText.includes('拖动') || metaText.includes('拼图') ||
                thumbRect || trackRect
            ) {
                ctype = 'slider';
            }

            return {
                selector: matchedSel,
                x: pr.left,
                y: pr.top,
                width: pr.width,
                height: pr.height,
                type: ctype,
                thumb: thumbRect,
                track: trackRect,
                refresh_btn: refreshRect,
            };
        }"""
        frames = cap.evaluate_all_frames(script, [CAPTCHA_POPUP_SELECTORS, 80.0, 60.0])
        for item in frames:
            res = item.get("result")
            if not (isinstance(res, dict) and float(res.get("width", 0) or 0) >= 80.0 and float(res.get("height", 0) or 0) >= 60.0):
                continue
            ox, oy = item.get("offset") or [0.0, 0.0]
            ox_f, oy_f = float(ox), float(oy)
            bx = float(res["x"]) + ox_f
            by = float(res["y"]) + oy_f
            bw = float(res["width"])
            bh = float(res["height"])
            sel = str(res.get("selector") or "")
            ctype = str(res.get("type") or "").strip().lower()
            if not ctype:
                low_sel = sel.lower()
                if "picktext" in low_sel:
                    ctype = "clicks"
                elif "slider" in low_sel or "move" in low_sel:
                    ctype = "slider"
                else:
                    ctype = "unknown"

            def _shift_rect(raw_rect: Any) -> dict[str, float] | None:
                if not isinstance(raw_rect, dict):
                    return None
                try:
                    return {
                        "x": float(raw_rect["x"]) + ox_f,
                        "y": float(raw_rect["y"]) + oy_f,
                        "width": float(raw_rect["width"]),
                        "height": float(raw_rect["height"]),
                    }
                except (KeyError, TypeError, ValueError):
                    return None

            thumb = _shift_rect(res.get("thumb"))
            track = _shift_rect(res.get("track"))
            refresh_btn = _shift_rect(res.get("refresh_btn"))

            slider_meta: dict[str, Any] | None = None
            if ctype == "slider":
                thumb_cx = (thumb["x"] + thumb["width"] / 2.0) if thumb else (bx + min(34.0, bw * 0.12))
                thumb_cy = (thumb["y"] + thumb["height"] / 2.0) if thumb else (by + bh - min(24.0, bh * 0.12))
                thumb_w = thumb["width"] if thumb else min(48.0, bw * 0.16)
                track_left = track["x"] if track else (bx + 12.0)
                track_right = (track["x"] + track["width"]) if track else (bx + bw - 12.0)
                max_slide = max(20.0, (track_right - thumb_w / 2.0) - thumb_cx)
                slider_meta = {
                    "thumb": thumb,
                    "track": track,
                    "start_x": thumb_cx,
                    "start_y": thumb_cy,
                    "max_distance_px": max_slide,
                    "thumb_x_ratio": round(max(0.0, min(1.0, (thumb_cx - bx) / max(1.0, bw))), 4),
                    "thumb_y_ratio": round(max(0.0, min(1.0, (thumb_cy - by) / max(1.0, bh))), 4),
                    "track_start_x_ratio": round(max(0.0, min(1.0, (track_left - bx) / max(1.0, bw))), 4),
                    "track_end_x_ratio": round(max(0.0, min(1.0, (track_right - bx) / max(1.0, bw))), 4),
                }

            return {
                "box": {
                    "selector": sel,
                    "frame_url": item.get("url", ""),
                    "x": bx,
                    "y": by,
                    "width": bw,
                    "height": bh,
                },
                "type": ctype,
                "slider": slider_meta,
                "refresh_btn": refresh_btn,
            }
        return None

    @staticmethod
    def _captcha_hint(cap_info: dict[str, Any] | None) -> str:
        if not cap_info:
            return ""
        ctype = cap_info.get("type")
        if ctype == "slider":
            return "检测到完美滑块验证：请拖动下方滑块条或在验证图上拖动滑块至缺口处"
        if ctype == "clicks":
            return "检测到完美点选验证：请按提示依次点击目标位置后提交"
        return "请完成完美人机验证（滑块/点选）"

    @staticmethod
    def _call_remote_drag(
        cap: Any,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        duration_ms: int = 480,
        steps: int = 20,
        human_like: bool = True,
    ) -> bool:
        try:
            return bool(
                cap.remote_drag(
                    x1,
                    y1,
                    x2,
                    y2,
                    duration_ms=duration_ms,
                    steps=steps,
                    human_like=human_like,
                )
            )
        except TypeError:
            return bool(cap.remote_drag(x1, y1, x2, y2, duration_ms=duration_ms, steps=steps))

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
                "message": "《异环云游戏》网页版采用手机号 + 人机验证 + 短信验证码登录，未提供扫码二维码",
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

    # ── Mode 2: OK-WW-aligned Stepwise Browser Phone / Captcha / SMS Login ──

    def _native_login_status(self, account_tag: str = "") -> dict[str, Any]:
        """Pure-HTTP login status check for native transport mode (no Chromium needed)."""
        cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
        effective_tag = sanitize_account_tag(account_tag or cloud_cfg.get("account_tag") or "default")
        snapshot_path = self.sessions_dir / f"{effective_tag}.json"
        profile_root = str(cloud_cfg.get("profile_root") or "cache/playwright_headless")
        profile_dir: Path | None = None
        try:
            from plugins.headless_cloud.headless_browser import resolve_profile_dir

            cand = resolve_profile_dir(profile_root, effective_tag)
            if cand.exists():
                profile_dir = cand
        except Exception:
            profile_dir = None

        try:
            from plugins.headless_cloud.native_stream import WanmeiCloudHttpClient

            nc = WanmeiCloudHttpClient.from_session_snapshot(
                snapshot_path,
                profile_dir=profile_dir,
                timeout=8.0,
            )
            try:
                login_data = nc.login()
                resolved_uid = str(
                    (login_data.get("userId") if isinstance(login_data, dict) else "")
                    or (login_data.get("uid") if isinstance(login_data, dict) else "")
                    or (login_data.get("wanmeiId") if isinstance(login_data, dict) else "")
                    or nc.uid
                    or nc.one_uid
                    or self.uid
                    or ""
                ).strip()
                cloud_quota: dict[str, Any] = default_cloud_quota()
                try:
                    _, quota = nc.get_user_info()
                    if isinstance(quota, dict):
                        cloud_quota = quota
                except Exception:
                    pass
                if resolved_uid:
                    with self._lock:
                        self.uid = resolved_uid
                with self._lock:
                    self.last_cloud_quota = dict(cloud_quota)
                return self._login_result(
                    True,
                    True,
                    "logged_in",
                    "当前已处于登录状态（原生协议模式）",
                    connected=True,
                    state="logged_in_lobby",
                    uid=resolved_uid,
                    has_token=True,
                    has_sdk_token=True,
                    native_mode=True,
                    login_dialog_visible=False,
                    captcha_verified=False,
                    qrcode_available=False,
                    captcha_required=False,
                    captcha={"active": False, "box": None, "hint": ""},
                    sms_countdown=0,
                    error_message="",
                    cloud_quota=cloud_quota,
                )
            finally:
                nc.close()
        except CloudLoginRequiredError:
            return self._login_result(
                True,
                False,
                "need_login",
                "当前未登录（原生协议模式），请使用完美通行证短信验证码登录",
                connected=True,
                state="need_login",
                uid="",
                has_token=False,
                has_sdk_token=False,
                native_mode=True,
                login_dialog_visible=False,
                captcha_verified=False,
                qrcode_available=False,
                captcha_required=False,
                captcha={"active": False, "box": None, "hint": ""},
                sms_countdown=0,
                error_message=self._last_login_error,
                cloud_quota=default_cloud_quota(),
            )
        except Exception as exc:
            logger.warning("Native login_status check failed for %s: %s", effective_tag, exc)
            return self._login_result(
                True,
                False,
                "need_login",
                f"原生登录态校验未通过，请重新登录（{exc}）",
                connected=True,
                state="need_login",
                uid="",
                has_token=False,
                has_sdk_token=False,
                native_mode=True,
                login_dialog_visible=False,
                captcha_verified=False,
                qrcode_available=False,
                captcha_required=False,
                captcha={"active": False, "box": None, "hint": ""},
                sms_countdown=0,
                error_message=str(exc),
                cloud_quota=default_cloud_quota(),
            )

    def login_status(self, *, account_tag: str = "") -> dict[str, Any]:
        """Return current login status in OK-WW-aligned schema without modifying the page."""
        cap = self._capture()
        if cap is None or not cap.connected():
            cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
            if str(cloud_cfg.get("transport_mode") or "browser").strip().lower() == "native":
                return self._native_login_status(account_tag=account_tag)
            return self._login_result(
                True,
                False,
                "browser_not_running",
                "无头浏览器未启动",
                connected=False,
                state="stopped",
                captcha_required=False,
                captcha={"active": False, "box": None, "hint": ""},
                sms_countdown=0,
                error_message=self._last_login_error,
                login_dialog_visible=False,
                captcha_verified=False,
                has_token=False,
                uid=self.uid,
                qrcode_available=False,
                cloud_quota=default_cloud_quota(),
            )

        st = self.inspect_state()
        dom = self._probe_wanmei_dom()
        if isinstance(dom, dict) and dom:
            with self._lock:
                self._last_dom = dict(dom)
        cap_info = self._find_captcha_details()
        captcha_box = cap_info["box"] if cap_info else None
        phone_vis = cap.has_visible_selector_in_frames(PHONE_INPUT_SELECTORS)
        auth = cap.get_auth_signals()

        captcha_verified = bool(dom.get("has_sec_code"))
        sms_countdown = int(dom.get("sms_countdown") or 0)
        dialog_visible = bool(dom.get("pop_login_visible") or phone_vis.get("found"))
        raw_logged_in = st.get("state") in ("logged_in_lobby", "in_queue", "in_game")
        logged_in = bool(raw_logged_in and not dialog_visible and self._is_settled_logged_in(st, dom))
        prompt_err = str(dom.get("prompt_text") or "").strip()
        err_msg = self._last_login_error or prompt_err

        if logged_in:
            self._persist_wanmei_session_cookies()
            stage = "logged_in"
            message = "当前已处于登录状态"
        elif cap_info:
            stage = "captcha_required"
            message = self._captcha_hint(cap_info)
        elif dialog_visible:
            stage = "code_sent" if sms_countdown > 0 else "login_dialog_open"
            message = (
                f"短信验证码已发送（{sms_countdown}s 后可重发）"
                if sms_countdown > 0
                else "登录窗口已打开，请输入手机号"
            )
        elif raw_logged_in:
            stage = "loading"
            message = "登录态正在同步中，请稍候"
        else:
            stage = "need_login"
            message = "当前未登录，请拉起登录窗口"

        return self._login_result(
            True,
            logged_in,
            stage,
            message,
            connected=True,
            state=st.get("state"),
            uid=str(dom.get("uid") or self.uid),
            has_token=bool(auth.get("has_token") or dom.get("has_show_logon")),
            has_sdk_token=bool(dom.get("has_show_logon") or auth.get("has_token")),
            login_dialog_visible=dialog_visible,
            captcha_verified=captcha_verified,
            verify_bar_state=str(dom.get("verify_bar_state") or ""),
            qrcode_available=False,
            captcha_required=bool(cap_info),
            captcha={
                "active": bool(cap_info),
                "box": captcha_box,
                "type": cap_info["type"] if cap_info else "",
                "hint": self._captcha_hint(cap_info),
                "slider": cap_info.get("slider") if cap_info else None,
            },
            sms_countdown=sms_countdown,
            error_message=err_msg,
            cloud_quota=dict(st.get("cloud_quota") or default_cloud_quota()),
        )

    def login_open(
        self,
        *,
        force: bool = False,
        timeout: float = 8.0,
        poll_interval: float = 0.4,
        account_tag: str = "",
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            cloud_cfg = (self._settings_getter() or {}).get("cloud") or {}
            if str(cloud_cfg.get("transport_mode") or "browser").strip().lower() == "native":
                st = self._native_login_status(account_tag=account_tag)
                if not force and st.get("logged_in"):
                    return {**st, "ok": True, "stage": "already_logged_in", "message": "当前已处于登录状态（原生协议模式）"}
                return {**st, "ok": True, "stage": "need_login", "message": "原生协议模式已就绪，请使用完美通行证短信验证码登录"}
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到《异环云游戏》服务器正在维护", detail=maint)

        st = self.login_status()
        if not force and st.get("logged_in"):
            return {**st, "ok": True, "stage": "already_logged_in", "message": "当前已处于登录状态"}
        if not force and st.get("login_dialog_visible"):
            return {**st, "ok": True, "stage": "login_dialog_open", "message": "登录窗口已打开，请输入手机号"}

        if hasattr(cap, "_last_dialog_message"):
            cap._last_dialog_message = ""
        self._last_login_error = ""

        cur_url = str(cap.get_current_url() or "")
        if "yh.wanmei.com" not in cur_url.lower():
            target_url = str(((self._settings_getter() or {}).get("cloud") or {}).get("url") or DEFAULT_CLOUD_URL)
            cap.goto_url(target_url)
            time.sleep(0.8)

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

        deadline = time.monotonic() + max(0.5, float(timeout))
        while True:
            cur = self.login_status()
            if cur.get("login_dialog_visible"):
                self._last_login_stage = "login_dialog_open"
                return {**cur, "ok": True, "stage": "login_dialog_open", "message": "已拉起登录窗口，请输入手机号"}
            if not force and cur.get("logged_in"):
                return {**cur, "ok": True, "stage": "already_logged_in", "message": "检测到已登录"}
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        cur = self.login_status()
        return {**cur, "ok": False, "stage": "login_dialog_not_found", "message": "未检测到登录弹窗，请查看左侧实时画面手动点击开始游戏"}

    def login_input_phone(self, phone: str, *, agree: bool = True) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到《异环云游戏》服务器正在维护", detail=maint)

        phone_clean = re.sub(r"\s+", "", str(phone or ""))
        if not re.fullmatch(r"\d{6,15}", phone_clean):
            return self._login_result(False, False, "invalid_phone", "手机号格式不正确", state=self.state)

        res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, phone_clean)
        if not res.get("ok"):
            self.login_open(force=False, timeout=4.0)
            res = cap.find_frame_and_fill(PHONE_INPUT_SELECTORS, phone_clean)
        if not res.get("ok"):
            self._last_login_error = "未找到手机号输入框，请先拉起登录窗口"
            return self._login_result(False, False, "phone_input_not_found", self._last_login_error, state=self.state)

        self._last_phone = phone_clean
        if agree:
            cap.evaluate_js(
                """() => {
                    const p = document.querySelector('#pop-login .contract-privacy');
                    if (p && !p.classList.contains('active')) p.click();
                    return true;
                }"""
            )
        self._last_login_stage = "phone_filled"
        self._last_login_error = ""
        return {
            **self.login_status(),
            "ok": True,
            "stage": "phone_filled",
            "message": "已填入手机号并勾选用户协议",
            "phone_masked": mask_phone(phone_clean),
            "agreed": bool(agree),
        }

    def _click_send_code_button(self, cap: Any) -> bool:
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
        if clicked:
            return True
        res_btn = self._click_text_button(["获取验证码", "发送验证码", "重新获取"])
        return bool(res_btn.get("clicked"))

    def login_send_code(self, *, timeout: float = 6.0, poll_interval: float = 0.4) -> dict[str, Any]:
        """Trigger Wanmei smart/slider captcha bar if needed, then click #phone-code-btn."""
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到《异环云游戏》服务器正在维护", detail=maint)

        if hasattr(cap, "_last_dialog_message"):
            cap._last_dialog_message = ""
        self._last_login_error = ""

        cur_url = str(cap.get_current_url() or "")
        if "yh.wanmei.com" not in cur_url.lower():
            target_url = str(((self._settings_getter() or {}).get("cloud") or {}).get("url") or DEFAULT_CLOUD_URL)
            cap.goto_url(target_url)
            time.sleep(0.8)

        # Wanmei requires #verify-bar verification before #phone-code-btn succeeds
        dom = self._probe_wanmei_dom()
        if int(dom.get("sms_countdown") or 0) > 0:
            st_cd = self.login_status()
            return {**st_cd, "ok": True, "stage": "code_sent", "message": "短信验证码已在倒计时中"}

        if not dom.get("has_sec_code"):
            # If captcha popup is already open, surface it immediately without re-clicking
            st_existing = self.login_status()
            if st_existing.get("captcha_required"):
                self._last_login_stage = "captcha_required"
                return {
                    **st_existing,
                    "ok": True,
                    "stage": "captcha_required",
                    "message": self._captcha_hint(st_existing.get("captcha")) or "已触发人机验证，请人工完成滑块/点选后继续",
                }

            bar_state = str(dom.get("verify_bar_state") or "")
            if bar_state == "loading":
                wait_ready = time.monotonic() + min(2.5, max(0.5, float(timeout) * 0.4))
                while time.monotonic() < wait_ready:
                    time.sleep(0.2)
                    dom = self._probe_wanmei_dom()
                    bar_state = str(dom.get("verify_bar_state") or "")
                    if dom.get("has_sec_code") or bar_state in ("prepared", "testing", "done", "fail"):
                        break

            if bar_state == "fail":
                cap.evaluate_js(
                    """() => {
                        const retry = document.querySelector('#verify-bar .tester-retry');
                        if (retry) { retry.click(); return true; }
                        if (window.wmpoplogin && typeof window.wmpoplogin.getCapTicket === 'function') {
                            window.wmpoplogin.getCapTicket();
                            return true;
                        }
                        return false;
                    }"""
                )
                time.sleep(0.6)
                dom = self._probe_wanmei_dom()

            if not dom.get("has_sec_code"):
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
                wait_cap = time.monotonic() + max(1.0, float(timeout))
                while time.monotonic() < wait_cap:
                    st_mid = self.login_status()
                    if st_mid.get("captcha_required"):
                        self._last_login_stage = "captcha_required"
                        return {
                            **st_mid,
                            "ok": True,
                            "stage": "captcha_required",
                            "message": st_mid.get("message") or "已触发人机验证，请人工完成滑块/点选后继续",
                        }
                    if st_mid.get("captcha_verified"):
                        break
                    time.sleep(max(0.05, min(0.25, float(poll_interval))))

            # Critical guard: never blindly click #phone-code-btn while WanmeiCaptcha is unverified
            # (clicking #phone-code-btn without secCode only fires alert("请完成滑块验证")).
            dom = self._probe_wanmei_dom()
            if not dom.get("has_sec_code"):
                st_unverified = self.login_status()
                if st_unverified.get("captcha_required"):
                    self._last_login_stage = "captcha_required"
                    return {
                        **st_unverified,
                        "ok": True,
                        "stage": "captcha_required",
                        "message": st_unverified.get("message") or "已触发人机验证，请人工完成滑块/点选后继续",
                    }
                self._last_login_stage = "captcha_required"
                return {
                    **st_unverified,
                    "ok": False,
                    "stage": "captcha_not_ready",
                    "message": "完美人机验证尚未就绪或未弹出滑块，请重试或优先切换「完美验证登录」",
                }

        if not self._click_send_code_button(cap):
            st_cur = self.login_status()
            if int(st_cur.get("sms_countdown") or 0) > 0:
                return {**st_cur, "ok": True, "stage": "code_sent", "message": "短信验证码已在倒计时中"}
            self._last_login_error = "未找到获取验证码按钮，请查看实时画面手动点击"
            return {**st_cur, "ok": False, "stage": "send_button_not_found", "message": self._last_login_error}

        deadline = time.monotonic() + max(0.5, float(timeout))
        while True:
            st = self.login_status()
            if st.get("captcha_required"):
                self._last_login_stage = "captcha_required"
                return {
                    **st,
                    "ok": True,
                    "stage": "captcha_required",
                    "message": st.get("message") or "已触发人机验证，请人工完成滑块/点选后继续",
                }
            if int(st.get("sms_countdown") or 0) > 0:
                self._last_login_stage = "code_sent"
                return {
                    **st,
                    "ok": True,
                    "stage": "code_sent",
                    "message": "短信验证码已发送，请查收并输入验证码",
                }
            err = str(st.get("error_message") or "")
            if err and "已发送" not in err:
                if "滑块" in err:
                    if hasattr(cap, "_last_dialog_message"):
                        cap._last_dialog_message = ""
                    self._last_login_error = ""
                    st_retry = self.login_status()
                    if st_retry.get("captcha_required"):
                        self._last_login_stage = "captcha_required"
                        return {
                            **st_retry,
                            "ok": True,
                            "stage": "captcha_required",
                            "message": st_retry.get("message") or "请先完成完美滑块验证",
                        }
                return {**st, "ok": False, "stage": "send_failed", "message": f"获取验证码失败：{err}"}
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.05, float(poll_interval)))

        st = self.login_status()
        return {
            **st,
            "ok": False,
            "stage": "send_unconfirmed",
            "message": "已点击获取验证码，但未检测到倒计时或人机验证弹窗，请查看实时画面确认",
        }

    def login_get_captcha(self) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_result(
                True,
                False,
                "browser_not_running",
                "无头浏览器未启动",
                connected=False,
                state="stopped",
                captcha_required=False,
                captcha={"active": False, "box": None, "hint": ""},
                sms_countdown=0,
                error_message="",
                login_dialog_visible=False,
            )
        st = self.login_status()
        active = bool(st.get("captcha_required"))
        return {
            **st,
            "ok": True,
            "stage": "captcha_required" if active else "no_captcha",
            "message": "检测到人机验证，请人工完成验证" if active else "当前未触发人机验证",
        }

    def login_get_captcha_image(self) -> bytes | None:
        cap = self._capture()
        if cap is None or not cap.connected():
            return None
        cap_info = self._find_captcha_details()
        if cap_info is None:
            return None
        box = cap_info["box"]
        png = cap.capture_clip_png(box["x"], box["y"], box["width"], box["height"])
        return png if png else cap.capture_png()

    def login_interact_captcha(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        wait_after: float = 1.5,
    ) -> dict[str, Any]:
        """Forward a human CAPTCHA slide/drag/clicks/click/refresh action, then re-check state.

        Accepts both viewport/relative pixel coordinates (``x1, y1, x2, y2`` / ``x, y``) and
        box-normalized ratio coordinates (``from_x_ratio, from_y_ratio, to_x_ratio, to_y_ratio``,
        ``x_ratio, y_ratio``, ``distance_ratio``) used by ``CloudGameUID``.
        Never solves, guesses, or automates a challenge.
        """
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        if hasattr(cap, "_last_dialog_message"):
            cap._last_dialog_message = ""
        self._last_login_error = ""

        act = str(action or "").strip().lower()
        p = params if isinstance(params, dict) else {}
        cap_info = self._find_captcha_details()
        box = cap_info["box"] if cap_info else None
        slider_meta = cap_info.get("slider") if cap_info else None
        refresh_btn = cap_info.get("refresh_btn") if cap_info else None
        ox = float(box["x"]) if (box and p.get("relative_to_box")) else 0.0
        oy = float(box["y"]) if (box and p.get("relative_to_box")) else 0.0

        try:
            if act == "refresh":
                refreshed = False
                if refresh_btn is not None:
                    refreshed = bool(
                        cap.remote_click(
                            refresh_btn["x"] + refresh_btn["width"] / 2.0,
                            refresh_btn["y"] + refresh_btn["height"] / 2.0,
                        )
                    )
                if not refreshed:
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
                if "x_ratio" in p and "y_ratio" in p:
                    if box is None:
                        return self._login_result(False, False, "no_captcha", "当前未检测到有效人机验证弹窗")
                    px = float(box["x"]) + max(0.0, min(1.0, float(p["x_ratio"]))) * float(box["width"])
                    py = float(box["y"]) + max(0.0, min(1.0, float(p["y_ratio"]))) * float(box["height"])
                else:
                    px = float(p["x"]) + ox
                    py = float(p["y"]) + oy
                cap.remote_click(px, py)
            elif act == "clicks":
                points = p.get("points")
                if not isinstance(points, (list, tuple)) or not points:
                    return self._login_result(False, False, "invalid_params", "clicks 操作需要非空 points 列表")
                parsed: list[tuple[float, float]] = []
                for pt in points:
                    if isinstance(pt, dict) and "x_ratio" in pt and "y_ratio" in pt:
                        if box is None:
                            return self._login_result(False, False, "no_captcha", "当前未检测到有效人机验证弹窗")
                        px = float(box["x"]) + max(0.0, min(1.0, float(pt["x_ratio"]))) * float(box["width"])
                        py = float(box["y"]) + max(0.0, min(1.0, float(pt["y_ratio"]))) * float(box["height"])
                    elif isinstance(pt, dict):
                        px, py = float(pt["x"]) + ox, float(pt["y"]) + oy
                    elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        px, py = float(pt[0]) + ox, float(pt[1]) + oy
                    else:
                        raise ValueError("point")
                    parsed.append((px, py))
                for idx, (px, py) in enumerate(parsed):
                    cap.remote_click(px, py)
                    if idx < len(parsed) - 1:
                        time.sleep(0.15)
            elif act == "slide":
                if box is None:
                    return self._login_result(False, False, "no_captcha", "当前未检测到有效滑块验证弹窗")
                sx = float(slider_meta["start_x"]) if slider_meta else (float(box["x"]) + min(34.0, float(box["width"]) * 0.12))
                sy = float(slider_meta["start_y"]) if slider_meta else (float(box["y"]) + float(box["height"]) - min(24.0, float(box["height"]) * 0.12))
                max_slide = float(slider_meta["max_distance_px"]) if slider_meta else max(20.0, float(box["width"]) - 56.0)
                if "distance_ratio" in p:
                    ratio = max(0.0, min(1.0, float(p["distance_ratio"])))
                    dx = ratio * max_slide
                elif "to_x_ratio" in p:
                    target_x = float(box["x"]) + max(0.0, min(1.0, float(p["to_x_ratio"]))) * float(box["width"])
                    dx = max(0.0, min(max_slide, target_x - sx))
                elif "distance_px" in p:
                    dx = max(0.0, min(max_slide, float(p["distance_px"])))
                else:
                    raise KeyError("distance_ratio")
                self._call_remote_drag(
                    cap,
                    sx,
                    sy,
                    sx + dx,
                    sy,
                    duration_ms=int(float(p.get("duration_ms", 520) or 520)),
                    steps=int(float(p.get("steps", 22) or 22)),
                    human_like=True,
                )
            elif act == "drag":
                if "from_x_ratio" in p and "from_y_ratio" in p and "to_x_ratio" in p and "to_y_ratio" in p:
                    if box is None:
                        return self._login_result(False, False, "no_captcha", "当前未检测到有效人机验证弹窗")
                    fx1 = float(box["x"]) + max(0.0, min(1.0, float(p["from_x_ratio"]))) * float(box["width"])
                    fy1 = float(box["y"]) + max(0.0, min(1.0, float(p["from_y_ratio"]))) * float(box["height"])
                    fx2 = float(box["x"]) + max(0.0, min(1.0, float(p["to_x_ratio"]))) * float(box["width"])
                    fy2 = float(box["y"]) + max(0.0, min(1.0, float(p["to_y_ratio"]))) * float(box["height"])
                    # If user dragged horizontally in the puzzle image above the slider track,
                    # preserve their exact delta dx and anchor the mousedown onto the real slider thumb.
                    if slider_meta is not None:
                        thumb_y = float(slider_meta["start_y"])
                        thumb_x = float(slider_meta["start_x"])
                        max_slide = float(slider_meta["max_distance_px"])
                        if abs(fy1 - thumb_y) > 36.0 and (fx2 - fx1) > 8.0:
                            dx = max(0.0, min(max_slide, fx2 - fx1))
                            fx1, fy1, fx2, fy2 = thumb_x, thumb_y, thumb_x + dx, thumb_y
                else:
                    fx1 = float(p["x1"]) + ox
                    fy1 = float(p["y1"]) + oy
                    fx2 = float(p["x2"]) + ox
                    fy2 = float(p["y2"]) + oy
                self._call_remote_drag(
                    cap,
                    fx1,
                    fy1,
                    fx2,
                    fy2,
                    duration_ms=int(float(p.get("duration_ms", 480) or 480)),
                    steps=int(float(p.get("steps", 20) or 20)),
                    human_like=True,
                )
            else:
                return self._login_result(
                    False, False, "invalid_action", "不支持的人机验证操作，仅支持 slide/drag/clicks/click/refresh"
                )
        except (KeyError, TypeError, ValueError):
            return self._login_result(False, False, "invalid_params", "人机验证操作参数无效")

        if wait_after > 0:
            time.sleep(min(5.0, float(wait_after)))

        st = self.login_status()
        if act == "refresh":
            return {**st, "ok": True, "stage": "captcha_refreshed", "message": "已刷新人机验证，请重新查看验证图或实时画面"}
        if st.get("captcha_required"):
            return {**st, "ok": False, "stage": "captcha_still_required", "message": "人机验证仍在进行中，请人工完成验证后继续"}

        # If human passed WanmeiCaptcha and phone is filled, automatically click #phone-code-btn (aligning with OK-WW UX)
        if st.get("captcha_verified") and int(st.get("sms_countdown") or 0) == 0:
            dom = self._probe_wanmei_dom()
            if dom.get("phone_value") or self._last_phone:
                if self._click_send_code_button(cap):
                    time.sleep(0.8)
                    st = self.login_status()

        if int(st.get("sms_countdown") or 0) > 0:
            return {**st, "ok": True, "stage": "captcha_passed_code_sent", "message": "人机验证已通过，短信验证码已发送"}
        err = str(st.get("error_message") or "")
        if err and "已发送" not in err:
            return {**st, "ok": False, "stage": "captcha_error", "message": f"人机验证后出现错误：{err}"}
        return {**st, "ok": True, "stage": "captcha_passed", "message": "人机验证已通过，请继续获取或输入短信验证码"}

    def login_input_code(self, code: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")
        code_clean = re.sub(r"\s+", "", str(code or ""))
        if not re.fullmatch(r"\d{4,8}", code_clean):
            return self._login_result(False, False, "invalid_code", "验证码格式不正确（需4~8位数字）", state=self.state)
        res = cap.find_frame_and_fill(CODE_INPUT_SELECTORS, code_clean)
        if not res.get("ok"):
            self._last_login_error = "未找到验证码输入框，请查看实时画面手动输入"
            return self._login_result(False, False, "code_input_not_found", self._last_login_error, state=self.state)
        self._last_login_stage = "code_filled"
        return {**self.login_status(), "ok": True, "stage": "code_filled", "message": "已填入短信验证码"}

    def login_input_password(self, password: str) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")
        if not password:
            return self._login_result(False, False, "invalid_password", "密码不能为空", state=self.state)
        res = cap.find_frame_and_fill(PASSWORD_INPUT_SELECTORS, password)
        if not res.get("ok"):
            self._last_login_error = "《异环云游戏》当前使用手机号短信验证码登录，未找到密码输入框"
            return self._login_result(False, False, "password_input_not_found", self._last_login_error, state=self.state)
        self._last_login_stage = "password_entered"
        return {**self.login_status(), "ok": True, "stage": "password_entered", "message": "已填入密码"}

    def login_submit(
        self,
        *,
        account_tag: str = "default",
        timeout: float = 15.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        cap = self._capture()
        if cap is None or not cap.connected():
            return self._login_stopped("browser_not_running", "无头浏览器未启动")

        maint = self.check_web_maintenance(confirm=False)
        if maint:
            raise ServerMaintenanceError("检测到《异环云游戏》服务器正在维护", detail=maint)

        if hasattr(cap, "_last_dialog_message"):
            cap._last_dialog_message = ""
        self._last_login_error = ""

        cur_url = str(cap.get_current_url() or "")
        if "yh.wanmei.com" not in cur_url.lower():
            target_url = str(((self._settings_getter() or {}).get("cloud") or {}).get("url") or DEFAULT_CLOUD_URL)
            cap.goto_url(target_url)
            time.sleep(0.8)

        clicked = cap.evaluate_js(
            """() => {
                const p = document.querySelector('#pop-login .contract-privacy');
                if (p && !p.classList.contains('active')) p.click();
                const btn = document.getElementById('login-submit');
                if (btn) { btn.click(); return true; }
                return false;
            }"""
        )
        if not clicked:
            res = self._click_text_button(["登录", "立即登录", "确认登录"])
            clicked = bool(res.get("clicked"))
        if not clicked:
            return self._login_result(False, False, "login_button_not_found", "未找到登录按钮，请查看实时画面手动提交登录", state=self.state)

        deadline = time.monotonic() + max(1.0, float(timeout))
        while True:
            maint = self.check_web_maintenance(confirm=False)
            if maint:
                raise ServerMaintenanceError("检测到《异环云游戏》服务器正在维护", detail=maint)

            st = self.login_status()
            if st.get("captcha_required"):
                return {**st, "ok": False, "logged_in": False, "stage": "captcha_required", "message": "提交登录时触发人机验证，请手动完成验证后重试"}
            err = str(st.get("error_message") or "")
            if err and "已发送" not in err:
                return {**st, "ok": False, "logged_in": False, "stage": "login_failed", "message": f"登录失败：{err}"}
            if self._is_settled_logged_in(st, self._last_dom):
                promo = self._persist_wanmei_session_cookies()
                self.save_session_snapshot(account_tag=account_tag)
                self._last_login_stage = "logged_in"
                self._last_login_error = ""
                return {
                    **st,
                    "ok": True,
                    "logged_in": True,
                    "stage": "logged_in",
                    "persisted_cookies": list(promo.get("names") or []),
                    "message": "《异环云游戏》登录成功，登录态已持久化保存",
                }
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.1, float(poll_interval)))

        st = self.login_status()
        return {
            **st,
            "ok": False,
            "logged_in": False,
            "stage": "login_unconfirmed",
            "message": st.get("error_message") or "等待登录态生效超时，请检查验证码或人机验证",
        }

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
