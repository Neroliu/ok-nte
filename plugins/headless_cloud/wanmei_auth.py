"""Direct Wanmei Passport (id.wanmei.com) SMS login client & session store for OK-NTE.

Inspired by ``tyql688/NTEUID`` (``WanmeiIdClient``) and official ``wmpoplogin0.0.2.js``:
- Fetches country/region area codes (``/areaCode/list``) and ``capTicket`` (``/user/security/getCapTicket``)
- Lets the user complete the official ``WanmeiCaptcha`` widget in their own browser (no CAPTCHA bypass)
- Sends SMS via ``/sendPhoneCaptchaForSlidCaptcha`` and logs in via ``/checkPhoneCaptcha`` + ``/shortMessageLogon``
- Exports the resulting ``.wanmei.com`` cookies (``logon``, ``showLogon``, etc.) in Playwright format so
  they can be injected directly into the headless Chromium browser context for ``https://yh.wanmei.com/cloud/``.
"""

from __future__ import annotations

import base64
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import requests

logger = logging.getLogger("headless_cloud.wanmei_auth")

WANMEI_ID_ORIGIN = "https://id.wanmei.com"
WANMEI_CLOUD_ORIGIN = "https://yh.wanmei.com"
WANMEI_CLOUD_REFERER = "https://yh.wanmei.com/cloud/"
WANMEI_CAP_APP_ID = "20047"
WANMEI_CHANNEL_ID = 6514
WANMEI_CAPTCHA_SCRIPT_URL = "https://cstatic.games.wanmei.com/captchas/ai/js/wanmeiCaptcha.min.js"

# Official RSA public key shipped in https://static.games.wanmei.com/public/loginPop/js/wmpoplogin0.0.2.js
WANMEI_CLIENT_PUBLIC_KEY_PEM = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDqBS1TV4QW/z1Y57BEuJApEpM1
VuHIXtyezwFi25IIM5QETo03NetpXu6f0JC34kXUOCC4a4OWT1AkI+qb4oaBPTSQ
ZrVTSVpYWVb8BKWkBinqkDmJfQ9l5RxrIpAYrVTWioEGg4vJRqkdhMnP2XCGkLF2
PKO09I9yABsD/9TZOwIDAQAB
-----END PUBLIC KEY-----"""

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class WanmeiAuthError(RuntimeError):
    """Raised when a Wanmei Passport HTTP API request fails or returns non-zero code."""

    def __init__(self, message: str, *, code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.code = code
        self.payload = payload


def rsa_oaep_encrypt(value: str, public_key_pem: str = WANMEI_CLIENT_PUBLIC_KEY_PEM) -> str:
    """Encrypt ``value`` with RSA-OAEP(SHA-1) matching ``wmpoplogin0.0.2.js`` / ``NTEUID``."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
    encrypted = pub.encrypt(
        value.encode("utf-8"),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA1()),
            algorithm=hashes.SHA1(),
            label=None,
        ),
    )
    return base64.b64encode(encrypted).decode("ascii")


def validate_wanmei_phone(phone: str, area_code_id: int = 1) -> str:
    """Validate and normalize phone digits matching ``wmpoplogin.verifyPhone``."""
    clean = re.sub(r"\D", "", str(phone or ""))
    pattern = r"^1[3-9]\d{9}$" if int(area_code_id) == 1 else r"^\d{6,15}$"
    if not re.fullmatch(pattern, clean):
        raise WanmeiAuthError("手机号格式不正确", code=-999002)
    return clean


def mask_phone(phone: str) -> str:
    clean = re.sub(r"\D", "", str(phone or ""))
    if len(clean) >= 7:
        return clean[:3] + "****" + clean[-4:]
    if len(clean) >= 3:
        return clean[:1] + "****" + clean[-1:]
    return "****"


class WanmeiPassportClient:
    """HTTP client talking to ``https://id.wanmei.com`` with cookie persistence."""

    def __init__(self, *, timeout: float = 15.0, user_agent: str = DEFAULT_USER_AGENT):
        self.timeout = float(timeout)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": user_agent,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Origin": WANMEI_CLOUD_ORIGIN,
                "Referer": WANMEI_CLOUD_REFERER,
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        self.public_key_pem: str = WANMEI_CLIENT_PUBLIC_KEY_PEM

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{WANMEI_ID_ORIGIN}{path}"
        try:
            resp = self.session.request(
                method.upper(),
                url,
                params=params,
                data=data,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise WanmeiAuthError(f"请求完美通行证失败: {exc}") from exc

        if not (200 <= resp.status_code < 300):
            raise WanmeiAuthError(f"完美通行证返回 HTTP {resp.status_code}", code=resp.status_code)

        try:
            payload = resp.json()
        except ValueError as exc:
            raise WanmeiAuthError(f"完美通行证响应解析失败: {path}") from exc

        if not isinstance(payload, dict):
            raise WanmeiAuthError(f"完美通行证响应格式异常: {path}")

        code = payload.get("code")
        if code != 0:
            msg = str(payload.get("message") or payload.get("msg") or f"操作失败 (code={code})")
            raise WanmeiAuthError(msg, code=code if isinstance(code, int) else None, payload=payload)
        return payload

    def get_area_codes(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/areaCode/list")
        raw = payload.get("result")
        if not isinstance(raw, list):
            return [{"areaCodeId": 1, "areaCode": 86, "areaName": "中国内地"}]
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            out.append(
                {
                    "areaCodeId": int(item.get("areaCodeId", 1)),
                    "areaCode": str(item.get("areaCode", "86")),
                    "areaName": str(item.get("areaName", "")),
                }
            )
        return out or [{"areaCodeId": 1, "areaCode": "86", "areaName": "中国内地"}]

    def get_cap_ticket(self) -> str:
        payload = self._request_json(
            "GET",
            "/user/security/getCapTicket",
            params={"t": str(int(time.time() * 1000))},
        )
        ticket = str(payload.get("result") or "").strip()
        if not ticket:
            raise WanmeiAuthError("获取完美人机验证票据失败")
        return ticket

    def send_sms_code(
        self,
        *,
        phone: str,
        cap_ticket: str,
        sec_code: str,
        area_code_id: int = 1,
        app_id: str = WANMEI_CAP_APP_ID,
    ) -> dict[str, Any]:
        clean_phone = validate_wanmei_phone(phone, area_code_id)
        if not cap_ticket or not sec_code:
            raise WanmeiAuthError("请先完成人机验证", code=-999004)
        return self._request_json(
            "GET",
            "/sendPhoneCaptchaForSlidCaptcha",
            params={
                "channelId": str(WANMEI_CHANNEL_ID),
                "nationAreaId": str(area_code_id),
                "phone": clean_phone,
                "appId": str(app_id or WANMEI_CAP_APP_ID),
                "capTicket": cap_ticket,
                "secCode": sec_code,
            },
        )

    def login_by_sms(
        self,
        *,
        phone: str,
        sms_code: str,
        cap_ticket: str,
        sec_code: str,
        area_code_id: int = 1,
        app_id: str = WANMEI_CAP_APP_ID,
    ) -> dict[str, Any]:
        clean_phone = validate_wanmei_phone(phone, area_code_id)
        clean_code = re.sub(r"\s+", "", str(sms_code or ""))
        if not re.fullmatch(r"\d{4,8}", clean_code):
            raise WanmeiAuthError("验证码格式不正确（需4~8位数字）", code=-999003)
        if not cap_ticket or not sec_code:
            raise WanmeiAuthError("请先完成人机验证", code=-999004)

        # Step 1: Verify SMS code (matches wmpoplogin0.0.2.js & NTEUID)
        self._request_json(
            "GET",
            "/checkPhoneCaptcha",
            params={"phoneCaptcha": clean_code, "phone": clean_phone},
        )

        # Step 2: Submit shortMessageLogon with RSA-OAEP encrypted phone
        res = self._request_json(
            "POST",
            "/shortMessageLogon",
            data={
                "phoneNumber": rsa_oaep_encrypt(clean_phone, self.public_key_pem),
                "nationAreaId": str(area_code_id),
                "capTicket": cap_ticket,
                "secCode": sec_code,
                "channelId": str(WANMEI_CHANNEL_ID),
                "appId": str(app_id or WANMEI_CAP_APP_ID),
            },
        )

        cookies = self.export_playwright_cookies()
        cookie_names = [c["name"] for c in cookies]
        if not any(n.lower() in ("showlogon", "logon") for n in cookie_names):
            raise WanmeiAuthError("完美通行证短信登录响应缺少登录 Cookie（showLogon / logon）")
        return {
            "result": res.get("result"),
            "cookies": cookies,
            "cookie_names": cookie_names,
            "uid": self._extract_uid_from_cookies(cookies),
        }

    def export_playwright_cookies(
        self,
        *,
        persist_session_cookies: bool = False,
        ttl_days: int = 30,
    ) -> list[dict[str, Any]]:
        """Convert session cookies into Playwright ``BrowserContext.add_cookies`` dicts.

        Ensures Wanmei Passport SSO cookies (``showLogon``, ``logon``) use ``.wanmei.com``
        when issued as host-only ``id.wanmei.com`` so ``https://yh.wanmei.com/cloud/``
        receives them reliably after injection. When ``persist_session_cookies=True``,
        non-persistent session cookies (``expires is None`` or ``<= 0``) receive a future
        ``expires`` timestamp so Chromium keeps them across browser restarts.
        """
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        fallback_exp = time.time() + max(1, int(ttl_days)) * 86400.0 if persist_session_cookies else 0.0
        for c in self.session.cookies:
            name = str(c.name)
            domain = (c.domain or "").strip() or ".wanmei.com"
            if name.lower() in ("showlogon", "logon") and domain.lstrip(".").lower().endswith("wanmei.com"):
                domain = ".wanmei.com"
            path = c.path or "/"
            dedup_key = (name, domain, path)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            entry: dict[str, Any] = {
                "name": name,
                "value": str(c.value or ""),
                "domain": domain,
                "path": path,
                "secure": bool(c.secure),
                "httpOnly": bool(getattr(c, "_rest", {}).get("HttpOnly") or getattr(c, "_rest", {}).get("httponly")),
            }
            exp_set = False
            if c.expires is not None:
                try:
                    exp = float(c.expires)
                    if exp > 0:
                        entry["expires"] = exp
                        exp_set = True
                except (TypeError, ValueError):
                    pass
            if not exp_set and persist_session_cookies and fallback_exp > 0:
                entry["expires"] = fallback_exp
            out.append(entry)
        return out

    @staticmethod
    def _extract_uid_from_cookies(cookies: list[dict[str, Any]]) -> str:
        """Decode UID from ``showLogon`` cookie (format: ``base64(uid)|base64(user)|base64(token)``)."""
        from urllib.parse import unquote

        for c in cookies:
            if c.get("name") == "showLogon" and c.get("value"):
                try:
                    raw = unquote(str(c["value"]))
                    first = raw.split("|", 1)[0]
                    pad_len = (-len(first)) % 4
                    return base64.b64decode(first + ("=" * pad_len)).decode("utf-8", errors="ignore").strip()
                except Exception:
                    return ""
        return ""


@dataclass
class WanmeiPassportSession:
    session_id: str
    client: WanmeiPassportClient
    area_codes: list[dict[str, Any]]
    cap_ticket: str
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    last_sms_sent_at: float = 0.0
    phone_masked: str = ""

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at

    @property
    def sms_countdown(self) -> int:
        if self.last_sms_sent_at <= 0:
            return 0
        rem = int(round(60.0 - (time.time() - self.last_sms_sent_at)))
        return max(0, rem)


class WanmeiPassportSessionStore:
    """Thread-safe short-lived store for direct Wanmei Passport SMS login sessions."""

    def __init__(self, *, ttl_seconds: float = 600.0, maxsize: int = 32):
        self._lock = threading.RLock()
        self._ttl = max(60.0, float(ttl_seconds))
        self._maxsize = max(1, int(maxsize))
        self._sessions: dict[str, WanmeiPassportSession] = {}

    @staticmethod
    def _close_session(sess: WanmeiPassportSession | None) -> None:
        if sess is None:
            return
        client = getattr(sess, "client", None)
        http_session = getattr(client, "session", None)
        if http_session is not None:
            try:
                http_session.close()
            except Exception:
                pass

    def _cleanup_locked(self) -> None:
        now = time.time()
        stale = [sid for sid, sess in self._sessions.items() if now >= sess.expires_at]
        for sid in stale:
            self._close_session(self._sessions.pop(sid, None))

    def prepare(self, session_id: str = "") -> WanmeiPassportSession:
        with self._lock:
            self._cleanup_locked()
            existing = self._sessions.get(session_id) if session_id else None
            if existing is not None and not existing.is_expired:
                existing.cap_ticket = existing.client.get_cap_ticket()
                existing.expires_at = time.time() + self._ttl
                return existing

        client = WanmeiPassportClient()
        try:
            area_codes = client.get_area_codes()
            cap_ticket = client.get_cap_ticket()
        except BaseException:
            client.close()
            raise
        sid = secrets.token_urlsafe(16)
        now = time.time()
        sess = WanmeiPassportSession(
            session_id=sid,
            client=client,
            area_codes=area_codes,
            cap_ticket=cap_ticket,
            created_at=now,
            expires_at=now + self._ttl,
        )
        with self._lock:
            self._cleanup_locked()
            while len(self._sessions) >= self._maxsize:
                oldest = min(self._sessions, key=lambda k: self._sessions[k].created_at)
                self._close_session(self._sessions.pop(oldest, None))
            self._sessions[sid] = sess
        return sess

    def get(self, session_id: str) -> WanmeiPassportSession | None:
        if not session_id:
            return None
        with self._lock:
            self._cleanup_locked()
            sess = self._sessions.get(session_id)
            if sess is None or sess.is_expired:
                self._close_session(self._sessions.pop(session_id, None))
                return None
            return sess

    def remove(self, session_id: str) -> None:
        with self._lock:
            self._close_session(self._sessions.pop(session_id, None))
