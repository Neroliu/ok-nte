"""Multi-channel notification dispatcher for OK-NTE headless cloud events.

Supports:
- OK-NTE built-in notification bus (when available)
- Generic JSON Webhook (with custom headers)
- Feishu (Lark), DingTalk, WeCom (Enterprise WeChat), Bark, PushPlus, ServerChan, Telegram
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

logger = logging.getLogger("headless_cloud.notifier")


class CloudNotifier:
    """Sends maintenance, login-required, and task status alerts with cooldown throttling."""

    def __init__(self, notify_config: dict[str, Any] | None = None):
        self._config: dict[str, Any] = dict(notify_config or {})
        self._last_sent: dict[str, float] = {}

    def update_config(self, notify_config: dict[str, Any]) -> None:
        self._config = dict(notify_config or {})

    def _should_send(self, event: str, force: bool = False) -> bool:
        if force:
            return True
        if not self._config.get("enabled", True):
            return False
        event_flags = {
            "server_maintenance": "on_maintenance",
            "login_required": "on_login_required",
            "task_finish": "on_task_finish",
            "task_error": "on_task_error",
        }
        flag = event_flags.get(event)
        if flag is not None and not self._config.get(flag, True):
            return False
        cooldown = float(self._config.get("cooldown_seconds", 300) or 0)
        last = self._last_sent.get(event, 0.0)
        if cooldown > 0 and (time.monotonic() - last) < cooldown:
            logger.debug("Notification '%s' suppressed by cooldown (%ss).", event, cooldown)
            return False
        return True

    def notify(
        self,
        event: str,
        title: str,
        message: str,
        *,
        detail: str = "",
        account_tag: str = "default",
        screenshot_path: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """Dispatch notification to OK-NTE bus and configured external webhook."""
        if not self._should_send(event, force=force):
            return {"sent": False, "reason": "disabled_or_cooldown"}

        self._last_sent[event] = time.monotonic()
        timestamp = datetime.now().isoformat(timespec="seconds")
        body_text = message if not detail else f"{message}\n\n详情：{detail}"

        ok_emitted = self._emit_ok_notification(f"[{title}] {message}", is_error=event != "task_finish")

        channel = (self._config.get("type") or "webhook").strip().lower()
        webhook_result = self._send_external(
            channel=channel,
            event=event,
            title=title,
            message=body_text,
            account_tag=account_tag,
            timestamp=timestamp,
            screenshot_path=screenshot_path,
        )
        return {
            "sent": bool(ok_emitted or webhook_result.get("ok")),
            "ok_bus": ok_emitted,
            "external": webhook_result,
            "timestamp": timestamp,
        }

    def send_test(self) -> dict[str, Any]:
        return self.notify(
            "test",
            "OK-NTE Headless 测试通知",
            "如果你收到这条消息，说明《异环云游戏》通知通道配置正常。",
            force=True,
        )

    @staticmethod
    def _emit_ok_notification(text: str, is_error: bool = False) -> bool:
        try:
            from ok.core.notifications import alert_error, alert_info

            if is_error:
                alert_error(text, tray=True)
            else:
                alert_info(text, tray=True)
            return True
        except Exception:
            return False

    def _send_external(
        self,
        *,
        channel: str,
        event: str,
        title: str,
        message: str,
        account_tag: str,
        timestamp: str,
        screenshot_path: str,
    ) -> dict[str, Any]:
        url = (self._config.get("webhook_url") or "").strip()
        if channel == "telegram":
            bot_token = (self._config.get("telegram_bot_token") or "").strip()
            chat_id = (self._config.get("telegram_chat_id") or "").strip()
            if not bot_token or not chat_id:
                return {"ok": False, "reason": "telegram_not_configured"}
            tg_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": f"【{title}】\n账号：{account_tag}\n时间：{timestamp}\n{message}",
            }
            return self._http_post_json(tg_url, payload)

        if not url:
            return {"ok": False, "reason": "webhook_url_empty"}

        full_text = f"【{title}】\n账号：{account_tag}\n时间：{timestamp}\n{message}"
        headers = dict(self._config.get("headers") or {})

        if channel == "feishu":
            payload = {"msg_type": "text", "content": {"text": full_text}}
            return self._http_post_json(url, payload, headers=headers)
        if channel == "dingtalk":
            payload = {"msgtype": "text", "text": {"content": full_text}}
            return self._http_post_json(url, payload, headers=headers)
        if channel == "wecom":
            payload = {"msgtype": "text", "text": {"content": full_text}}
            return self._http_post_json(url, payload, headers=headers)
        if channel == "bark":
            payload = {"title": title, "body": f"[{account_tag}] {message}"}
            return self._http_post_json(url, payload, headers=headers)
        if channel == "pushplus":
            payload = {"title": title, "content": full_text}
            return self._http_post_json(url, payload, headers=headers)
        if channel == "serverchan":
            payload = {"title": title, "desp": full_text}
            return self._http_post_json(url, payload, headers=headers)

        payload = {
            "event": event,
            "title": title,
            "message": message,
            "account_tag": account_tag,
            "timestamp": timestamp,
            "screenshot_path": screenshot_path,
        }
        return self._http_post_json(url, payload, headers=headers)

    @staticmethod
    def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
        req_headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "OK-NTE-Headless/1.0"}
        if headers:
            req_headers.update(headers)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode("utf-8", errors="replace")[:500]
                return {"ok": 200 <= resp.status < 300, "status": resp.status, "body": body}
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:500] if e.fp else str(e)
            logger.warning("Notification HTTP error (%s): %s", e.code, body)
            return {"ok": False, "status": e.code, "error": body}
        except Exception as e:
            logger.warning("Notification send failed: %s", e)
            return {"ok": False, "error": str(e)}
