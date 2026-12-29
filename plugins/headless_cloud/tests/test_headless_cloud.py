"""Comprehensive unit tests for OK-NTE (ok-nte / 异环) headless cloud plugin."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from plugins.headless_cloud.win32_compat import install_win32_compat

install_win32_compat()

from plugins.headless_cloud import EXIT_OK
from plugins.headless_cloud.browser_interaction import NteBrowserInteraction
from plugins.headless_cloud.config_overlay import (
    DEFAULT_CLOUD_URL,
    PluginSettingsStore,
    build_headless_ok_config,
)
from plugins.headless_cloud.hooks import install_hooks, uninstall_hooks
from plugins.headless_cloud.runtime import HeadlessRuntime
from plugins.headless_cloud.server import HeadlessApiService
from plugins.headless_cloud.wanmei_cloud import WanmeiCloudManager, _extract_queue_info


class _FakeCapture:
    def __init__(self) -> None:
        self._connected = True
        self.width = 1920
        self.height = 1080
        self.url = DEFAULT_CLOUD_URL
        self.text = "《异环云游戏》 UID: 10086 免费时长 600分钟 进入游戏 退出登录"
        self.has_stream = False
        self.auth = {
            "has_token": True,
            "has_sdk_token": False,
            "cuid": "",
            "cookie_keys": ["showLogon"],
            "storage_keys": [],
        }
        self.dom: dict[str, Any] = {
            "login_after_visible": True,
            "login_before_visible": False,
            "pop_login_visible": False,
            "uid": "10086",
            "has_show_logon": True,
            "has_sec_code": True,
            "clause_agreed": True,
            "sms_countdown": 0,
            "code_btn_text": "获取验证码",
            "first_login_visible": False,
            "node_popup_visible": False,
            "consume_popup_visible": False,
            "enter_popup_visible": False,
            "game_loading_visible": False,
            "game_container_visible": False,
            "queue": {"visible": False, "rank": "", "queuesize": "", "estimate": "", "node": "", "text": ""},
        }
        self.clicks: list[tuple[float, float, str]] = []
        self.deltas: list[tuple[int, int]] = []
        self.drags: list[tuple[float, float, float, float]] = []
        self.keys: list[tuple[str, str]] = []
        self.focused: int = 0
        self.injected_cookies: list[dict[str, Any]] = []
        self._last_http_error: tuple[int, str, float] | None = None
        self._last_dialog_message: str = ""
        self.captcha_present = False
        self.account_tag = "default"
        self.closed_count = 0

    def connected(self) -> bool:
        return self._connected

    def close(self) -> None:
        self._connected = False
        self.closed_count += 1

    def get_current_url(self) -> str:
        return self.url

    def get_visible_text(self) -> str:
        return self.text

    def has_live_webrtc_video(self) -> bool:
        return self.has_stream

    def get_auth_signals(self) -> dict[str, Any]:
        return dict(self.auth)

    def focus_game_surface(self) -> bool:
        self.focused += 1
        return True

    def capture_jpeg(self, quality: int = 70, width: int | None = None) -> bytes:
        return b"\xff\xd8\xff\xe0FAKEJPEG"

    def capture_png(self) -> bytes:
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, format="PNG")
        return buf.getvalue()

    def capture_clip_png(self, x: float, y: float, width: float, height: float) -> bytes:
        return self.capture_png()

    def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        self.clicks.append((x, y, button))
        return True

    def remote_pointer(self, action: str, x: float, y: float, button: str = "left") -> bool:
        self.clicks.append((x, y, f"{action}:{button}"))
        return True

    def remote_drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 350,
        steps: int = 16,
        button: str = "left",
    ) -> bool:
        self.drags.append((x1, y1, x2, y2))
        return True

    def remote_mouse_delta(self, dx: int, dy: int, steps: int = 5, delay: float = 0.005) -> bool:
        self.deltas.append((dx, dy))
        return True

    def remote_key(self, key: str, action: str = "press", delay_ms: int = 30) -> bool:
        self.keys.append((key, action))
        return True

    def remote_type_text(self, text: str, delay_ms: int = 20) -> bool:
        return True

    def reload_page(self) -> bool:
        return True

    def goto_url(self, url: str) -> bool:
        self.url = url
        return True

    def export_storage_state(self) -> dict[str, Any]:
        return {"cookies": [{"name": "showLogon", "value": "demo"}], "origins": []}

    def inject_storage_session(
        self,
        local_storage: dict[str, Any] | None = None,
        cookies: list[dict[str, Any]] | None = None,
        *,
        reload: bool = True,
    ) -> dict[str, Any]:
        self.injected_cookies = list(cookies or [])
        if any(c.get("name") == "showLogon" for c in self.injected_cookies):
            self.dom["login_after_visible"] = True
            self.dom["login_before_visible"] = False
            self.dom["pop_login_visible"] = False
            self.dom["has_show_logon"] = True
            self.auth["has_token"] = True
        return {"ok": True, "reloaded": bool(reload)}

    def evaluate_js(self, script: str, arg: Any = None) -> Any:
        if "login_after_visible" in script:
            return dict(self.dom)
        if "phone-code-btn" in script:
            self.dom["sms_countdown"] = 58
            return True
        if "login-submit" in script:
            return True
        if "pop-login" in script:
            self.dom["pop_login_visible"] = True
            return True
        return True

    def evaluate_all_frames(self, script: str, arg: Any = None) -> list[dict[str, Any]]:
        if "innerText" in script:
            return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": self.text}]
        if "qrHints" in script:
            return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": None}]
        if "getBoundingClientRect" in script and isinstance(arg, list):
            if self.captcha_present:
                return [
                    {
                        "url": self.url,
                        "is_main": True,
                        "offset": [0, 0],
                        "result": {"selector": ".sliderImgBox-sec", "x": 200, "y": 150, "width": 320, "height": 220},
                    }
                ]
            return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": None}]
        return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": {"clicked": True, "label": "进入游戏"}}]

    def has_visible_selector_in_frames(self, selectors: Any, **kwargs: Any) -> dict[str, Any]:
        return {"found": bool(self.dom.get("pop_login_visible")), "selector": "#login-phone-input", "frame_url": self.url}

    def find_frame_and_fill(self, selectors: Any, value: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "selector": "#login-phone-input", "frame_url": self.url}

    def find_frame_and_click(self, selectors: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "clicked": True, "already_checked": False, "selector": "checkbox", "frame_url": self.url}


def test_settings_overlay_and_env_overrides(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OKNTE_PORT", "5097")
    monkeypatch.setenv("OKNTE_CDP_URL", "http://127.0.0.1:9222")
    monkeypatch.setenv("OKNTE_PROFILE_ROOT", str(tmp_path / "profiles"))
    monkeypatch.setenv("OKNTE_ISOLATE_TASK_WORKER", "false")

    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    cfg = store.get()
    assert cfg["server"]["port"] == 5097
    assert cfg["cloud"]["cdp_url"] == "http://127.0.0.1:9222"
    assert cfg["cloud"]["profile_root"] == str(tmp_path / "profiles")
    assert cfg["cloud"]["isolate_task_worker"] is False
    assert cfg["scheduler"]["tasks"] == ["DailyRoutineTask"]

    base_ok_cfg = {
        "use_gui": True,
        "gui": {"type": "qt"},
        "windows": {"exe": ["NTEGame.exe"]},
        "custom_tabs": [["src.ui.DailyRoutineTab", "DailyRoutineTab"]],
        "ocr": {"default": {"lib": "onnxocr", "params": {"use_openvino": True, "use_npu": True}}},
        "browser": {"url": DEFAULT_CLOUD_URL, "resolution": (1280, 720)},
    }
    headless_cfg = build_headless_ok_config(base_ok_cfg, cfg)
    assert headless_cfg["use_gui"] is False
    assert "gui" not in headless_cfg
    assert "windows" not in headless_cfg
    assert "custom_tabs" not in headless_cfg
    assert headless_cfg["browser"]["url"] == DEFAULT_CLOUD_URL
    assert headless_cfg["browser"]["resolution"] == (1920, 1080)
    assert headless_cfg["browser"]["cdp_url"] == "http://127.0.0.1:9222"
    assert headless_cfg["ocr"]["default"]["params"]["use_npu"] is False


def test_wanmei_cloud_state_machine_and_login(tmp_path: Path):
    cap = _FakeCapture()
    store = PluginSettingsStore(path=tmp_path / "headless_cloud.json")
    mgr = WanmeiCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # 1. Logged-in lobby
    st = mgr.inspect_state()
    assert st["state"] == "logged_in_lobby"
    assert st["uid"] == "10086"
    assert st["logged_in"] is True

    # 2. Queue detection (DOM & text)
    cap.dom["queue"] = {
        "visible": True,
        "rank": "8",
        "queuesize": "40",
        "estimate": "2",
        "node": "华东节点",
        "text": "目前正排在第 8 / 40 名 预计等待 > 2分钟",
    }
    st_q = mgr.inspect_state()
    assert st_q["state"] == "in_queue"
    assert st_q["queue"]["position"] == 8
    assert st_q["queue"]["total"] == 40
    assert _extract_queue_info("目前正排在第 3 / 20 名 预计等待 > 1分钟")["position"] == 3

    # 3. Maintenance detection
    cap.dom["queue"]["visible"] = False
    cap.text = "云·异环服务器维护中，预计开放时间 18:00"
    st_m = mgr.inspect_state()
    assert st_m["state"] == "maintenance"
    assert mgr.maintenance_info is not None

    # 4. Live game stream takes precedence
    mgr.reset_maintenance()
    cap.text = ""
    cap.has_stream = True
    st_g = mgr.inspect_state()
    assert st_g["state"] == "in_game"

    # 5. Need login + captcha + SMS login
    cap.has_stream = False
    cap.auth["has_token"] = False
    cap.dom["login_after_visible"] = False
    cap.dom["login_before_visible"] = True
    cap.dom["has_show_logon"] = False
    cap.dom["pop_login_visible"] = True
    cap.text = "请输入手机号 获取验证码 完美世界游戏用户协议"
    st_l = mgr.inspect_state()
    assert st_l["state"] == "need_login"

    cap.captcha_present = True
    c_img = mgr.login_get_captcha_image()
    assert c_img and c_img.startswith(b"\x89PNG")
    inter_drag = mgr.login_interact_captcha(
        "drag",
        {"x1": 10, "y1": 20, "x2": 180, "y2": 20, "relative_to_box": True},
        wait_after=0,
    )
    assert inter_drag["stage"] == "captcha_still_required"
    assert cap.drags == [(210.0, 170.0, 380.0, 170.0)]

    # Multi-point clicks (OK-WW / CloudGameUID protocol)
    cap.captcha_present = False
    inter_clicks = mgr.login_interact_captcha(
        "clicks",
        {"points": [{"x": 50, "y": 60}, {"x": 120, "y": 90}]},
        wait_after=0,
    )
    assert inter_clicks["ok"] is True
    assert cap.clicks[-2:] == [(50.0, 60.0, "left"), (120.0, 90.0, "left")]

    # Invalid phone & code checks (OK-WW strict contract)
    bad_phone = mgr.login_input_phone("123")
    assert bad_phone["ok"] is False and bad_phone["stage"] == "invalid_phone"
    bad_code = mgr.login_input_code("ab")
    assert bad_code["ok"] is False and bad_code["stage"] == "invalid_code"

    phone_res = mgr.login_input_phone("13800138000", agree=True)
    assert phone_res["ok"] is True
    assert phone_res["stage"] == "phone_filled"
    assert phone_res["phone_masked"] == "138****8000"
    send_res = mgr.login_send_code(timeout=1.0, poll_interval=0.1)
    assert send_res["ok"] is True
    assert send_res["stage"] == "code_sent"
    assert send_res["sms_countdown"] == 58


def test_nteuid_style_wanmei_passport_login_and_cookie_injection(tmp_path: Path, monkeypatch):
    import base64
    from plugins.headless_cloud.wanmei_auth import WanmeiPassportClient, rsa_oaep_encrypt

    # RSA-OAEP encryption matches official wmpoplogin public key
    enc = rsa_oaep_encrypt("13800138000")
    assert len(base64.b64decode(enc)) == 128

    uid_b64 = base64.b64encode(b"20268888").decode("ascii")
    show_logon_val = f"{uid_b64}|dXNlcg==|dG9rZW4="

    def fake_get_area_codes(self):
        return [{"areaCodeId": 1, "areaCode": "86", "areaName": "中国内地"}]

    def fake_get_cap_ticket(self):
        return "ticket-abc-123"

    def fake_send_sms(self, *, phone, cap_ticket, sec_code, area_code_id=1, app_id="20047"):
        assert phone == "13800138000"
        assert cap_ticket == "ticket-abc-123"
        assert sec_code == "sec-xyz"
        return {"code": 0, "message": "ok"}

    def fake_login_by_sms(self, *, phone, sms_code, cap_ticket, sec_code, area_code_id=1, app_id="20047"):
        assert sms_code == "654321"
        cookies = [
            {"name": "showLogon", "value": show_logon_val, "domain": ".wanmei.com", "path": "/", "secure": True, "httpOnly": False},
            {"name": "logon", "value": "cookie-secret", "domain": ".wanmei.com", "path": "/", "secure": True, "httpOnly": True},
        ]
        return {
            "result": {},
            "cookies": cookies,
            "cookie_names": ["showLogon", "logon"],
            "uid": WanmeiPassportClient._extract_uid_from_cookies(cookies),
        }

    monkeypatch.setattr(WanmeiPassportClient, "get_area_codes", fake_get_area_codes)
    monkeypatch.setattr(WanmeiPassportClient, "get_cap_ticket", fake_get_cap_ticket)
    monkeypatch.setattr(WanmeiPassportClient, "send_sms_code", fake_send_sms)
    monkeypatch.setattr(WanmeiPassportClient, "login_by_sms", fake_login_by_sms)

    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    cap = _FakeCapture()
    cap.dom["login_after_visible"] = False
    cap.dom["login_before_visible"] = True
    cap.dom["has_show_logon"] = False
    cap.dom["uid"] = ""
    cap.auth["has_token"] = False
    rt._browser_capture = cap  # type: ignore[assignment]

    svc = HeadlessApiService(rt, access_token="tok")
    hdr = "Bearer tok"

    code, prep = svc.handle_json("POST", "/api/cloudgame/login/wanmei/prepare", body={}, auth_header=hdr)
    assert code == 200 and prep["success"] is True
    sid = prep["data"]["session_id"]
    assert prep["data"]["cap_ticket"] == "ticket-abc-123"
    assert prep["data"]["app_id"] == "20047"

    code, sent = svc.handle_json(
        "POST",
        "/api/cloudgame/login/wanmei/sms/send",
        body={"session_id": sid, "area_code_id": 1, "phone": "13800138000", "cap_ticket": "ticket-abc-123", "sec_code": "sec-xyz"},
        auth_header=hdr,
    )
    assert code == 200 and sent["data"]["stage"] == "code_sent"
    assert sent["data"]["sms_countdown"] == 60

    code, sub = svc.handle_json(
        "POST",
        "/api/cloudgame/login/wanmei/submit",
        body={
            "session_id": sid,
            "area_code_id": 1,
            "phone": "13800138000",
            "sms_code": "654321",
            "cap_ticket": "ticket-abc-123",
            "sec_code": "sec-xyz",
            "account_tag": "main",
        },
        auth_header=hdr,
    )
    assert code == 200 and sub["success"] is True
    assert sub["data"]["logged_in"] is True
    assert sub["data"]["uid"] == "20268888"
    assert sub["data"]["cookies_injected"] is True
    assert any(c["name"] == "logon" for c in cap.injected_cookies)


def test_nte_hooks_route_mouse_delta_and_foreground():
    cap = _FakeCapture()
    try:
        res = install_hooks(capture_getter=lambda: cap)
        assert res["nte_mouse_delta"] is True
        assert res["nte_foreground"] is True

        from src.tasks.BaseNTETask import BaseNTETask
        from src.tasks.mixin.OgMixin import OgMixin

        dummy = object.__new__(BaseNTETask)
        assert BaseNTETask.move_mouse_relative(dummy, 90, -25) is True
        assert cap.deltas == [(90, -25)]
        assert OgMixin.is_foreground(dummy) is True
        OgMixin.bring_to_front(dummy, after_sleep=0)
        assert cap.focused == 1

        inter = NteBrowserInteraction(cap)
        assert inter.move_mouse_relative(15, 5) is True
        assert cap.deltas[-1] == (15, 5)
        assert inter.operate(lambda: "ok") == "ok"
    finally:
        uninstall_hooks()


def test_http_api_service_endpoints(tmp_path: Path):
    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    cap = _FakeCapture()
    rt._browser_capture = cap  # type: ignore[assignment]

    svc = HeadlessApiService(rt, access_token="test-secret")

    # Health & OpenAPI are unauthenticated
    code, body = svc.handle_json("GET", "/api/health")
    assert code == 200 and body["data"]["game"] == "oknte"

    code, spec = svc.handle_json("GET", "/openapi.json")
    assert code == 200 and "/api/cloudgame/login/code/send" in spec["paths"]

    # Unauthorized rejected
    code, _ = svc.handle_json("GET", "/api/tasks")
    assert code == 401

    hdr = "Bearer test-secret"
    code, tasks_resp = svc.handle_json("GET", "/api/tasks", auth_header=hdr)
    assert code == 200
    by_cls = {t["class_name"]: t for t in tasks_resp["data"]}
    assert "DailyRoutineTask" in by_cls
    assert by_cls["DailyRoutineTask"]["visible"] is True

    code, cfg_resp = svc.handle_json("GET", "/api/tasks/DailyRoutineTask/config", auth_header=hdr)
    assert code == 200 and cfg_resp["data"]["class_name"] == "DailyRoutineTask"

    code, gcfg_resp = svc.handle_json("GET", "/api/global-configs", auth_header=hdr)
    assert code == 200 and any(g["key"] == "Game Hotkey Config" for g in gcfg_resp["data"])

    code, ops_resp = svc.handle_json("GET", "/api/operator/list", auth_header=hdr)
    assert code == 200 and "mouse_delta" in ops_resp["data"]

    code, delta_resp = svc.handle_json(
        "POST",
        "/api/operator/call",
        body={"method": "mouse_delta", "params": {"dx": 50, "dy": -10}},
        auth_header=hdr,
    )
    assert code == 200 and delta_resp["success"] is True
    assert cap.deltas == [(50, -10)]

    st, shot_bytes, media = svc.get_screenshot_bytes()
    assert st == 200 and media == "image/jpeg" and shot_bytes.startswith(b"\xff\xd8")
    assert EXIT_OK == 0


def test_review_regressions_settings_catalog_and_wanmei_cookies(tmp_path: Path, monkeypatch):
    import base64
    from plugins.headless_cloud.task_catalog import _infer_field_type
    from plugins.headless_cloud.wanmei_auth import WanmeiPassportClient

    # 1. HeadlessRuntime defaults settings_path inside configs_dir when omitted
    custom_cfg_dir = tmp_path / "custom_configs"
    rt = HeadlessRuntime(configs_dir=custom_cfg_dir, logs_dir=tmp_path / "logs")
    assert rt.settings_store.path == custom_cfg_dir / "headless_cloud.json"

    # 2. DailyRoutineTask exposes structured Routine Items (never flat string list)
    #    and AnomalyTask exposes setup_config fields + normalized sub_configs + min/max
    dr_detail = rt.get_task_config("DailyRoutineTask")
    dr_fields = {f["key"]: f for f in dr_detail["fields"]}
    assert "Routine Items" in dr_fields
    assert dr_fields["Routine Items"]["kind"] == "routine_items"
    assert "daily_anomaly" in dr_fields["Routine Items"]["routine_meta"]
    assert dr_fields["Routine Items"]["routine_meta"]["daily_anomaly"]["exclusive_group"] == "daily_anomaly"

    # Round-trip update preserves list[dict] without corruption
    updated_items = [
        {"id": "daily_anomaly", "enabled": False},
        {"id": "daily_anomaly_hunter", "enabled": True},
        {"id": "daily_claim", "enabled": True},
    ]
    saved = rt.update_task_config("DailyRoutineTask", {"Routine Items": updated_items})
    assert saved["config"]["Routine Items"] == updated_items

    # Generic dict / list[dict] inferred as json (never comma-joined "[object Object]")
    assert _infer_field_type({"a": 1}, None) == ("json", "json")
    assert _infer_field_type([{"x": 1}], None) == ("json", "json")

    # AnomalyTask setup_config introspection works before OK() init
    anom_detail = rt.get_task_config("AnomalyTask")
    anom_fields = {f["key"]: f for f in anom_detail["fields"]}
    assert "任务类型" in anom_fields
    assert anom_fields["任务类型"]["kind"] == "select"
    assert isinstance(anom_fields["任务类型"]["sub_configs"]["经验与甲硬币"], list)
    assert anom_fields["异能材料序号"]["minimum"] == 1
    assert anom_fields["异能材料序号"]["maximum"] == 5

    # 3. WanmeiPassportClient normalizes host-only id.wanmei.com SSO cookies to .wanmei.com
    client = WanmeiPassportClient()
    uid_b64 = base64.b64encode(b"998877").decode("ascii")
    client.session.cookies.set("showLogon", f"{uid_b64}|dQ==|dA==", domain="id.wanmei.com", path="/")
    client.session.cookies.set("logon", "secret-val", domain="id.wanmei.com", path="/")
    exported = {c["name"]: c for c in client.export_playwright_cookies()}
    assert exported["showLogon"]["domain"] == ".wanmei.com"
    assert exported["logon"]["domain"] == ".wanmei.com"

    # 4. wanmei_login_submit navigates away from about:blank (shared CDP parked tab) to cloud URL
    monkeypatch.setattr(WanmeiPassportClient, "get_area_codes", lambda self: [{"areaCodeId": 1, "areaCode": "86", "areaName": "中国内地"}])
    monkeypatch.setattr(WanmeiPassportClient, "get_cap_ticket", lambda self: "t-blank")
    monkeypatch.setattr(
        WanmeiPassportClient,
        "login_by_sms",
        lambda self, **kw: {
            "result": {},
            "cookies": [
                {"name": "showLogon", "value": f"{uid_b64}|dQ==|dA==", "domain": ".wanmei.com", "path": "/", "secure": True, "httpOnly": False},
                {"name": "logon", "value": "secret-val", "domain": ".wanmei.com", "path": "/", "secure": True, "httpOnly": True},
            ],
            "cookie_names": ["showLogon", "logon"],
            "uid": "998877",
        },
    )
    cap = _FakeCapture()
    cap.url = "about:blank"
    cap.dom["login_after_visible"] = False
    cap.dom["login_before_visible"] = True
    cap.dom["has_show_logon"] = False
    cap.auth["has_token"] = False
    rt._browser_capture = cap  # type: ignore[assignment]

    prep = rt.cloud.wanmei_login_prepare()
    sub = rt.cloud.wanmei_login_submit(
        session_id=prep["session_id"],
        phone="13800138000",
        sms_code="123456",
        cap_ticket="t-blank",
        sec_code="sec-ok",
    )
    assert sub["ok"] is True and sub["logged_in"] is True
    assert cap.url == DEFAULT_CLOUD_URL


def test_phase2_audit_fixes(tmp_path: Path, monkeypatch):
    import time
    from plugins.headless_cloud import CloudLoginRequiredError, EXIT_ERROR, EXIT_LOGIN_REQUIRED
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod, sanitize_account_tag
    from plugins.headless_cloud.hooks import apply_user_data_dir_override
    from plugins.headless_cloud.llm_vision import LlmVision, LlmVisionResult
    from plugins.headless_cloud.server import create_starlette_app

    # 1. Unified ASCII [A-Za-z0-9_-] account_tag sanitization
    assert sanitize_account_tag("user.1@mail") == "user_1_mail"
    assert sanitize_account_tag("___acc-01___") == "acc-01"
    assert sanitize_account_tag("测试账号") == "default"
    assert sanitize_account_tag("") == "default"

    # 2. HeadlessBrowserCaptureMethod exposes has_live_webrtc_video (and WanmeiCloudManager calls it)
    assert hasattr(HeadlessBrowserCaptureMethod, "has_live_webrtc_video")

    # 3. Tuple _last_http_error maintenance detection (recent triggers; stale >60s ignored)
    cap = _FakeCapture()
    store = PluginSettingsStore(path=tmp_path / "m_settings.json")
    mgr = WanmeiCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )
    cap._last_http_error = (503, DEFAULT_CLOUD_URL, time.monotonic() - 120.0)
    assert mgr.check_web_maintenance(confirm=False) is None
    cap._last_http_error = (503, DEFAULT_CLOUD_URL, time.monotonic())
    detail = mgr.check_web_maintenance(confirm=False)
    assert detail is not None and "HTTP 503" in detail

    # 4. Orchestration env overrides stay memory-only & explicit empty OKNTE_CDP_URL disables stale disk cdp_url
    cfg_path = tmp_path / "env_test" / "headless_cloud.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    # Simulate an older file with stale cdp_url already on disk
    cfg_path.write_text(
        json.dumps({"cloud": {"cdp_url": "http://127.0.0.1:9222", "isolate_task_worker": False}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("OKNTE_CDP_URL", "http://127.0.0.1:9333")
    monkeypatch.setenv("OKNTE_ISOLATE_TASK_WORKER", "false")
    monkeypatch.setenv("OKNTE_PORT", "15099")
    monkeypatch.setenv("OKNTE_PROFILE_ROOT", str(tmp_path / "prof"))

    s1 = PluginSettingsStore(path=cfg_path)
    assert s1.get()["cloud"]["cdp_url"] == "http://127.0.0.1:9333"
    assert s1.get()["server"]["port"] == 15099
    # Updating unrelated settings must NOT persist env-overridden port / cdp_url / profile_root
    s1.update({"notify": {"enabled": False}, "cloud": {"account_tag": "acc1", "cdp_url": "http://127.0.0.1:9333"}})
    raw_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw_disk["server"]["port"] == 5077
    assert raw_disk["cloud"]["cdp_url"] == "http://127.0.0.1:9222"  # untouched by env overlay
    assert raw_disk["cloud"]["account_tag"] == "acc1"

    # Switching to exclusive mode sets OKNTE_CDP_URL="" -> overrides stale disk cdp_url
    monkeypatch.setenv("OKNTE_CDP_URL", "")
    monkeypatch.setenv("CGM_BROWSER_CDP_URL", "http://127.0.0.1:9222")
    s2 = PluginSettingsStore(path=cfg_path)
    assert s2.get()["cloud"]["cdp_url"] == ""
    built_excl = build_headless_ok_config({"browser": {}}, s2.get())
    assert built_excl["browser"]["cdp_url"] == ""
    import threading
    hb_cfg = HeadlessBrowserCaptureMethod({"cdp_url": ""}, threading.Event())
    try:
        assert hb_cfg.cdp_url == ""
    finally:
        hb_cfg.close()
    hb_env = HeadlessBrowserCaptureMethod({}, threading.Event())
    try:
        assert hb_env.cdp_url == ""
    finally:
        hb_env.close()
    monkeypatch.delenv("OKNTE_CDP_URL", raising=False)
    monkeypatch.delenv("CGM_BROWSER_CDP_URL", raising=False)
    monkeypatch.delenv("OKNTE_ISOLATE_TASK_WORKER", raising=False)
    monkeypatch.delenv("OKNTE_PORT", raising=False)
    monkeypatch.delenv("OKNTE_PROFILE_ROOT", raising=False)

    # 5. Early OKNTE_USER_DATA_DIR override & llm_vision.debug_dir inside logs_dir
    ud_dir = tmp_path / "isolated_user_data"
    monkeypatch.setenv("OKNTE_USER_DATA_DIR", str(ud_dir))
    assert apply_user_data_dir_override() is True
    import src.runtime.paths as nte_paths
    assert nte_paths.USER_DATA_DIR == ud_dir.resolve()

    rt = HeadlessRuntime(configs_dir=tmp_path / "rt_cfg", logs_dir=tmp_path / "rt_logs")
    assert rt.llm_vision.debug_dir == (tmp_path / "rt_logs" / "llm_vision")

    # 6. _should_isolate_task_worker stays False in CDP mode even when override=True
    monkeypatch.setenv("OKNTE_CDP_URL", "http://127.0.0.1:9222")
    rt_cdp = HeadlessRuntime(configs_dir=tmp_path / "cdp_cfg", logs_dir=tmp_path / "cdp_logs")
    assert rt_cdp._should_isolate_task_worker(override=True) is False
    monkeypatch.delenv("OKNTE_CDP_URL", raising=False)

    # 7. Browser cleanup on EXIT_LOGIN_REQUIRED & account_tag change closes old capture
    cap1 = _FakeCapture()
    cap1.account_tag = "acc_a"
    rt._browser_capture = cap1  # type: ignore[assignment]
    rt.cloud.enter_game = lambda **kw: (_ for _ in ()).throw(CloudLoginRequiredError("login expired"))  # type: ignore[method-assign]
    rc = rt.run_tasks_blocking(["DailyRoutineTask"], account_tag="acc_a", exit_browser_after=True, notify=False)
    assert rc == EXIT_LOGIN_REQUIRED
    assert cap1.closed_count == 1
    assert rt._browser_capture is None
    assert rt.task_status["running"] is False
    assert rt.task_status["last_exit_code"] == EXIT_LOGIN_REQUIRED
    assert rt.task_status["run_id"]

    # 8. TaskExecutor exception propagation in _execute_single_ok_task
    class _FakeTask:
        name = "BoomTask"
        enabled = True
        info: dict[str, Any] = {}

        def run(self):
            raise RuntimeError("boom inside ok task")

    class _FakeExecutor:
        current_task = None

    class _FakeStartController:
        def do_start(self, task_obj, exit_after=False):
            try:
                task_obj.run()
            except Exception:
                pass
            task_obj.enabled = False
            return True

    class _FakeOk:
        def __init__(self):
            self.task_executor = _FakeExecutor()
            self.headless_app = type("HA", (), {"start_controller": _FakeStartController()})()
            self._task = _FakeTask()

        def get_task(self, _sel):
            return self._task, False

    try:
        rt._execute_single_ok_task(_FakeOk(), "BoomTask")
        assert False, "Expected RuntimeError to propagate from _execute_single_ok_task"
    except RuntimeError as exc:
        assert "boom inside ok task" in str(exc)

    # 9. LLM Vision fallback hook uses to_pixel_box, guards None confidence, enforces budget
    vision = LlmVision(
        base_url="http://127.0.0.1:9/v1",
        model="test-vl",
        is_enabled=True,
        fallback_enabled=True,
        min_confidence=0.7,
        cooldown_seconds=60.0,
        max_calls_per_task=1,
    )
    locate_calls: list[str] = []

    def _fake_locate_by_prompt(prompt: str, shot: Any, *, label: str = ""):
        locate_calls.append(prompt)
        return LlmVisionResult(found=True, box=(0.1, 0.2, 0.3, 0.4), confidence=0.9, reason="ok")

    vision.locate_by_prompt = _fake_locate_by_prompt  # type: ignore[method-assign]
    cap_v = _FakeCapture()
    try:
        install_hooks(llm_vision_getter=lambda: vision, capture_getter=lambda: cap_v)
        from ok.task.task import FindFeature

        dummy_ff = object.__new__(FindFeature)
        dummy_ff._executor = type("Exec", (), {"wait_condition": staticmethod(lambda *a, **kw: None)})()

        # First fallback succeeds and produces pixel Box from normalized (0.1,0.2,0.3,0.4) on 1920x1080
        box = FindFeature.wait_feature(
            dummy_ff,
            "target_btn",
            time_out=1.0,
            raise_if_not_found=True,
        )
        assert box is not None
        assert (box.x, box.y, box.width, box.height) == (192, 216, 384, 216)
        assert len(locate_calls) == 1
        # Second call within cooldown/budget must NOT invoke LLM again
        try:
            FindFeature.wait_feature(
                dummy_ff,
                "target_btn",
                time_out=1.0,
                raise_if_not_found=True,
            )
            assert False, "Expected WaitFailedException when budget exhausted"
        except Exception as err:
            assert type(err).__name__ == "WaitFailedException"
        assert len(locate_calls) == 1
    finally:
        uninstall_hooks()

    # 9b. Account tag switch closes old capture; stop_tasks marks stopped (non-zero, not success)
    cap_old = _FakeCapture()
    cap_old.account_tag = "acc_a"
    rt._browser_capture = cap_old  # type: ignore[assignment]
    created_tags: list[str] = []

    class _FakeBrowserCls(_FakeCapture):
        def __init__(self, cfg, _ev):
            super().__init__()
            self.account_tag = cfg["account_tag"]
            created_tags.append(self.account_tag)

        def start_browser(self):
            self._connected = True

    monkeypatch.setattr("plugins.headless_cloud.runtime.HeadlessBrowserCaptureMethod", _FakeBrowserCls)
    rt.ensure_browser_started(account_tag="acc_b", persist_tag=False)
    assert cap_old.closed_count == 1
    assert created_tags == ["acc_b"]
    assert rt._browser_capture.account_tag == "acc_b"

    # Aborted run via _task_stop_event must NOT report success/exit_code=0
    rt.cloud.enter_game = lambda **kw: (rt._task_stop_event.set() or {"ok": False, "message": "已取消进入游戏"})  # type: ignore[method-assign]
    rc_stop = rt.run_tasks_blocking(["DailyRoutineTask"], account_tag="acc_b", exit_browser_after=True, notify=False)
    assert rc_stop == EXIT_ERROR
    assert rt.task_status["running"] is False
    assert rt.task_status["last_result"] == "stopped"
    assert rt.task_status["last_exit_code"] == EXIT_ERROR

    # 10. Server X-Access-Token auth & numeric query validation (400 instead of 500)
    svc = HeadlessApiService(rt, access_token="sec-123")
    code, _ = svc.handle_json("GET", "/api/backend/logs", query={"limit": "not-a-num"}, x_access_token="sec-123")
    assert code == 400
    code, ok_resp = svc.handle_json("GET", "/api/backend/logs", query={"limit": "10"}, x_access_token="sec-123")
    assert code == 200 and ok_resp["success"] is True

    app = create_starlette_app(rt, access_token="sec-123")
    assert app is not None
    assert EXIT_ERROR == 1


def test_dual_browser_login_cdp_separation(tmp_path: Path, monkeypatch):
    # 1. Memory-only env overlay for OKNTE_LOGIN_CDP_URL / CGM_LOGIN_BROWSER_CDP_URL + explicit empty ""
    cfg_path = tmp_path / "dual_env" / "headless_cloud.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps({"cloud": {"cdp_url": "http://127.0.0.1:9222", "login_cdp_url": "http://127.0.0.1:9999"}}),
        encoding="utf-8",
    )

    monkeypatch.delenv("OKNTE_LOGIN_CDP_URL", raising=False)
    monkeypatch.setenv("CGM_LOGIN_BROWSER_CDP_URL", "http://127.0.0.1:9223")
    s_cgm = PluginSettingsStore(path=cfg_path)
    assert s_cgm.get()["cloud"]["login_cdp_url"] == "http://127.0.0.1:9223"

    # OKNTE_LOGIN_CDP_URL takes precedence and is never persisted on update()
    monkeypatch.setenv("OKNTE_LOGIN_CDP_URL", "http://127.0.0.1:9224")
    s_pref = PluginSettingsStore(path=cfg_path)
    assert s_pref.get()["cloud"]["login_cdp_url"] == "http://127.0.0.1:9224"
    s_pref.update({"cloud": {"account_tag": "u1", "login_cdp_url": "http://127.0.0.1:9224"}})
    disk_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert disk_data["cloud"]["login_cdp_url"] == "http://127.0.0.1:9999"
    assert disk_data["cloud"]["account_tag"] == "u1"

    # Explicit empty OKNTE_LOGIN_CDP_URL="" disables login_cdp_url without falling through to CGM or disk
    monkeypatch.setenv("OKNTE_LOGIN_CDP_URL", "")
    s_empty = PluginSettingsStore(path=cfg_path)
    assert s_empty.get()["cloud"]["login_cdp_url"] == ""

    # 2. Dedicated login vs task browser sessions when login_cdp_url != cdp_url
    monkeypatch.setenv("OKNTE_CDP_URL", "http://127.0.0.1:9222")
    monkeypatch.setenv("OKNTE_LOGIN_CDP_URL", "http://127.0.0.1:9223")
    rt = HeadlessRuntime(configs_dir=tmp_path / "dual_cfg", logs_dir=tmp_path / "dual_logs")
    assert rt.has_dedicated_login_browser() is True
    assert rt.login_cloud is not rt.cloud

    created_captures: list[Any] = []

    class _DualFakeBrowser(_FakeCapture):
        def __init__(self, cfg, _ev):
            super().__init__()
            self.cdp_url = str(cfg.get("cdp_url") or "")
            self.account_tag = str(cfg.get("account_tag") or "default")
            self._connected = False
            created_captures.append(self)

        def start_browser(self):
            self._connected = True

    monkeypatch.setattr("plugins.headless_cloud.runtime.HeadlessBrowserCaptureMethod", _DualFakeBrowser)
    svc = HeadlessApiService(rt, access_token="tok")
    hdr = "Bearer tok"

    # Start task browser (:9222) and login browser (:9223) independently
    code, st_task = svc.handle_json("POST", "/api/cloudgame/start", body={"account_tag": "task_acc"}, auth_header=hdr)
    assert code == 200 and st_task["success"] is True
    assert rt._browser_capture is not None and rt._browser_capture.cdp_url == "http://127.0.0.1:9222"
    assert rt._login_browser_capture is None

    code, st_login = svc.handle_json(
        "POST",
        "/api/cloudgame/start",
        body={"account_tag": "login_acc", "purpose": "login"},
        auth_header=hdr,
    )
    assert code == 200 and st_login["success"] is True
    assert rt._login_browser_capture is not None and rt._login_browser_capture.cdp_url == "http://127.0.0.1:9223"
    assert rt._login_browser_capture is not rt._browser_capture
    # Login purpose must NOT overwrite persisted task account_tag
    assert rt.settings_store.get()["cloud"]["account_tag"] == "task_acc"

    task_cap = rt._browser_capture
    login_cap = rt._login_browser_capture

    # Login endpoints talk ONLY to login_cap (:9223), not task_cap (:9222)
    login_cap.dom["login_after_visible"] = False
    login_cap.dom["login_before_visible"] = True
    login_cap.dom["pop_login_visible"] = True
    login_cap.dom["has_show_logon"] = False
    login_cap.auth["has_token"] = False
    login_cap.captcha_present = True
    task_cap.captcha_present = False

    code, l_st = svc.handle_json("GET", "/api/cloudgame/login/status", auth_header=hdr)
    assert code == 200 and l_st["data"]["logged_in"] is False and l_st["data"]["captcha_required"] is True

    c_code, c_bytes, c_media = svc.get_captcha_image_bytes()
    assert c_code == 200 and c_media == "image/png" and c_bytes.startswith(b"\x89PNG")

    # Task cloud status stays logged-in & untouched
    code, t_st = svc.handle_json("GET", "/api/cloudgame/status", auth_header=hdr)
    assert code == 200 and t_st["data"]["logged_in"] is True

    # POST /api/cloudgame/stop {"purpose": "login"} closes ONLY login_cap (:9223), leaving task_cap (:9222) untouched
    code, stop_login = svc.handle_json("POST", "/api/cloudgame/stop", body={"purpose": "login"}, auth_header=hdr)
    assert code == 200 and stop_login["success"] is True
    assert login_cap.closed_count == 1
    assert rt._login_browser_capture is None
    assert task_cap.closed_count == 0
    assert task_cap.connected() is True
    assert rt._browser_capture is task_cap

    # Re-open login browser, then stop task ONLY -> login stays connected
    code, _ = svc.handle_json("POST", "/api/cloudgame/start", body={"account_tag": "login_acc", "purpose": "login"}, auth_header=hdr)
    assert code == 200 and rt._login_browser_capture is not None
    login_cap2 = rt._login_browser_capture
    code, _ = svc.handle_json("POST", "/api/cloudgame/stop", body={"purpose": "task"}, auth_header=hdr)
    assert code == 200
    assert task_cap.closed_count == 1 and rt._browser_capture is None
    assert login_cap2.closed_count == 0 and login_cap2.connected() is True

    # Invalid purpose returns 400
    code, _ = svc.handle_json("POST", "/api/cloudgame/stop", body={"purpose": "bogus"}, auth_header=hdr)
    assert code == 400
    code, _ = svc.handle_json("POST", "/api/cloudgame/start", body={"purpose": "bogus"}, auth_header=hdr)
    assert code == 400

    # Default stop ("all") closes remaining login browser
    code, _ = svc.handle_json("POST", "/api/cloudgame/stop", body={}, auth_header=hdr)
    assert code == 200 and login_cap2.closed_count == 1 and rt._login_browser_capture is None

    # 3. Single-browser fallback when OKNTE_LOGIN_CDP_URL=""
    monkeypatch.setenv("OKNTE_LOGIN_CDP_URL", "")
    rt_single = HeadlessRuntime(configs_dir=tmp_path / "single_cfg", logs_dir=tmp_path / "single_logs")
    assert rt_single.has_dedicated_login_browser() is False
    assert rt_single.login_cloud is rt_single.cloud
    # In single-browser mode, stop(purpose="login") must NOT close browser while a task is actively running
    cap_running = _FakeCapture()
    rt_single._browser_capture = cap_running  # type: ignore[assignment]
    rt_single.task_status["running"] = True
    rt_single.stop_browser(purpose="login")
    assert cap_running.closed_count == 0 and rt_single._browser_capture is cap_running
    # Once task finishes, stop(purpose="login") cleanly closes the idle browser
    rt_single.task_status["running"] = False
    rt_single.stop_browser(purpose="login")
    assert cap_running.closed_count == 1 and rt_single._browser_capture is None


def test_hook_signatures_loopback_noproxy_and_error_propagation(tmp_path: Path, monkeypatch):
    import asyncio
    import threading
    from plugins.headless_cloud.headless_browser import (
        CaptureException,
        HeadlessBrowserCaptureMethod,
        ensure_loopback_no_proxy,
    )
    from plugins.headless_cloud.win32_compat import posix_check_mutex, release_posix_mutex

    # 1. posix_check_mutex matches upstream ok.util.process.check_mutex(wait_time=5, kill_wait_time=3, gui=False)
    lock_file = tmp_path / "mutex.lock"
    release_posix_mutex()
    try:
        assert posix_check_mutex(wait_time=1, kill_wait_time=1, gui=True, lock_path=lock_file) is True
        assert posix_check_mutex(5, 3, False, lock_path=lock_file) is True
    finally:
        release_posix_mutex()

    # 2. GameWindowMonitor._watch_browser accepts keyword exit_event=... & DeviceManager.do_start rebinds interaction.capture
    try:
        install_hooks(capture_getter=lambda: None)
        from ok.device.DeviceManager import DeviceManager
        from src.game_window import GameWindowMonitor

        gwm = object.__new__(GameWindowMonitor)
        assert GameWindowMonitor._watch_browser(gwm, exit_event=threading.Event()) is None

        old_cap = _FakeCapture()
        new_cap = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9222"}, threading.Event())
        new_cap.connected = lambda: True  # type: ignore[method-assign]
        try:
            dm = type(
                "FakeDM",
                (),
                {
                    "config": {"preferred": "browser"},
                    "device_dict": {"browser": {"device": "browser", "connected": False}},
                    "browser_config": {"url": DEFAULT_CLOUD_URL},
                    "exit_event": threading.Event(),
                    "global_config": None,
                    "capture_method": new_cap,
                    "interaction": NteBrowserInteraction(old_cap),
                    "get_preferred_device": lambda self: self.device_dict["browser"],
                },
            )()
            DeviceManager.do_start(dm, notify=False)
            assert dm.interaction.capture is new_cap
        finally:
            new_cap.close()
    finally:
        uninstall_hooks()

    # 3. Loopback NO_PROXY protection when HTTP_PROXY / ALL_PROXY is set
    env_clean: dict[str, str] = {}
    ensure_loopback_no_proxy(env_clean)
    assert "NO_PROXY" not in env_clean

    env_proxy = {"ALL_PROXY": "socks5://10.0.0.1:1080", "NO_PROXY": "internal.local"}
    ensure_loopback_no_proxy(env_proxy)
    for host in ("127.0.0.1", "localhost", "::1", "internal.local"):
        assert host in env_proxy["NO_PROXY"]
        assert host in env_proxy["no_proxy"]

    # 4. CDP attach failure preserves CDP URL and underlying error details
    hb = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:19222"}, threading.Event())
    try:
        async def _boom():
            raise ConnectionRefusedError("ECONNREFUSED 127.0.0.1:19222")

        hb._launch_browser_async = _boom  # type: ignore[method-assign]
        try:
            asyncio.run(hb._launch_with_recovery_async())
            assert False, "Expected CaptureException"
        except CaptureException as err:
            msg = str(err)
            assert "http://127.0.0.1:19222" in msg
            assert "ECONNREFUSED" in msg
    finally:
        hb.close()

    # 5. StartController.do_start returning False surfaces underlying _last_device_error instead of swallowing it
    rt = HeadlessRuntime(configs_dir=tmp_path / "err_cfg", logs_dir=tmp_path / "err_logs")

    class _FailStartController:
        _last_device_error = ""

        def do_start(self, _task, exit_after=False):
            self._last_device_error = "Capture failed: CDP target disconnected"
            return False

    class _FakeOkFail:
        def __init__(self):
            self.task_executor = type("E", (), {"current_task": None})()
            self.headless_app = type("HA", (), {"start_controller": _FailStartController()})()
            self._task = type("T", (), {"name": "DailyRoutineTask", "enabled": False, "info": {}})()

        def get_task(self, _sel):
            return self._task, False

    try:
        rt._execute_single_ok_task(_FakeOkFail(), "DailyRoutineTask")
        assert False, "Expected RuntimeError with _last_device_error detail"
    except RuntimeError as err:
        assert "Capture failed: CDP target disconnected" in str(err)


def test_pickle_lock_safe_catalog_nonblocking_status_and_stop_cleanup(tmp_path: Path):
    """Regression tests for live production bugs:
    1. cannot pickle '_thread.lock' object when live/probed tasks have bound methods or Lock-backed Configs
    2. Non-blocking GET /api/health & GET /api/task/status under slow browser I/O
    3. stop_tasks() escalating cooperative -> force browser/OK teardown & guaranteed post-task cleanup
    """
    import asyncio
    import copy
    import threading
    import time
    import types
    from plugins.headless_cloud.config_overlay import build_headless_ok_config
    from plugins.headless_cloud.server import _is_fast_api_route, create_starlette_app

    class _LockedConfigDict(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._lock = threading.Lock()

    class _FakeDailyRoutineTask:
        name = "Daily Routine"
        description = "Routine"
        group_name = "Daily"
        visible = True

        def __init__(self):
            self._lock = threading.Lock()
            self.default_config = _LockedConfigDict({"Enable": True, "Nested": _LockedConfigDict({"A": 1})})
            self.config = _LockedConfigDict({"Enable": True})
            self.config_description = {"Enable": "desc"}
            self.config_type = {
                "Action": {"type": "button", "callback": self.on_click},
            }

        def on_click(self):
            return None

    _FakeDailyRoutineTask.__name__ = "DailyRoutineTask"
    live_routine = _FakeDailyRoutineTask()

    # Raw copy.deepcopy reproduces "cannot pickle '_thread.lock' object"
    try:
        copy.deepcopy(live_routine.config_type)
        assert False, "Expected TypeError from raw deepcopy of bound method on lock-holding task"
    except TypeError as err:
        assert "_thread.lock" in str(err)

    fake_ok = types.SimpleNamespace(
        task_executor=types.SimpleNamespace(onetime_tasks=[live_routine], trigger_tasks=[]),
    )

    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    rt._ok_instance = fake_ok
    svc = HeadlessApiService(rt, access_token="")

    st, tasks_resp = svc.handle_json("GET", "/api/tasks")
    assert st == 200 and tasks_resp["success"] is True

    st, put_resp = svc.handle_json("PUT", "/api/tasks/DailyRoutineTask/config", body={"Enable": False})
    assert st == 200 and put_resp["data"]["config"]["Enable"] is False

    # Real ok-nte tasks with bound method callbacks (OwnerSelectionTask / VolleyballTask) introspect cleanly
    for real_cls in ("OwnerSelectionTask", "VolleyballTask"):
        st_real, resp_real = svc.handle_json("GET", f"/api/tasks/{real_cls}/config")
        assert st_real == 200 and resp_real["success"] is True

    started: list[Any] = []
    rt._run_tasks_worker = lambda *a, **kw: (started.append(a) or 0)  # type: ignore[method-assign]
    st, run_resp = svc.handle_json(
        "POST",
        "/api/task/run",
        body={"tasks": ["DailyRoutineTask"], "isolate_worker": False, "notify": False},
    )
    assert st == 200 and run_resp["success"] is True
    if rt._task_thread is not None:
        rt._task_thread.join(timeout=3.0)
    assert len(started) == 1

    base_cfg = {"browser": {"url": "https://example.com"}, "unpicklable": threading.Lock()}
    built = build_headless_ok_config(base_cfg, rt.settings_store.get())
    assert built["unpicklable"] is base_cfg["unpicklable"]
    assert built["browser"] is not base_cfg["browser"]

    # Non-blocking status/health endpoints
    assert _is_fast_api_route("GET", "/api/health", {}) is True
    assert _is_fast_api_route("GET", "/api/task/status", {}) is True
    assert _is_fast_api_route("PUT", "/api/tasks/DailyRoutineTask/config", {}) is True
    assert _is_fast_api_route("GET", "/api/cloudgame/status", {"inspect": "false"}) is True
    assert _is_fast_api_route("GET", "/api/cloudgame/status", {"inspect": "true"}) is False
    assert _is_fast_api_route("POST", "/api/cloudgame/enter", {}) is False

    try:
        import httpx
        import starlette  # noqa: F401
    except ImportError:
        httpx = None

    if httpx is not None:
        blocker = threading.Event()
        orig_enter = rt.cloud.enter_game
        rt.cloud.enter_game = lambda **kw: (blocker.wait(timeout=5.0), {"ok": True, "message": "done"})[1]  # type: ignore[method-assign]
        app = create_starlette_app(rt, access_token="tok")

        async def _probe():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                slow_task = asyncio.create_task(
                    client.post("/api/cloudgame/enter", json={}, headers={"X-Access-Token": "tok"})
                )
                await asyncio.sleep(0.05)
                t0 = time.monotonic()
                r_health = await client.get("/api/health")
                r_status = await client.get("/api/task/status", headers={"X-Access-Token": "tok"})
                elapsed = time.monotonic() - t0
                blocker.set()
                await slow_task
                return r_health.status_code, r_status.status_code, elapsed

        try:
            h_code, s_code, elapsed = asyncio.run(_probe())
            assert h_code == 200
            assert s_code == 200
            assert elapsed < 1.0
        finally:
            blocker.set()
            rt.cloud.enter_game = orig_enter  # type: ignore[method-assign]

    # stop_tasks() forces executor stop + browser close + shutdown_ok on stuck in-process worker
    rt2 = HeadlessRuntime(
        settings_path=tmp_path / "rt2.json",
        configs_dir=tmp_path / "configs2",
        logs_dir=tmp_path / "logs2",
    )
    stuck_gate = threading.Event()
    events: list[str] = []

    class _FakeExec:
        current_task = None
        onetime_tasks: list[Any] = []
        exit_event = threading.Event()

        def pause(self):
            events.append("pause")

        def stop(self):
            events.append("exec_stop")

    fake_ok2 = types.SimpleNamespace(
        exit_event=threading.Event(),
        task_executor=_FakeExec(),
        quit=lambda: events.append("ok_quit"),
    )

    class _FakeCap:
        def connected(self):
            return True

        def close(self):
            events.append("browser_close")
            stuck_gate.set()

    rt2._ok_instance = fake_ok2
    rt2._browser_capture = _FakeCap()  # type: ignore[assignment]
    rt2.task_status["running"] = True
    rt2.task_status["last_result"] = None
    t_stuck = threading.Thread(target=lambda: stuck_gate.wait(timeout=5.0), daemon=True)
    rt2._task_thread = t_stuck
    t_stuck.start()

    st_after = rt2.stop_tasks(join_timeout=0.3)
    assert st_after["running"] is False
    assert "pause" in events
    assert "exec_stop" in events
    assert fake_ok2.exit_event.is_set()
    assert "browser_close" in events
    assert "ok_quit" in events
    assert rt2._browser_capture is None
    assert rt2._ok_instance is None

    # Post-task cleanup runs shutdown_ok and resets running=False even if stop_browser raises on failure
    rt3 = HeadlessRuntime(
        settings_path=tmp_path / "rt3.json",
        configs_dir=tmp_path / "configs3",
        logs_dir=tmp_path / "logs3",
    )
    cleanup_events: list[str] = []
    rt3.ensure_browser_started = lambda **kw: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    rt3.stop_browser = lambda **kw: (cleanup_events.append("stop_browser"), (_ for _ in ()).throw(RuntimeError("close failed")))[1]  # type: ignore[method-assign]
    rt3.shutdown_ok = lambda: cleanup_events.append("shutdown_ok")  # type: ignore[method-assign]
    rc = rt3.run_tasks_blocking(["DailyRoutineTask"], exit_browser_after=True, notify=False)
    assert rc != 0
    assert cleanup_events == ["stop_browser", "shutdown_ok"]
    assert rt3.get_task_status()["running"] is False


def test_oknte_slider_captcha_alignment_and_ratio_interactions(tmp_path: Path, monkeypatch):
    """Regression tests for OK-NTE slider captcha & NTEUID-aligned Wanmei Passport login:
    1. wanmei/prepare returns captcha_script_url & wanmei/sms/send + submit forward app_id; zero/negative expires omitted
    2. login_send_code never blindly clicks #phone-code-btn while has_sec_code=False (prevents '请完成滑块验证' alert loop)
    3. _find_captcha_details exposes type/slider metadata; login_interact_captcha supports slide, ratio drag (with thumb snap),
       ratio clicks/click, and popup refresh button
    4. HeadlessBrowserCaptureMethod.remote_drag(human_like=True) smoothly reaches exact destination
    """
    import threading
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
    from plugins.headless_cloud.wanmei_auth import WANMEI_CAPTCHA_SCRIPT_URL, WanmeiPassportClient

    # 1. Cookie export drops expires <= 0
    client = WanmeiPassportClient()
    client.session.cookies.set("showLogon", "dWlk|dQ==|dA==", domain="id.wanmei.com", path="/", expires=0)
    client.session.cookies.set("logon", "tok", domain="id.wanmei.com", path="/", expires=1999999999)
    exported = {c["name"]: c for c in client.export_playwright_cookies()}
    assert "expires" not in exported["showLogon"]
    assert exported["logon"]["expires"] == 1999999999.0

    # Wanmei Passport prepare exposes captcha_script_url and forwards custom app_id
    seen_app_ids: list[str] = []
    monkeypatch.setattr(WanmeiPassportClient, "get_area_codes", lambda self: [{"areaCodeId": 1, "areaCode": "86", "areaName": "中国内地"}])
    monkeypatch.setattr(WanmeiPassportClient, "get_cap_ticket", lambda self: "ticket-nte-align")

    def _fake_send(self, *, phone, cap_ticket, sec_code, area_code_id=1, app_id="20047"):
        seen_app_ids.append(str(app_id))
        return {"code": 0}

    monkeypatch.setattr(WanmeiPassportClient, "send_sms_code", _fake_send)
    rt = HeadlessRuntime(
        settings_path=tmp_path / "s.json",
        configs_dir=tmp_path / "cfg",
        logs_dir=tmp_path / "logs",
    )
    svc = HeadlessApiService(rt, access_token="tok")
    hdr = "Bearer tok"
    code, prep = svc.handle_json("POST", "/api/cloudgame/login/wanmei/prepare", body={}, auth_header=hdr)
    assert code == 200 and prep["data"]["captcha_script_url"] == WANMEI_CAPTCHA_SCRIPT_URL
    sid = prep["data"]["session_id"]

    code, sent = svc.handle_json(
        "POST",
        "/api/cloudgame/login/wanmei/sms/send",
        body={
            "session_id": sid,
            "phone": "13800138000",
            "capTicket": "ticket-nte-align",
            "secCode": "sec-ok",
            "areaCodeId": 1,
            "appId": "20047",
        },
        auth_header=hdr,
    )
    assert code == 200 and sent["data"]["stage"] == "code_sent"
    assert seen_app_ids == ["20047"]

    # 2 & 3. Browser fallback: rich slider popup detection + guard against premature #phone-code-btn click + ratio interactions
    class _SliderFakeCapture(_FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.dom["login_after_visible"] = False
            self.dom["login_before_visible"] = True
            self.dom["pop_login_visible"] = True
            self.dom["has_show_logon"] = False
            self.dom["has_sec_code"] = False
            self.dom["verify_bar_state"] = "prepared"
            self.dom["phone_value"] = "13800138000"
            self.auth["has_token"] = False
            self.text = "请输入手机号 获取验证码"
            self.phone_code_clicks = 0
            self.drag_calls: list[dict[str, Any]] = []
            self.popup_mode = "none"  # "none" | "slider" | "clicks"
            self.open_slider_on_bar_click = False

        def remote_click(self, x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
            super().remote_click(x, y, button=button, delay_ms=delay_ms)
            if self.open_slider_on_bar_click and self.popup_mode == "none":
                self.popup_mode = "slider"
            return True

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
            self.drags.append((x1, y1, x2, y2))
            self.drag_calls.append(
                {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration_ms": duration_ms, "steps": steps, "human_like": human_like}
            )
            return True

        def evaluate_js(self, script: str, arg: Any = None) -> Any:
            if "login_after_visible" not in script and "phone-code-btn" in script:
                self.phone_code_clicks += 1
                self.dom["sms_countdown"] = 60
                return True
            return super().evaluate_js(script, arg)

        def evaluate_all_frames(self, script: str, arg: Any = None) -> list[dict[str, Any]]:
            if "pickModalPanel" in script:
                if self.popup_mode == "slider":
                    return [
                        {
                            "url": self.url,
                            "is_main": True,
                            "offset": [0, 0],
                            "result": {
                                "selector": ".sliderImgBox-sec",
                                "x": 400,
                                "y": 200,
                                "width": 300,
                                "height": 220,
                                "type": "slider",
                                "track": {"x": 410, "y": 370, "width": 280, "height": 40},
                                "thumb": {"x": 410, "y": 370, "width": 40, "height": 40},
                                "refresh_btn": {"x": 665, "y": 210, "width": 24, "height": 24},
                            },
                        }
                    ]
                if self.popup_mode == "clicks":
                    return [
                        {
                            "url": self.url,
                            "is_main": True,
                            "offset": [0, 0],
                            "result": {
                                "selector": ".pickTextBox-sec",
                                "x": 500,
                                "y": 250,
                                "width": 300,
                                "height": 200,
                                "type": "clicks",
                                "thumb": None,
                                "track": None,
                                "refresh_btn": None,
                            },
                        }
                    ]
                return [{"url": self.url, "is_main": True, "offset": [0, 0], "result": None}]
            if "getBoundingClientRect" in script and isinstance(arg, list):
                # #verify-bar box
                return [
                    {
                        "url": self.url,
                        "is_main": True,
                        "offset": [0, 0],
                        "result": {"selector": "#verify-bar", "x": 500, "y": 500, "width": 260, "height": 44},
                    }
                ]
            return super().evaluate_all_frames(script, arg)

    cap = _SliderFakeCapture()
    store = PluginSettingsStore(path=tmp_path / "slider_cfg.json")
    mgr = WanmeiCloudManager(
        capture_getter=lambda: cap,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs2",
        sessions_dir=tmp_path / "sess2",
    )

    # 2a. When popup fails to appear and has_sec_code=False, login_send_code must NOT click #phone-code-btn
    res_not_ready = mgr.login_send_code(timeout=0.15, poll_interval=0.05)
    assert res_not_ready["ok"] is False
    assert res_not_ready["stage"] == "captcha_not_ready"
    assert cap.phone_code_clicks == 0

    # 2b. When clicking #verify-bar opens slider popup, login_send_code returns captcha_required with slider metadata
    cap.open_slider_on_bar_click = True
    res_cap = mgr.login_send_code(timeout=1.0, poll_interval=0.05)
    assert res_cap["ok"] is True
    assert res_cap["stage"] == "captcha_required"
    assert res_cap["captcha_required"] is True
    assert res_cap["captcha"]["type"] == "slider"
    assert res_cap["captcha"]["slider"]["start_x"] == 430.0
    assert res_cap["captcha"]["slider"]["start_y"] == 390.0
    assert res_cap["captcha"]["slider"]["max_distance_px"] == 240.0
    assert cap.phone_code_clicks == 0

    # 3a. action="slide" with distance_ratio=0.5 drags from thumb center (430, 390) by 120px with human_like=True
    res_slide = mgr.login_interact_captcha("slide", {"distance_ratio": 0.5}, wait_after=0)
    assert res_slide["stage"] == "captcha_still_required"
    assert cap.drag_calls[-1]["x1"] == 430.0
    assert cap.drag_calls[-1]["y1"] == 390.0
    assert cap.drag_calls[-1]["x2"] == 550.0
    assert cap.drag_calls[-1]["y2"] == 390.0
    assert cap.drag_calls[-1]["human_like"] is True

    # 3b. action="drag" with CloudGameUID ratio coords in upper puzzle image snaps to real slider thumb preserving dx
    # from_x_ratio=0.1 -> 430, to_x_ratio=0.6 -> 580 (dx=150), from_y_ratio=0.3 -> 266 (above track y=390)
    res_ratio_drag = mgr.login_interact_captcha(
        "drag",
        {"from_x_ratio": 0.1, "from_y_ratio": 0.3, "to_x_ratio": 0.6, "to_y_ratio": 0.3},
        wait_after=0,
    )
    assert res_ratio_drag["stage"] == "captcha_still_required"
    assert cap.drag_calls[-1]["x1"] == 430.0
    assert cap.drag_calls[-1]["y1"] == 390.0
    assert cap.drag_calls[-1]["x2"] == 580.0
    assert cap.drag_calls[-1]["y2"] == 390.0

    # 3c. action="refresh" clicks detected refresh_btn center (677, 222)
    cap.clicks.clear()
    res_ref = mgr.login_interact_captcha("refresh", {}, wait_after=0)
    assert res_ref["ok"] is True and res_ref["stage"] == "captcha_refreshed"
    assert cap.clicks == [(677.0, 222.0, "left")]

    # 3d. action="clicks" with CloudGameUID x_ratio/y_ratio coords + auto-send SMS after verification passes
    cap.popup_mode = "clicks"
    cap.clicks.clear()

    def _pass_on_second_click(x: float, y: float, button: str = "left", delay_ms: int = 30) -> bool:
        _SliderFakeCapture.remote_click(cap, x, y, button=button, delay_ms=delay_ms)
        if len(cap.clicks) >= 2:
            cap.popup_mode = "none"
            cap.dom["has_sec_code"] = True
        return True

    cap.remote_click = _pass_on_second_click  # type: ignore[method-assign]
    res_clicks = mgr.login_interact_captcha(
        "clicks",
        {"points": [{"x_ratio": 0.2, "y_ratio": 0.5}, {"x_ratio": 0.8, "y_ratio": 0.25}]},
        wait_after=0,
    )
    assert res_clicks["ok"] is True
    assert res_clicks["stage"] == "captcha_passed_code_sent"
    assert cap.clicks == [(560.0, 350.0, "left"), (740.0, 300.0, "left")]
    assert cap.phone_code_clicks == 1

    # 4. HeadlessBrowserCaptureMethod.remote_drag(human_like=True) reaches exact (x2, y2) before up()
    hb = HeadlessBrowserCaptureMethod({"cdp_url": ""}, threading.Event())
    try:
        events: list[tuple[str, Any]] = []

        class _FakeMouse:
            async def move(self, x: float, y: float) -> None:
                events.append(("move", (round(x, 2), round(y, 2))))

            async def down(self, button: str = "left") -> None:
                events.append(("down", button))

            async def up(self, button: str = "left") -> None:
                events.append(("up", button))

        class _FakePage:
            mouse = _FakeMouse()

            def is_closed(self) -> bool:
                return False

        hb.page = _FakePage()
        ok = hb.remote_drag(100.0, 200.0, 260.0, 200.0, duration_ms=100, steps=10, human_like=True)
        assert ok is True
        assert events[0] == ("move", (100.0, 200.0))
        assert events[1] == ("down", "left")
        assert events[-2] == ("move", (260.0, 200.0))
        assert events[-1] == ("up", "left")
        assert len([e for e in events if e[0] == "move"]) >= 12
    finally:
        hb.close()


def test_memory_leak_lifecycle_locks_playwright_teardown_and_wanmei_store(tmp_path: Path, monkeypatch):
    """Regression tests for Phase 2 memory/process/thread leak fixes:
    (a) Concurrent ensure_login_browser_started + stop_browser lock safety & failed start_browser cleanup
    (b) _close_async always calls playwright.stop() even when CDP/page hang + fresh-tab replacement + _owns_context + future cancel
    (c) _launch_browser_async closes prior playwright before restarting
    (d) stop_browser / stop_login_browser invokes _trim_process_memory() and clears dm.interaction.capture
    (e) WanmeiPassportSessionStore closes requests.Session on expire/evict/remove
    """
    import asyncio
    import sys
    import threading
    import time
    import types
    import pytest
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod, sanitize_account_tag
    from plugins.headless_cloud.wanmei_auth import WanmeiPassportSession, WanmeiPassportSessionStore

    # (a) Concurrent ensure_login_browser_started + stop_browser lock safety & failed start_browser cleanup
    rt = HeadlessRuntime(configs_dir=tmp_path / "cfg", logs_dir=tmp_path / "logs")
    rt.update_settings({"cloud": {"cdp_url": "http://127.0.0.1:9222", "login_cdp_url": "http://127.0.0.1:9223"}})
    rt._login_cloud.inspect_state = lambda: {"state": "need_login"}  # type: ignore[method-assign]
    rt.cloud.inspect_state = lambda: {"state": "need_login"}  # type: ignore[method-assign]

    created: list[Any] = []
    create_lock = threading.Lock()

    class _SlowFakeCap:
        def __init__(self, cfg, exit_event):
            self.account_tag = sanitize_account_tag(cfg.get("account_tag", "default"))
            self.cdp_url = str(cfg.get("cdp_url") or "")
            self._connected = False
            self.close_calls = 0
            with create_lock:
                created.append(self)

        def connected(self) -> bool:
            return self._connected

        def start_browser(self) -> None:
            time.sleep(0.03)
            self._connected = True

        def close(self) -> None:
            self._connected = False
            self.close_calls += 1

    monkeypatch.setattr("plugins.headless_cloud.runtime.HeadlessBrowserCaptureMethod", _SlowFakeCap)
    errors: list[BaseException] = []

    def _worker_start() -> None:
        try:
            rt.ensure_login_browser_started(account_tag="acc1")
        except BaseException as exc:
            errors.append(exc)

    def _worker_stop() -> None:
        try:
            time.sleep(0.01)
            rt.stop_browser(purpose="login")
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker_start),
        threading.Thread(target=_worker_start),
        threading.Thread(target=_worker_stop),
        threading.Thread(target=_worker_start),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert errors == []

    active = rt._login_browser_capture
    for inst in created:
        if inst is not active:
            assert inst.close_calls >= 1

    rt.stop_browser(purpose="all")
    for inst in created:
        assert inst.close_calls >= 1

    # Failed start_browser must ALWAYS call cap.close() and leave capture unset
    failed_caps: list[Any] = []

    class _FailStartCap(_SlowFakeCap):
        def start_browser(self) -> None:
            failed_caps.append(self)
            raise TimeoutError("cdp start timeout")

    monkeypatch.setattr("plugins.headless_cloud.runtime.HeadlessBrowserCaptureMethod", _FailStartCap)
    with pytest.raises(TimeoutError):
        rt.ensure_login_browser_started(account_tag="acc_fail")
    assert rt._login_browser_capture is None
    assert len(failed_caps) == 1 and failed_caps[0].close_calls == 1

    with pytest.raises(TimeoutError):
        rt.ensure_browser_started(account_tag="acc_fail", persist_tag=False)
    assert rt._browser_capture is None
    assert len(failed_caps) == 2 and failed_caps[1].close_calls == 1

    # (d) stop_browser / stop_login_browser invokes _trim_process_memory() and clears dm.interaction.capture
    trim_calls = 0
    orig_trim = rt._trim_process_memory

    def _counting_trim() -> None:
        nonlocal trim_calls
        trim_calls += 1
        orig_trim()

    rt._trim_process_memory = _counting_trim  # type: ignore[method-assign]
    fake_interaction = types.SimpleNamespace(capture=object())
    fake_dm = types.SimpleNamespace(
        capture_method=types.SimpleNamespace(close=lambda: None),
        interaction=fake_interaction,
    )
    rt._ok_instance = types.SimpleNamespace(device_manager=fake_dm)
    rt.stop_browser(purpose="task")
    assert trim_calls == 1
    assert fake_dm.capture_method is None
    assert fake_interaction.capture is None
    rt.stop_login_browser()
    assert trim_calls == 2

    # (b) _close_async ALWAYS calls playwright.stop() even when CDP/page steps hang + fresh-tab replacement + future cancel
    cap = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9223", "capture": "screenshot"}, threading.Event())
    try:
        hang_events: list[str] = []

        class _HangingCdp:
            async def send(self, method: str, params=None):
                hang_events.append(f"cdp:{method}")
                await asyncio.sleep(10.0)

            async def detach(self):
                hang_events.append("cdp:detach")
                await asyncio.sleep(10.0)

        class _HangingPage:
            def is_closed(self) -> bool:
                return False

            async def evaluate(self, _js: str):
                hang_events.append("page:eval")
                await asyncio.sleep(10.0)

            async def goto(self, _url: str, timeout: int = 2000):
                hang_events.append("page:goto")
                await asyncio.sleep(10.0)

            async def close(self):
                hang_events.append("page:close")
                await asyncio.sleep(10.0)

        class _HangingBrowser:
            def __init__(self, pg):
                self.pages = [pg]

            async def new_page(self):
                hang_events.append("browser:new_page")
                await asyncio.sleep(10.0)

        class _TrackingPw:
            def __init__(self):
                self.stopped = False

            async def stop(self):
                self.stopped = True
                hang_events.append("pw:stop")

        pg = _HangingPage()
        pw = _TrackingPw()
        cap.page = pg
        cap._cdp = _HangingCdp()
        cap._cdp_script_ids = ["scr-1"]
        cap.browser = _HangingBrowser(pg)
        cap.playwright = pw
        cap._owns_browser = False
        cap._owns_context = False

        real_wait_for = asyncio.wait_for

        async def _fast_wait_for(aw, timeout=None):
            return await real_wait_for(aw, timeout=min(timeout, 0.03) if timeout is not None else None)

        monkeypatch.setattr("plugins.headless_cloud.headless_browser.asyncio.wait_for", _fast_wait_for)
        cap.run_in_loop(cap._close_async(), timeout=5.0)
        assert pw.stopped is True
        assert cap.playwright is None
        assert "pw:stop" in hang_events
        monkeypatch.setattr("plugins.headless_cloud.headless_browser.asyncio.wait_for", real_wait_for)

        # Fresh-tab replacement on shared CDP close destroys old WebContents while keeping blank tab alive
        swap_events: list[str] = []

        class _SwapPage:
            def __init__(self, name: str):
                self.name = name
                self._closed = False

            def is_closed(self) -> bool:
                return self._closed

            async def evaluate(self, _js: str):
                swap_events.append(f"eval:{self.name}")

            async def close(self):
                self._closed = True
                swap_events.append(f"close:{self.name}")

        old_tab = _SwapPage("old")
        new_tab = _SwapPage("blank")

        class _SwapCtx:
            def __init__(self):
                self.pages = [old_tab]
                self.closed = False

            async def new_page(self):
                swap_events.append("new_page")
                self.pages.append(new_tab)
                return new_tab

            async def close(self):
                self.closed = True

        ctx = _SwapCtx()
        cap.page = old_tab
        cap.browser = ctx
        cap._owns_browser = False
        cap._owns_context = False
        cap.playwright = _TrackingPw()
        cap.run_in_loop(cap._close_async(), timeout=5.0)
        assert old_tab.is_closed() is True
        assert new_tab.is_closed() is False
        assert ctx.closed is False
        assert swap_events == ["eval:old", "new_page", "close:old"]

        # _owns_context=True closes created context on empty CDP
        ctx2 = _SwapCtx()
        cap.browser = ctx2
        cap._owns_browser = False
        cap._owns_context = True
        cap.run_in_loop(cap._close_async(), timeout=5.0)
        assert ctx2.closed is True
        assert cap._owns_context is False

        # run_in_loop / _run_quietly cancel timed-out coroutines
        cancelled_flags: list[bool] = []

        async def _slow_coro():
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled_flags.append(True)
                raise

        with pytest.raises(TimeoutError):
            cap.run_in_loop(_slow_coro(), timeout=0.03)
        assert cap._run_quietly(_slow_coro(), timeout=0.03) is None
        time.sleep(0.05)
        assert len(cancelled_flags) == 2
    finally:
        cap.close()
    assert cap.loop.is_closed()

    # (c) _launch_browser_async closes prior playwright before restarting
    cap2 = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9223", "capture": "screenshot"}, threading.Event())
    try:
        prior_pw_stopped = False

        class _PriorPw:
            async def stop(self):
                nonlocal prior_pw_stopped
                prior_pw_stopped = True

        class _LaunchPage:
            def __init__(self):
                self.url = "about:blank"
                self._closed = False

            def is_closed(self) -> bool:
                return self._closed

            def on(self, _evt: str, _cb: Any) -> None:
                pass

            async def set_viewport_size(self, _vp: dict[str, int]) -> None:
                pass

            async def goto(self, url: str, **_kw: Any) -> None:
                self.url = url

            async def evaluate(self, _js: str) -> None:
                pass

            async def close(self) -> None:
                self._closed = True

        class _LaunchCdp:
            async def send(self, method: str, params=None):
                if method == "Page.addScriptToEvaluateOnNewDocument":
                    return {"identifier": "nte-script-1"}
                return {}

            async def detach(self):
                pass

        page_obj = _LaunchPage()

        class _LaunchCtx:
            pages = [page_obj]

            async def new_cdp_session(self, _page):
                return _LaunchCdp()

        class _LaunchBrowser:
            contexts = [_LaunchCtx()]

            async def close(self):
                pass

        class _NewPw:
            def __init__(self):
                self.chromium = types.SimpleNamespace(connect_over_cdp=self._connect)

            async def _connect(self, _url: str, timeout: int = 15000):
                return _LaunchBrowser()

            async def stop(self):
                pass

        class _Starter:
            async def start(self):
                return _NewPw()

        fake_pw_mod = types.ModuleType("playwright.async_api")
        fake_pw_mod.async_playwright = lambda: _Starter()  # type: ignore[attr-defined]
        fake_pw_pkg = types.ModuleType("playwright")
        fake_pw_pkg.async_api = fake_pw_mod  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "playwright", fake_pw_pkg)
        monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)

        cap2.playwright = _PriorPw()
        cap2.run_in_loop(cap2._launch_browser_async(), timeout=5.0)
        assert prior_pw_stopped is True

        # Last-resort driver process termination if playwright.stop() raises/hangs during close()
        term_events: list[str] = []

        class _StubProc:
            returncode = None

            def terminate(self):
                term_events.append("proc_terminate")

        class _StubTransport:
            def __init__(self):
                self._proc = _StubProc()

            def request_stop(self):
                term_events.append("request_stop")

        class _HungPw:
            def __init__(self):
                self._client = types.SimpleNamespace(_transport=_StubTransport())

            async def stop(self):
                raise TimeoutError("pw stop hung")

        cap2.playwright = _HungPw()
    finally:
        cap2.close()
    assert cap2.playwright is None
    assert "request_stop" in term_events
    assert "proc_terminate" in term_events

    # (e) WanmeiPassportSessionStore closes requests.Session on expire, evict, and remove
    store = WanmeiPassportSessionStore(ttl_seconds=60.0, maxsize=2)
    closed_ids: list[str] = []

    def _make_sess(sid: str, *, created_at: float, expires_at: float) -> WanmeiPassportSession:
        fake_http = types.SimpleNamespace(close=lambda: closed_ids.append(sid))
        fake_client = types.SimpleNamespace(session=fake_http, get_cap_ticket=lambda: "tk")
        return WanmeiPassportSession(
            session_id=sid,
            client=fake_client,  # type: ignore[arg-type]
            area_codes=[],
            cap_ticket="tk",
            created_at=created_at,
            expires_at=expires_at,
        )

    now = time.time()
    store._sessions["expired"] = _make_sess("expired", created_at=now - 100, expires_at=now - 1)
    assert store.get("expired") is None
    assert "expired" in closed_ids

    store._sessions["s1"] = _make_sess("s1", created_at=now - 10, expires_at=now + 300)
    store._sessions["s2"] = _make_sess("s2", created_at=now - 5, expires_at=now + 300)

    class _FakePassportClient:
        def __init__(self):
            self.session = types.SimpleNamespace(close=lambda: closed_ids.append("s3"))

        def get_area_codes(self):
            return []

        def get_cap_ticket(self):
            return "tk3"

        def close(self):
            self.session.close()

    monkeypatch.setattr("plugins.headless_cloud.wanmei_auth.WanmeiPassportClient", _FakePassportClient)
    s3 = store.prepare()
    assert "s1" in closed_ids  # evicted oldest when maxsize=2 reached
    store.remove("s2")
    assert "s2" in closed_ids
    store.remove(s3.session_id)
    assert "s3" in closed_ids


def test_parse_cloud_quota_from_text_all_cases():
    from datetime import date, timedelta
    from plugins.headless_cloud.wanmei_cloud import parse_cloud_quota_from_text

    # 1. Active pass with days left + free/paid minutes
    q1 = parse_cloud_quota_from_text("畅玩卡 剩余18天\n免费时长 120分钟\n付费时长 5分钟")
    assert q1["supported"] is True
    assert q1["checked"] is True
    assert q1["has_pass"] is True
    assert q1["pass_name"] == "畅玩卡"
    assert q1["pass_days_left"] == 18
    assert q1["pass_expire_text"] == "剩余18天"
    assert q1["free_minutes"] == 120
    assert q1["paid_minutes"] == 5
    assert q1["remaining_minutes"] == 125
    assert q1["remaining_text"] == "2小时5分钟"
    assert q1["can_play"] is True
    assert q1["exhausted"] is False

    # 2. Expire date YYYY-MM-DD + HH:MM:SS
    future_day = (date.today() + timedelta(days=14)).isoformat()
    q_date = parse_cloud_quota_from_text(f"月卡 有效期至 {future_day}\n剩余时长 02:05:00")
    assert q_date["has_pass"] is True
    assert q_date["pass_days_left"] == 14
    assert q_date["remaining_minutes"] == 125
    assert q_date["exhausted"] is False

    # 3. No pass + free/paid minutes
    q2 = parse_cloud_quota_from_text("畅玩卡 未开通\n免费时长 30分钟\n付费时长 15分钟")
    assert q2["checked"] is True
    assert q2["has_pass"] is False
    assert q2["remaining_minutes"] == 45
    assert q2["remaining_text"] == "45分钟"
    assert q2["can_play"] is True
    assert q2["exhausted"] is False

    # 4. No pass + 0 minutes -> exhausted=True
    q3 = parse_cloud_quota_from_text("畅玩卡 未开通\n免费时长 0分钟\n付费时长 0分钟")
    assert q3["checked"] is True
    assert q3["has_pass"] is False
    assert q3["remaining_minutes"] == 0
    assert q3["can_play"] is False
    assert q3["exhausted"] is True

    # 5. Zero-false-positive: unknown pass + 0 minutes -> exhausted=False
    q_unk = parse_cloud_quota_from_text("免费时长 0分钟")
    assert q_unk["checked"] is True
    assert q_unk["has_pass"] is None
    assert q_unk["remaining_minutes"] == 0
    assert q_unk["exhausted"] is False

    # 6. Explicit zero-duration prompt -> exhausted=True
    q4 = parse_cloud_quota_from_text("剩余时长为0，请购买时长后继续游戏")
    assert q4["checked"] is True
    assert q4["exhausted"] is True
    assert q4["can_play"] is False

    # 7. Active pass + "免费时长已用完" -> NOT exhausted
    q_pass_free = parse_cloud_quota_from_text("尊享畅玩卡 剩余9天 免费时长已用完")
    assert q_pass_free["has_pass"] is True
    assert q_pass_free["exhausted"] is False

    # 8. Unparseable / empty text -> checked=False, exhausted=False
    for raw in ("", "   ", "异环云游戏 加载中... 进入游戏"):
        q_empty = parse_cloud_quota_from_text(raw)
        assert q_empty["supported"] is True
        assert q_empty["checked"] is False
        assert q_empty["has_pass"] is None
        assert q_empty["remaining_minutes"] is None
        assert q_empty["exhausted"] is False


def test_oknte_login_status_task_status_and_no_playtime_early_abort(tmp_path: Path):
    import time
    import types
    from plugins.headless_cloud import EXIT_NO_PLAYTIME, EXIT_OK

    # 1. Login status, cloud status, and task status expose cloud_quota
    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "configs",
        logs_dir=tmp_path / "logs",
    )
    cap = _FakeCapture()
    cap.text = "UID 123456\n畅玩卡 剩余20天\n免费时长 60分钟\n付费时长 15分钟\n进入游戏"
    cap.dom["login_after_visible"] = True
    cap.dom["uid"] = "123456"
    rt._browser_capture = cap  # type: ignore[assignment]
    rt._login_browser_capture = cap  # type: ignore[assignment]
    svc = HeadlessApiService(rt, access_token="")

    code, login_res = svc.handle_json("GET", "/api/cloudgame/login/status")
    assert code == 200
    ql = login_res["data"]["cloud_quota"]
    assert ql["checked"] is True
    assert ql["has_pass"] is True
    assert ql["pass_days_left"] == 20
    assert ql["remaining_minutes"] == 75
    assert ql["remaining_text"] == "1小时15分钟"
    assert ql["exhausted"] is False

    code2, cloud_res = svc.handle_json("GET", "/api/cloudgame/status")
    assert code2 == 200
    assert cloud_res["data"]["cloud_quota"]["pass_days_left"] == 20

    seen_quota_before_game: list[dict[str, Any]] = []
    orig_eval_js = cap.evaluate_js

    def _start_transitions(script: str, arg: Any = None):
        if "start-game-btn" in script:
            st_c, t_res = svc.handle_json("GET", "/api/task/status")
            assert st_c == 200
            if t_res["data"].get("cloud_quota"):
                seen_quota_before_game.append(t_res["data"]["cloud_quota"])
            cap.has_stream = True
            return True
        if "dismiss_first_login" in script:
            return ""
        return orig_eval_js(script, arg)

    cap.evaluate_js = _start_transitions  # type: ignore[method-assign]
    rt.ensure_browser_started = lambda **kw: rt.cloud.get_status()  # type: ignore[method-assign]
    orig_enter = rt.cloud.enter_game
    rt.cloud.enter_game = lambda **kw: orig_enter(poll_interval=0.05, **kw)  # type: ignore[method-assign]
    rt.ensure_ok_initialized = lambda: types.SimpleNamespace(get_task=lambda s: (types.SimpleNamespace(), False))  # type: ignore[method-assign]
    rt._execute_single_ok_task = lambda ok_inst, sel: None  # type: ignore[method-assign]

    rc = rt.run_tasks_blocking(["DailyRoutineTask"], account_tag="nte_u1", exit_browser_after=False, notify=False)
    assert rc == EXIT_OK
    assert seen_quota_before_game and seen_quota_before_game[0]["pass_days_left"] == 20
    _, task_st = svc.handle_json("GET", "/api/task/status")
    assert task_st["data"]["cloud_quota"]["remaining_minutes"] == 75

    # 2. Early no_playtime abort BEFORE clicking Start Game closes browser cleanly
    rt2 = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud2.json",
        configs_dir=tmp_path / "configs2",
        logs_dir=tmp_path / "logs2",
    )
    cap2 = _FakeCapture()
    cap2.text = "UID 654321\n畅玩卡 未开通\n免费时长 0分钟\n付费时长 0分钟\n进入游戏"
    cap2.dom["login_after_visible"] = True
    cap2.dom["uid"] = "654321"
    rt2._browser_capture = cap2  # type: ignore[assignment]
    start_clicks: list[str] = []
    orig_eval2 = cap2.evaluate_js

    def _track_start(script: str, arg: Any = None):
        if "start-game-btn" in script:
            start_clicks.append("start")
            return True
        if "dismiss_first_login" in script:
            return ""
        return orig_eval2(script, arg)

    cap2.evaluate_js = _track_start  # type: ignore[method-assign]
    rt2.ensure_browser_started = lambda **kw: rt2.cloud.get_status()  # type: ignore[method-assign]
    stop_calls: list[str] = []
    orig_stop = rt2.stop_browser

    def _rec_stop(purpose: str = "all") -> None:
        stop_calls.append(purpose)
        orig_stop(purpose=purpose)

    rt2.stop_browser = _rec_stop  # type: ignore[method-assign]
    t0 = time.monotonic()
    rc2 = rt2.run_tasks_blocking(["DailyRoutineTask"], account_tag="nte_zero", exit_browser_after=True, notify=False)
    assert rc2 == EXIT_NO_PLAYTIME
    assert (time.monotonic() - t0) < 2.0
    assert start_clicks == []
    assert "task" in stop_calls
    assert rt2._browser_capture is None
    st2 = rt2.get_task_status()
    assert st2["last_result"] == "no_playtime"
    assert st2["last_error"] == "云游戏无畅玩卡且可用游戏时长为 0，已自动停止任务"
    assert st2["cloud_quota"]["exhausted"] is True
    assert st2["running"] is False

    # 3. Post-click zero-duration remind-popup prompt aborts immediately
    rt3 = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud3.json",
        configs_dir=tmp_path / "configs3",
        logs_dir=tmp_path / "logs3",
    )
    cap3 = _FakeCapture()
    cap3.text = "UID 111222\n进入游戏"
    cap3.dom["login_after_visible"] = True
    cap3.dom["uid"] = "111222"
    rt3._browser_capture = cap3  # type: ignore[assignment]
    orig_eval3 = cap3.evaluate_js

    def _modal_on_click(script: str, arg: Any = None):
        if "start-game-btn" in script:
            cap3.dom["prompt_text"] = "可用时长不足，请购买时长"
            return True
        if "dismiss_first_login" in script:
            return ""
        return orig_eval3(script, arg)

    cap3.evaluate_js = _modal_on_click  # type: ignore[method-assign]
    rt3.ensure_browser_started = lambda **kw: rt3.cloud.get_status()  # type: ignore[method-assign]
    orig_enter3 = rt3.cloud.enter_game
    rt3.cloud.enter_game = lambda **kw: orig_enter3(poll_interval=0.05, **kw)  # type: ignore[method-assign]
    rc3 = rt3.run_tasks_blocking(["DailyRoutineTask"], account_tag="nte_modal", exit_browser_after=True, notify=False)
    assert rc3 == EXIT_NO_PLAYTIME
    assert rt3._browser_capture is None
    assert rt3.get_task_status()["last_result"] == "no_playtime"
    assert rt3.get_task_status()["cloud_quota"]["exhausted"] is True


def test_oknte_post_login_persistence_hydration_and_submit_verification(tmp_path: Path, monkeypatch):
    """Regression tests for live oknte post-login session-loss fixes:
    1. SPA hydration wait in enter_game(): waits for yh.wanmei.com/cloud/ JS/cookie hydration
       instead of immediately raising CloudLoginRequiredError 33ms after domcontentloaded,
       while still raising CloudLoginRequiredError once genuinely unauthenticated state settles.
    2. Session-cookie persistence promotion: promotes non-persistent Wanmei cookies (expires <= 0)
       to persistent cookies (expires = now + 30d), normalizes host-only id.wanmei.com SSO cookies
       to .wanmei.com, ignores non-auth JSESSIONID/csrf cookies in get_auth_signals(), and runs
       defensively on login_submit / wanmei_login_submit / login_status / stop_browser(purpose="login").
    3. Strict login_submit() & login_status() verification: never reports false-positive logged_in=True
       during mid-reload empty DOM or unhydrated pre-reload transition, and saves snapshot under the
       active login browser's account_tag.
    """
    import threading
    import time
    import pytest
    from plugins.headless_cloud import CloudLoginRequiredError
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
    from plugins.headless_cloud.wanmei_auth import WanmeiPassportClient

    # ── 1. SPA hydration wait before declaring need_login ──
    cap_hyd = _FakeCapture()
    cap_hyd._last_navigated_at = time.monotonic()
    cap_hyd.text = "异环官方云游戏 开始游戏"
    cap_hyd.auth = {"has_token": False, "has_sdk_token": False, "has_wanmei_cookie": False, "cuid": "", "cookie_keys": [], "storage_keys": []}
    cap_hyd.dom["login_after_visible"] = False
    cap_hyd.dom["login_before_visible"] = True
    cap_hyd.dom["pop_login_visible"] = False
    cap_hyd.dom["has_show_logon"] = False
    cap_hyd.dom["ready_state"] = "interactive"
    cap_hyd.dom["wmpoplogin_ready"] = False

    probe_count = 0
    promoted_in_enter: list[dict[str, Any]] = []

    def _promote_enter(**kw: Any) -> dict[str, Any]:
        promoted_in_enter.append(dict(kw))
        return {"ok": True, "promoted": 0, "names": []}

    cap_hyd.promote_session_cookies = _promote_enter  # type: ignore[attr-defined]
    orig_eval_hyd = cap_hyd.evaluate_js

    def _hydrating_eval(script: str, arg: Any = None) -> Any:
        nonlocal probe_count
        if "login_after_visible" in script:
            probe_count += 1
            if probe_count >= 3:
                cap_hyd.dom["login_after_visible"] = True
                cap_hyd.dom["login_before_visible"] = False
                cap_hyd.dom["has_show_logon"] = True
                cap_hyd.dom["ready_state"] = "complete"
                cap_hyd.dom["wmpoplogin_ready"] = True
                cap_hyd.text = "UID 10086 免费时长 60分钟 进入游戏"
            return dict(cap_hyd.dom)
        if "start-game-btn" in script:
            cap_hyd.has_stream = True
            return True
        if "dismiss_first_login" in script:
            return ""
        return orig_eval_hyd(script, arg)

    cap_hyd.evaluate_js = _hydrating_eval  # type: ignore[method-assign]
    store = PluginSettingsStore(path=tmp_path / "hyd_settings.json")
    mgr = WanmeiCloudManager(
        capture_getter=lambda: cap_hyd,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )
    res_enter = mgr.enter_game(timeout=5.0, poll_interval=0.05, hydration_timeout=1.5, account_tag="acc_hyd")
    assert res_enter["ok"] is True and res_enter["state"] == "in_game"
    assert probe_count >= 3
    assert promoted_in_enter  # defensively ensured cookies persisted

    # Genuinely unauthenticated page settles & raises CloudLoginRequiredError after >=2 checks
    cap_unauth = _FakeCapture()
    cap_unauth._last_navigated_at = time.monotonic()
    cap_unauth.text = "异环官方云游戏 开始游戏"
    cap_unauth.auth = {"has_token": False, "has_sdk_token": False, "has_wanmei_cookie": False, "cuid": "", "cookie_keys": [], "storage_keys": []}
    cap_unauth.dom["login_after_visible"] = False
    cap_unauth.dom["login_before_visible"] = True
    cap_unauth.dom["pop_login_visible"] = False
    cap_unauth.dom["has_show_logon"] = False
    cap_unauth.dom["ready_state"] = "complete"
    cap_unauth.dom["wmpoplogin_ready"] = True
    unauth_probes = 0
    orig_eval_unauth = cap_unauth.evaluate_js

    def _counting_unauth_eval(script: str, arg: Any = None) -> Any:
        nonlocal unauth_probes
        if "login_after_visible" in script:
            unauth_probes += 1
        return orig_eval_unauth(script, arg)

    cap_unauth.evaluate_js = _counting_unauth_eval  # type: ignore[method-assign]
    mgr_unauth = WanmeiCloudManager(
        capture_getter=lambda: cap_unauth,
        settings_getter=store.get,
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )
    with pytest.raises(CloudLoginRequiredError):
        mgr_unauth.enter_game(timeout=5.0, poll_interval=0.05, hydration_timeout=0.25)
    assert unauth_probes >= 2

    # ── 2. Session-cookie persistence promotion & get_auth_signals hygiene ──
    hb = HeadlessBrowserCaptureMethod({"cdp_url": "http://127.0.0.1:9223", "capture": "screenshot"}, threading.Event())
    try:
        future_exp = time.time() + 10 * 86400.0
        stored_cookies: list[dict[str, Any]] = [
            {"name": "showLogon", "value": "dWlk|dQ==|dA==", "domain": "id.wanmei.com", "path": "/", "expires": -1, "httpOnly": False, "secure": True, "sameSite": "Lax"},
            {"name": "logon", "value": "secret-logon", "domain": ".wanmei.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "None"},
            {"name": "already_persisted", "value": "ok", "domain": ".wanmei.com", "path": "/", "expires": future_exp, "httpOnly": False, "secure": True},
            {"name": "JSESSIONID", "value": "servlet-123", "domain": "id.wanmei.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True},
            {"name": "other_session", "value": "ignore-me", "domain": ".example.com", "path": "/", "expires": -1, "httpOnly": False, "secure": False},
        ]
        added_batches: list[list[dict[str, Any]]] = []

        class _FakeContext:
            async def cookies(self):
                return [dict(c) for c in stored_cookies]

            async def add_cookies(self, items):
                added_batches.append([dict(i) for i in items])
                for item in items:
                    key = (item["name"], item["domain"], item.get("path", "/"))
                    replaced = False
                    for idx, cur in enumerate(stored_cookies):
                        if (cur["name"], cur["domain"], cur.get("path", "/")) == key:
                            stored_cookies[idx] = dict(item)
                            replaced = True
                            break
                    if not replaced:
                        stored_cookies.append(dict(item))

        class _FakePage:
            def is_closed(self) -> bool:
                return False

            async def evaluate(self, script, arg=None):
                return {"keys": [], "has_sdk_token": False, "cuid": ""}

            async def reload(self, **kw):
                return None

        hb.browser = _FakeContext()
        hb.page = _FakePage()

        # Promote session cookies on wanmei.com
        now_before = time.time()
        promo = hb.promote_session_cookies(domains=("wanmei.com",), ttl_days=30, settle_seconds=0.0)
        assert promo["ok"] is True
        assert "showLogon" in promo["names"]
        assert "logon" in promo["names"]
        assert "other_session" not in promo["names"]
        assert "already_persisted" not in promo["names"]
        assert len(added_batches) == 1
        by_name = {c["name"]: c for c in added_batches[0]}
        assert by_name["showLogon"]["domain"] == ".wanmei.com"
        assert by_name["showLogon"]["expires"] > now_before + 29 * 86400
        assert by_name["logon"]["domain"] == ".wanmei.com"
        assert by_name["logon"]["expires"] > now_before + 29 * 86400

        # Second promotion after host-only cookie is replaced -> no duplicate re-add for already-persistent cookies
        stored_cookies[:] = [
            c for c in stored_cookies
            if not (c["name"] == "showLogon" and c["domain"] == "id.wanmei.com")
        ]
        promo2 = hb.promote_session_cookies(domains=("wanmei.com",), ttl_days=30, settle_seconds=0.0)
        assert promo2["ok"] is True
        assert promo2["promoted"] == 0

        # get_auth_signals ignores JSESSIONID/csrf and recognizes showLogon/logon
        stored_cookies[:] = [
            {"name": "JSESSIONID", "value": "abc", "domain": "id.wanmei.com", "path": "/"},
            {"name": "csrf_token", "value": "def", "domain": ".wanmei.com", "path": "/"},
        ]
        sig_no_auth = hb.get_auth_signals()
        assert sig_no_auth["has_token"] is False
        assert sig_no_auth["has_wanmei_cookie"] is False

        stored_cookies.append({"name": "logon", "value": "real-token", "domain": ".wanmei.com", "path": "/"})
        sig_with_logon = hb.get_auth_signals()
        assert sig_with_logon["has_token"] is True
        assert sig_with_logon["has_wanmei_cookie"] is True
        assert "logon" in sig_with_logon["cookie_keys"]

        # WanmeiPassportClient.export_playwright_cookies(persist_session_cookies=True) adds future expires
        pclient = WanmeiPassportClient()
        pclient.session.cookies.set("showLogon", "dWlk|dQ==|dA==", domain="id.wanmei.com", path="/", expires=0)
        persisted_export = {c["name"]: c for c in pclient.export_playwright_cookies(persist_session_cookies=True, ttl_days=30)}
        assert persisted_export["showLogon"]["domain"] == ".wanmei.com"
        assert persisted_export["showLogon"]["expires"] > now_before + 29 * 86400
    finally:
        hb.browser = None
        hb.page = None
        hb.close()

    # ── 3. login_submit() strict settled check + cookie promotion + runtime pre-stop promotion ──
    rt = HeadlessRuntime(
        settings_path=tmp_path / "rt_persist.json",
        configs_dir=tmp_path / "rt_cfg",
        logs_dir=tmp_path / "rt_logs",
    )
    rt.update_settings({"cloud": {"cdp_url": "http://127.0.0.1:9222", "login_cdp_url": "http://127.0.0.1:9223"}})

    cap_login = _FakeCapture()
    cap_login.account_tag = "oknte_real_account_3"
    cap_login.text = ""
    cap_login.auth = {"has_token": True, "has_sdk_token": False, "has_wanmei_cookie": False, "cuid": "", "cookie_keys": ["showLogon"], "storage_keys": []}
    cap_login.dom["login_after_visible"] = False
    cap_login.dom["login_before_visible"] = True
    cap_login.dom["pop_login_visible"] = True
    cap_login.dom["has_show_logon"] = False

    submit_poll = 0
    promote_calls: list[str] = []

    def _promote_login(**kw: Any) -> dict[str, Any]:
        promote_calls.append("promote")
        return {"ok": True, "promoted": 2, "names": ["showLogon", "logon"]}

    cap_login.promote_session_cookies = _promote_login  # type: ignore[attr-defined]
    orig_eval_login = cap_login.evaluate_js

    def _submit_eval(script: str, arg: Any = None) -> Any:
        nonlocal submit_poll
        if "login-submit" in script:
            return True
        if "login_after_visible" in script:
            submit_poll += 1
            # Poll 1-2: mid-reload empty DOM (must NOT falsely report logged_in!)
            if submit_poll <= 2:
                return {}
            # Poll 3-4: pre-reload transient state where showLogon arrived but login_before_panel still visible
            if submit_poll <= 4:
                return {
                    **cap_login.dom,
                    "pop_login_visible": False,
                    "login_before_visible": True,
                    "login_after_visible": False,
                    "has_show_logon": True,
                }
            # Poll 5+: settled authenticated lobby after window.location.reload()
            cap_login.dom["pop_login_visible"] = False
            cap_login.dom["login_before_visible"] = False
            cap_login.dom["login_after_visible"] = True
            cap_login.dom["has_show_logon"] = True
            cap_login.dom["uid"] = "778899"
            cap_login.text = "UID 778899 进入游戏 退出登录"
            return dict(cap_login.dom)
        return orig_eval_login(script, arg)

    cap_login.evaluate_js = _submit_eval  # type: ignore[method-assign]
    rt._login_browser_capture = cap_login  # type: ignore[assignment]

    # Mid-reload empty DOM must classify as "loading", NEVER "logged_in_lobby"
    st_mid = rt.login_cloud.inspect_state()
    assert st_mid["state"] == "loading"
    assert st_mid["logged_in"] is False

    # POST /api/cloudgame/login/submit without explicit account_tag must wait until settled,
    # promote cookies, and save snapshot under cap_login.account_tag ("oknte_real_account_3")
    svc = HeadlessApiService(rt, access_token="")
    code, resp = svc.handle_json("POST", "/api/cloudgame/login/submit", body={"timeout": 5.0, "poll_interval": 0.05})
    assert code == 200
    assert resp["success"] is True
    assert resp["data"]["logged_in"] is True
    assert resp["data"]["uid"] == "778899"
    assert submit_poll >= 5
    assert len(promote_calls) >= 1
    assert (tmp_path / "rt_cfg" / "cloud_sessions" / "oknte_real_account_3.json").is_file()

    # Stopping login browser defensively promotes session cookies one more time before close()
    before_stop = len(promote_calls)
    rt.stop_browser(purpose="login")
    assert len(promote_calls) == before_stop + 1
    assert cap_login.closed_count == 1
    assert rt._login_browser_capture is None


def test_oknte_chinese_task_catalog_and_routine_items_contract(tmp_path: Path):
    import re
    from plugins.headless_cloud.task_catalog import TaskCatalog

    repo_root = Path(__file__).resolve().parents[3]
    cat = TaskCatalog(repo_root=repo_root, configs_dir=tmp_path / "configs")

    def _has_cjk(text: str) -> bool:
        return bool(re.search(r"[\u4e00-\u9fff]", text))

    # 1. DailyRoutineTask: structured Chinese routine_items + Chinese Exit After Task
    dr = cat.get_task_config_detail("DailyRoutineTask")
    assert json.dumps(dr, ensure_ascii=False)
    assert _has_cjk(dr["name"])
    dr_fields = {f["key"]: f for f in dr["fields"]}

    ri = dr_fields["Routine Items"]
    assert ri["label"] == "日常执行项目"
    assert _has_cjk(ri["description"])
    assert ri["type"] == "routine_items"
    assert ri["kind"] == "routine_items"
    assert isinstance(ri["value"], list) and len(ri["value"]) == 10
    assert all(isinstance(it, dict) and isinstance(it.get("id"), str) and isinstance(it.get("enabled"), bool) for it in ri["value"])
    assert isinstance(ri["options"], list) and len(ri["options"]) == 10
    assert all(isinstance(o, dict) and isinstance(o["value"], str) and _has_cjk(o["label"]) for o in ri["options"])
    assert ri["option_labels"]["daily_anomaly"] == "异象界域"
    assert ri["option_labels"]["daily_anomaly_hunter"] == "异象追猎"
    assert ri["option_labels"]["coffee"] == "一咖舍"
    assert ri["option_labels"]["daily_claim"] == "日常领取"
    assert ri["routine_meta"]["daily_anomaly"]["exclusive_group"] == "daily_anomaly"
    assert ri["routine_meta"]["daily_anomaly_hunter"]["exclusive_group"] == "daily_anomaly"

    exit_field = dr_fields["Exit After Task"]
    assert exit_field["label"] == "任务完成后退出游戏"
    assert _has_cjk(exit_field["description"])

    # Saving Routine Items enforces exclusive_group & accepts string-ID list fallback
    conflict_saved = cat.update_task_config(
        "DailyRoutineTask",
        {
            "Routine Items": [
                {"id": "daily_anomaly", "enabled": True},
                {"id": "daily_anomaly_hunter", "enabled": True},
                {"id": "coffee", "enabled": True},
            ]
        },
    )
    conflict_map = {it["id"]: it["enabled"] for it in conflict_saved["config"]["Routine Items"]}
    assert conflict_map["daily_anomaly"] is True
    assert conflict_map["daily_anomaly_hunter"] is False
    assert conflict_map["coffee"] is True

    str_list_saved = cat.update_task_config(
        "DailyRoutineTask",
        {"Routine Items": ["daily_anomaly_hunter", "daily_claim"]},
    )
    str_items = str_list_saved["config"]["Routine Items"]
    assert len(str_items) == 10
    str_map = {it["id"]: it["enabled"] for it in str_items}
    assert str_map["daily_anomaly_hunter"] is True
    assert str_map["daily_anomaly"] is False
    assert str_map["daily_claim"] is True
    assert str_map["coffee"] is False

    empty_saved = cat.update_task_config("DailyRoutineTask", {"Routine Items": []})
    assert len(empty_saved["config"]["Routine Items"]) == 10
    assert all(it["enabled"] is False for it in empty_saved["config"]["Routine Items"])

    # 2. AnomalyPilgrimage: weekly boss options translated to Chinese while preserving raw English values
    ap = cat.get_task_config_detail("AnomalyPilgrimage")
    assert json.dumps(ap, ensure_ascii=False)
    assert ap["name"] == "异象巡礼"
    ap_fields = {f["key"]: f for f in ap["fields"]}
    target = ap_fields["目标"]
    assert target["kind"] == "multi_selection"
    assert target["label"] == "目标"
    assert _has_cjk(target["description"])
    expected_weekly = {
        "Good Boy Stamp": "墨菲克斯",
        "Dress Sleeves of Vanity": "永不谢幕的阿拉克涅",
        "Eternal Memory": "讨债人",
        "Hollowflower Seeds": "贵腐巢母",
        "Smoldering Branch": "审判官",
    }
    assert target["option_labels"] == expected_weekly
    assert {o["value"]: o["label"] for o in target["options"]} == expected_weekly
    ap_saved = cat.update_task_config("AnomalyPilgrimage", {"目标": ["Good Boy Stamp", "Eternal Memory"]})
    assert ap_saved["config"]["目标"] == ["Good Boy Stamp", "Eternal Memory"]

    # 3. AnomalyHunter: world boss options translated to Chinese with raw English values preserved
    ah = cat.get_task_config_detail("AnomalyHunter")
    ah_fields = {f["key"]: f for f in ah["fields"]}
    hunt_target = ah_fields["追猎目标"]
    assert hunt_target["kind"] == "select"
    expected_world = {
        "A Page from Delusion's Shore": "黑之书",
        "Charging Knight Spark Plug": "无首铁驭",
        "Colorful Ticket Stub": "斑蝶",
        "Confessional Flower Seed": "塞润尼缇",
        "Nest Guard Fragment": "囿巢鸟",
        "Tear of the Sea": "海囚",
        "Water Moon Pick": "音霸魔王",
    }
    assert hunt_target["option_labels"] == expected_world

    # 4. CoffeeTask, FishingTask, trigger _enabled, and global config options translated to Chinese
    coffee_fields = {f["key"]: f for f in cat.get_task_config_detail("CoffeeTask")["fields"]}
    assert coffee_fields["补货时长"]["option_labels"]["auto"] == "自动"
    assert coffee_fields["价格表"]["option_labels"]["disabled"] == "禁用"

    fishing_fields = {f["key"]: f for f in cat.get_task_config_detail("FishingTask")["fields"]}
    assert fishing_fields["Exit After Task"]["label"] == "任务完成后退出游戏"
    assert _has_cjk(fishing_fields["Exit After Task"]["description"])

    combat_fields = {f["key"]: f for f in cat.get_task_config_detail("AutoCombatTask")["fields"]}
    assert combat_fields["_enabled"]["label"] == "启用此触发器"

    globals_by_key = {g["key"]: g for g in cat.list_global_configs()}
    audio_fields = {f["key"]: f for f in globals_by_key["Background Audio Routing"]["fields"]}
    assert audio_fields["Background Output Device"]["option_labels"]["DefaultRenderDevice"] == "默认输出设备"

    # 5. Asset option fallback works even if upstream config_type had empty options (e.g. cwd != repo_root)
    dummy_default: dict[str, Any] = {"目标": []}
    dummy_type: dict[str, Any] = {"目标": {"options_available": [], "allow_duplication": True}}
    cat._apply_asset_option_fallbacks("AnomalyPilgrimage", dummy_default, dummy_type)
    assert set(dummy_type["目标"]["options_available"]) == set(expected_weekly.keys())


def test_wanmei_enter_game_no_suicide_loop_and_error_surfacing(tmp_path: Path):
    """Regression: never re-click hidden .start-game-btn during Wanmei startup; surface real errors."""
    import asyncio
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    # 1. Realistic Wanmei cloud flow:
    #    .start-game-btn -> .loading-layer -> .nodelist-popup -> .consume-duration-popup
    #    -> hidden .queue-popup (cloud/game/start in flight)
    #    -> We()/Le() (.home-layer.hide, .game-container visible, .game-loading-layer visible) for many polls
    #    -> onFirstFrame (has_stream=True)
    #    MUST click .start-game-btn EXACTLY ONCE (never kill qn with qn.exitGame()).
    cap = _FakeCapture()
    cap.dom.update(
        {
            "home_layer_visible": True,
            "loading_layer_visible": False,
            "start_game_btn_visible": True,
            "queue_popup_present": False,
            "remind_popup_visible": False,
            "remind_popup_text": "",
            "game_loading_visible": False,
            "game_container_visible": False,
        }
    )
    phase = {"step": "lobby", "polls_in_loading": 0, "start_clicks": 0, "captured_start_js": ""}
    orig_eval = cap.evaluate_js

    def _wanmei_sim_eval(script: str, arg: Any = None):
        if "login_after_visible" in script:
            st = phase["step"]
            if st == "pre_loading":
                phase["polls_in_loading"] += 1
                if phase["polls_in_loading"] >= 2:
                    phase["step"] = "nodelist"
                    cap.dom["loading_layer_visible"] = False
                    cap.dom["node_popup_visible"] = True
            elif st == "after_consume":
                phase["polls_in_loading"] += 1
                if phase["polls_in_loading"] == 1:
                    cap.dom["queue_popup_present"] = True
                elif phase["polls_in_loading"] >= 3:
                    # We() + Le() ran: .home-layer has .hide, .game-container + .game-loading-layer visible
                    phase["step"] = "game_starting"
                    phase["polls_in_loading"] = 0
                    cap.dom["queue_popup_present"] = False
                    cap.dom["home_layer_visible"] = False
                    cap.dom["login_after_visible"] = False
                    cap.dom["start_game_btn_visible"] = False
                    cap.dom["game_container_visible"] = True
                    cap.dom["game_loading_visible"] = True
            elif st == "game_starting":
                phase["polls_in_loading"] += 1
                # Stay in .game-loading-layer for 8 polls (well past click cooldown!)
                if phase["polls_in_loading"] >= 8:
                    cap.dom["game_loading_visible"] = False
                    cap.has_stream = True
                    phase["step"] = "in_game"
            return dict(cap.dom)

        if "dismiss_first_login" in script:
            if phase["step"] == "nodelist":
                phase["step"] = "consume"
                cap.dom["node_popup_visible"] = False
                cap.dom["consume_popup_visible"] = True
                return {"action": "select_node_and_confirm", "message": ""}
            if phase["step"] == "consume":
                phase["step"] = "after_consume"
                phase["polls_in_loading"] = 0
                cap.dom["consume_popup_visible"] = False
                return {"action": "confirm_consume_duration", "message": ""}
            return {"action": "", "message": ""}

        if "start-game-btn" in script:
            phase["start_clicks"] += 1
            phase["captured_start_js"] = script
            phase["step"] = "pre_loading"
            phase["polls_in_loading"] = 0
            cap.dom["loading_layer_visible"] = True
            return "clicked"

        return orig_eval(script, arg)

    cap.evaluate_js = _wanmei_sim_eval  # type: ignore[method-assign]
    mgr = WanmeiCloudManager(
        capture_getter=lambda: cap,
        settings_getter=lambda: {"cloud": {"queue_timeout": 30}},
        logs_dir=tmp_path / "logs1",
        sessions_dir=tmp_path / "sess1",
    )
    res = mgr.enter_game(timeout=15.0, poll_interval=0.05, hydration_timeout=0.2)
    assert res["ok"] is True
    assert res["state"] == "in_game"
    assert phase["start_clicks"] == 1
    assert "getBoundingClientRect" in phase["captured_start_js"]
    assert ".home-layer" in phase["captured_start_js"]
    assert ".game-loading-layer" in phase["captured_start_js"]
    assert ".queue-popup" in phase["captured_start_js"]

    # 2. Fatal browser/environment compatibility remind-popup fails fast with exact message
    cap_env = _FakeCapture()
    cap_env.dom.update(
        {
            "home_layer_visible": True,
            "start_game_btn_visible": True,
            "remind_popup_visible": True,
            "remind_popup_text": "当前环境不满足云游戏运行要求。请更新或切换浏览器后再试。",
            "prompt_text": "当前环境不满足云游戏运行要求。请更新或切换浏览器后再试。",
        }
    )
    env_mgr = WanmeiCloudManager(
        capture_getter=lambda: cap_env,
        settings_getter=lambda: {"cloud": {"queue_timeout": 15}},
        logs_dir=tmp_path / "logs2",
        sessions_dir=tmp_path / "sess2",
    )
    env_res = env_mgr.enter_game(timeout=10.0, poll_interval=0.05, hydration_timeout=0.1)
    assert env_res["ok"] is False
    assert "当前环境不满足云游戏运行要求" in env_res["message"]

    # 3. Repeated transient remind-popup errors (e.g. 数据返回异常) fail fast after 5 occurrences
    cap_err = _FakeCapture()
    cap_err.dom.update(
        {
            "home_layer_visible": True,
            "loading_layer_visible": False,
            "start_game_btn_visible": True,
            "queue_popup_present": False,
            "remind_popup_visible": False,
            "remind_popup_text": "",
        }
    )
    cap_err.get_recent_console_errors = lambda limit=5: ["console.error: cloud/game/start 500"]  # type: ignore[attr-defined]
    err_state = {"clicks": 0, "dismissed": 0}
    orig_err_eval = cap_err.evaluate_js

    def _err_sim_eval(script: str, arg: Any = None):
        if "login_after_visible" in script:
            return dict(cap_err.dom)
        if "dismiss_first_login" in script:
            if cap_err.dom.get("remind_popup_visible"):
                err_state["dismissed"] += 1
                cap_err.dom["remind_popup_visible"] = False
                cap_err.dom["remind_popup_text"] = ""
                return {"action": "dismiss_remind_popup", "message": "数据返回异常"}
            return {"action": "", "message": ""}
        if "start-game-btn" in script:
            err_state["clicks"] += 1
            cap_err.dom["remind_popup_visible"] = True
            cap_err.dom["remind_popup_text"] = "数据返回异常"
            return "clicked"
        return orig_err_eval(script, arg)

    cap_err.evaluate_js = _err_sim_eval  # type: ignore[method-assign]
    err_mgr = WanmeiCloudManager(
        capture_getter=lambda: cap_err,
        settings_getter=lambda: {"cloud": {"queue_timeout": 15}},
        logs_dir=tmp_path / "logs3",
        sessions_dir=tmp_path / "sess3",
    )
    err_res = err_mgr.enter_game(timeout=15.0, poll_interval=0.05, hydration_timeout=0.1)
    assert err_res["ok"] is False
    assert "数据返回异常" in err_res["message"]
    assert err_state["dismissed"] == 5

    # 4. Repeated silent launch aborts (Zn() returning from .game-loading-layer to .home-layer)
    #    surface a clear failure including recent console errors instead of looping forever.
    cap_abort = _FakeCapture()
    cap_abort.dom.update(
        {
            "home_layer_visible": True,
            "loading_layer_visible": False,
            "start_game_btn_visible": True,
            "queue_popup_present": False,
            "game_loading_visible": False,
            "game_container_visible": False,
        }
    )
    cap_abort.get_recent_console_errors = lambda limit=5: ["pageerror: WebRTC connect failed"]  # type: ignore[attr-defined]
    ab_state = {"in_launch": False, "clicks": 0}
    orig_ab_eval = cap_abort.evaluate_js

    def _abort_sim_eval(script: str, arg: Any = None):
        if "login_after_visible" in script:
            if ab_state["in_launch"]:
                # Next poll after entering game_loading_visible, simulate Zn() returning to lobby
                ab_state["in_launch"] = False
                res_dom = dict(cap_abort.dom)
                cap_abort.dom["home_layer_visible"] = True
                cap_abort.dom["login_after_visible"] = True
                cap_abort.dom["start_game_btn_visible"] = True
                cap_abort.dom["game_loading_visible"] = False
                cap_abort.dom["game_container_visible"] = False
                return res_dom
            return dict(cap_abort.dom)
        if "dismiss_first_login" in script:
            return {"action": "", "message": ""}
        if "start-game-btn" in script:
            ab_state["clicks"] += 1
            ab_state["in_launch"] = True
            cap_abort.dom["home_layer_visible"] = False
            cap_abort.dom["login_after_visible"] = False
            cap_abort.dom["start_game_btn_visible"] = False
            cap_abort.dom["game_loading_visible"] = True
            cap_abort.dom["game_container_visible"] = True
            return "clicked"
        return orig_ab_eval(script, arg)

    cap_abort.evaluate_js = _abort_sim_eval  # type: ignore[method-assign]
    ab_mgr = WanmeiCloudManager(
        capture_getter=lambda: cap_abort,
        settings_getter=lambda: {"cloud": {"queue_timeout": 15}},
        logs_dir=tmp_path / "logs4",
        sessions_dir=tmp_path / "sess4",
    )
    ab_res = ab_mgr.enter_game(timeout=15.0, poll_interval=0.05, hydration_timeout=0.1)
    assert ab_res["ok"] is False
    assert "WebRTC connect failed" in ab_res["message"]
    assert ab_state["clicks"] == 5

    # 5. HeadlessBrowserCaptureMethod._detect_live_game_stream_async includes canvas#WelinkGameVideo
    #    and get_recent_console_errors() returns bounded errors.
    captured_detect_scripts: list[str] = []

    class _FakeFrame:
        async def evaluate(self, script: str):
            captured_detect_scripts.append(script)
            return True

    class _FakePage:
        def __init__(self) -> None:
            self.main_frame = _FakeFrame()
            self.frames = [self.main_frame]

    hb = HeadlessBrowserCaptureMethod.__new__(HeadlessBrowserCaptureMethod)
    hb.page = _FakePage()
    hb._console_errors = [f"err-{i}" for i in range(10)]
    assert hb.get_recent_console_errors(limit=3) == ["err-7", "err-8", "err-9"]
    assert asyncio.run(hb._detect_live_game_stream_async()) is True
    assert captured_detect_scripts and "canvas#WelinkGameVideo" in captured_detect_scripts[0]
    assert ".game-loading-layer" in captured_detect_scripts[0]


def test_runtime_services_and_globals_worker_thread_init():
    import threading
    from ok.util.handler import ExitEvent
    import src.runtime.services as nte_services
    from src.events import communicate
    from src.globals import Globals
    from src.runtime.services import RuntimeServices

    worker_result: dict[str, Any] = {}
    worker_errors: list[BaseException] = []
    exit_event = ExitEvent()
    globals_holder: list[Globals] = []

    try:
        res = install_hooks()
        assert res["nte_runtime_services_init"] is True
        assert res["nte_sound_context"] is True
        assert res["nte_sound_capture"] is True

        def _worker() -> None:
            try:
                assert threading.current_thread() is not threading.main_thread()
                rs = RuntimeServices()
                assert isinstance(rs._stop_event, threading.Event)
                assert rs._stop_event.is_set() is False
                assert rs._started is False
                assert rs._openvino_futures == {}
                assert set(rs._openvino_model_locks.keys()) == set(nte_services._OPENVINO_MODELS.keys())
                assert rs.get_openvino_detector("target", wait=False) is None

                rs.start(preload_models=())
                assert rs._started is True
                rs.stop()
                assert rs._stop_event.is_set() is True

                g = Globals(exit_event)
                globals_holder.append(g)
                assert isinstance(g._runtime_services, RuntimeServices)
                assert set(g._runtime_services._openvino_model_locks.keys()) == set(
                    nte_services._OPENVINO_MODELS.keys()
                )
                assert g._runtime_services._stop_event.is_set() is False
                g.stop()
                assert g._runtime_services._stop_event.is_set() is True
                worker_result["ok"] = True
            except BaseException as exc:
                worker_errors.append(exc)

        worker = threading.Thread(target=_worker, name="HeadlessTaskWorker")
        worker.start()
        worker.join(timeout=10.0)
        assert not worker.is_alive()
        assert not worker_errors, f"Worker thread failed: {worker_errors[0]!r}"
        assert worker_result.get("ok") is True
    finally:
        for g in globals_holder:
            try:
                communicate.start_success.disconnect(g._start_runtime_services)
            except Exception:
                pass
        exit_event.set()
        uninstall_hooks()

    # Verify uninstall_hooks() restores the original main-thread guard cleanly.
    restored_errors: list[BaseException] = []

    def _post_uninstall_worker() -> None:
        try:
            RuntimeServices()
        except BaseException as exc:
            restored_errors.append(exc)

    worker_after = threading.Thread(target=_post_uninstall_worker, name="HeadlessTaskWorker")
    worker_after.start()
    worker_after.join(timeout=10.0)
    assert not worker_after.is_alive()
    assert len(restored_errors) == 1
    assert isinstance(restored_errors[0], RuntimeError)
    assert "main thread" in str(restored_errors[0])


def test_build_chromium_launch_args_screen_info_flag():
    from plugins.headless_cloud.headless_browser import build_chromium_launch_args

    headless_args = build_chromium_launch_args(1920, 1080, headless=True)
    assert "--screen-info={1920x1080}" in headless_args
    assert "--window-size=1920,1080" in headless_args

    custom_args = build_chromium_launch_args(2560, 1440, headless=True)
    assert "--screen-info={2560x1440}" in custom_args

    headed_args = build_chromium_launch_args(1920, 1080, headless=False)
    assert "--screen-info={1920x1080}" not in headed_args


def test_live_headless_chromium_cdp_screen_metrics_1920x1080(tmp_path: Path):
    """Live headless Chromium + CDP Emulation.setDeviceMetricsOverride sets window.screen to 1920x1080."""
    import socket
    import subprocess
    import threading
    import time
    import urllib.request
    import pytest
    from playwright.sync_api import sync_playwright

    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    with sync_playwright() as pw:
        exe = Path(pw.chromium.executable_path)
    if not exe.is_file():
        pytest.skip(f"Playwright Chromium not installed at {exe}")

    # Pick an ephemeral free localhost port for shared CDP Chromium (launched WITHOUT --screen-info,
    # reproducing headless Chromium's default 800x600 screen before CDP Emulation override).
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        cdp_port = int(s.getsockname()[1])

    cdp_profile = tmp_path / "shared_cdp_profile"
    cdp_profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            str(exe),
            "--headless=new",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={cdp_profile}",
            "--window-size=1920,1080",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cap = None
    standalone_cap = None
    try:
        cdp_ready = False
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/version", timeout=1.0) as resp:
                    if resp.status == 200:
                        cdp_ready = True
                        break
            except Exception:
                time.sleep(0.1)
        assert cdp_ready, f"Shared headless Chromium did not expose CDP on port {cdp_port}"

        exit_event = threading.Event()
        cap = HeadlessBrowserCaptureMethod(
            {
                "url": "data:text/html,<!doctype html><html><body>screen-test-1</body></html>",
                "resolution": (1920, 1080),
                "headless": True,
                "capture": "screenshot",
                "cdp_url": f"http://127.0.0.1:{cdp_port}",
                "audio_capture": False,
            },
            exit_event,
        )
        cap.start_browser()
        assert cap.connected() is True

        metrics_js = (
            "() => ({width: window.screen.width, height: window.screen.height, "
            "availWidth: window.screen.availWidth, availHeight: window.screen.availHeight, "
            "innerWidth: window.innerWidth, innerHeight: window.innerHeight})"
        )
        m1 = cap.evaluate_js(metrics_js)
        assert m1 == {
            "width": 1920,
            "height": 1080,
            "availWidth": 1920,
            "availHeight": 1080,
            "innerWidth": 1920,
            "innerHeight": 1080,
        }

        # Verify screen override persists across subsequent navigation
        assert cap.goto_url("data:text/html,<!doctype html><html><body>screen-test-2</body></html>") is True
        m2 = cap.evaluate_js(metrics_js)
        assert m2["width"] == 1920
        assert m2["height"] == 1080
        assert m2["availWidth"] == 1920
        assert m2["availHeight"] == 1080

        # Also verify standalone headless launch (with --screen-info={1920x1080} + CDP override)
        standalone_cap = HeadlessBrowserCaptureMethod(
            {
                "url": "data:text/html,<!doctype html><html><body>standalone-screen</body></html>",
                "resolution": (1920, 1080),
                "headless": True,
                "capture": "screenshot",
                "profile_root": str(tmp_path / "standalone_profiles"),
                "account_tag": "screen_standalone",
                "executable_path": str(exe),
                "cdp_url": "",
                "audio_capture": False,
            },
            threading.Event(),
        )
        standalone_cap.start_browser()
        assert standalone_cap.connected() is True
        m3 = standalone_cap.evaluate_js(metrics_js)
        assert m3["width"] == 1920
        assert m3["height"] == 1080
        assert m3["availWidth"] == 1920
        assert m3["availHeight"] == 1080
    finally:
        if standalone_cap is not None:
            standalone_cap.close()
        if cap is not None:
            cap.close()
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except Exception:
            proc.kill()
            proc.wait(timeout=5.0)


def test_webrtc_frame_handles_concurrent_close_without_attribute_error():
    """_webrtc_frame() and _install_tap_async() safely return None when self._webrtc becomes None concurrently."""
    import asyncio
    import threading
    import time
    import types

    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    class _FakeReceiver:
        def __init__(self) -> None:
            self.url = "ws://127.0.0.1:12345/token"
            self.disconnected = False
            self.requested = False

        def disconnect(self) -> None:
            self.disconnected = True

        def request(self) -> None:
            self.requested = True
            return None

    class _FakePage:
        def __init__(self) -> None:
            self.main_frame = types.SimpleNamespace(url="https://yh.wanmei.com/cloud/")
            self.frames = [self.main_frame]

        def is_closed(self) -> bool:
            return False

    # Case 1: self._webrtc is set to None concurrently during _install_tap_async (non-ok result)
    hb = HeadlessBrowserCaptureMethod.__new__(HeadlessBrowserCaptureMethod)
    hb.exit_event = threading.Event()
    hb.page = _FakePage()
    hb._size = (1920, 1080)
    hb._webrtc = _FakeReceiver()
    hb._next_tap_check = 0.0
    hb._tap_offset = (0.0, 0.0)

    def _run_quietly_clears_webrtc_err(coro, timeout=12.0):
        coro.close()
        hb._webrtc = None
        return ("error", None)

    hb._run_quietly = _run_quietly_clears_webrtc_err  # type: ignore[method-assign]
    assert hb._webrtc_frame() is None

    # Case 2: self._webrtc is set to None concurrently during _install_tap_async (ok result before request())
    hb._webrtc = _FakeReceiver()
    hb._next_tap_check = 0.0

    def _run_quietly_clears_webrtc_ok(coro, timeout=12.0):
        coro.close()
        hb._webrtc = None
        return ("ok", (0.0, 0.0))

    hb._run_quietly = _run_quietly_clears_webrtc_ok  # type: ignore[method-assign]
    assert hb._webrtc_frame() is None

    # Case 3: exit_event set while _webrtc is None (should not instantiate or call request())
    hb._webrtc = None
    hb._next_tap_check = time.monotonic() + 60.0
    hb.exit_event.set()
    assert hb._webrtc_frame() is None

    # Case 4: _install_tap_async when self._webrtc is None
    hb.exit_event.clear()
    hb._webrtc = None
    assert asyncio.run(hb._install_tap_async()) == ("no-video", None)


def test_headless_cloud_logger_preserves_console_handler_across_ok_resets(tmp_path: Path, monkeypatch):
    """headless_cloud logger keeps a single stdout StreamHandler across repeated OK(...) handler resets."""
    import io
    import logging
    import sys
    import types

    root_logger = logging.getLogger()
    ok_logger = logging.getLogger("ok")
    hc_logger = logging.getLogger("headless_cloud")
    child_logger = logging.getLogger("headless_cloud.wanmei")

    orig_root_handlers = list(root_logger.handlers)
    orig_root_level = root_logger.level
    orig_ok_handlers = list(ok_logger.handlers)
    orig_hc_handlers = list(hc_logger.handlers)
    orig_hc_level = hc_logger.level

    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    try:
        root_logger.handlers = []
        hc_logger.handlers = []
        root_logger.setLevel(logging.INFO)
        hc_logger.setLevel(logging.NOTSET)

        rt = HeadlessRuntime(
            settings_path=tmp_path / "headless_cloud.json",
            configs_dir=tmp_path / "configs",
            logs_dir=tmp_path / "logs",
        )

        # Fake OK class that mimics ok.util.logger.config_logger wiping root_logger.handlers = []
        class _FakeOK:
            def __init__(self, _cfg: dict[str, Any]) -> None:
                logging.getLogger().handlers = []
                self.device_manager = types.SimpleNamespace(
                    update_browser_device=lambda: None,
                    config={},
                    capture_method=None,
                    interaction=None,
                    device_dict={"browser": {"connected": False}},
                )

            def quit(self) -> None:
                pass

        fake_ok_mod = types.ModuleType("ok")
        fake_ok_mod.OK = _FakeOK  # type: ignore[attr-defined]
        fake_ok_mod.og = types.SimpleNamespace()  # type: ignore[attr-defined]
        fake_src_cfg_mod = types.ModuleType("src.config")
        fake_src_cfg_mod.config = {"window_title": "NTE", "supported_resolution": {"ratio": "16:9"}}  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "ok", fake_ok_mod)
        monkeypatch.setitem(sys.modules, "src.config", fake_src_cfg_mod)
        monkeypatch.setattr(rt, "bootstrap", lambda: {})
        monkeypatch.setattr("plugins.headless_cloud.runtime.install_non_gui_upstream_patches", lambda: None)

        # Run 1: OK(...) wipes root handlers -> _ensure_logging_handlers restores log_buffer + stdout handler
        rt.ensure_ok_initialized()
        hc_stream_handlers_1 = [
            h for h in hc_logger.handlers if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        ]
        assert len(hc_stream_handlers_1) == 1
        assert rt.log_buffer in root_logger.handlers

        child_logger.info("run1-console-marker")
        assert buf.getvalue().count("run1-console-marker") == 1
        assert any("run1-console-marker" in e["message"] for e in rt.log_buffer.recent(20))

        # Run 2: shutdown + re-init OK(...) wipes root handlers again -> STILL exactly 1 console handler (no dupes)
        rt.shutdown_ok()
        rt.ensure_ok_initialized()
        hc_stream_handlers_2 = [
            h for h in hc_logger.handlers if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        ]
        assert len(hc_stream_handlers_2) == 1
        assert hc_stream_handlers_2[0] is hc_stream_handlers_1[0]

        child_logger.info("run2-console-marker")
        assert buf.getvalue().count("run2-console-marker") == 1
        assert any("run2-console-marker" in e["message"] for e in rt.log_buffer.recent(20))
    finally:
        root_logger.handlers = orig_root_handlers
        root_logger.setLevel(orig_root_level)
        ok_logger.handlers = orig_ok_handlers
        hc_logger.handlers = orig_hc_handlers
        hc_logger.setLevel(orig_hc_level)


def test_wanmei_ingame_display_metrics_logging_and_pillarbox_warning(tmp_path: Path, caplog):
    """WanmeiCloudManager logs display metrics on entering in_game and warns on letterbox/pillarbox."""
    import logging

    cap = _FakeCapture()
    cap.has_stream = True
    cap.dom["screen"] = {"width": 1920, "height": 1080, "avail_width": 1920, "avail_height": 1080}
    cap.dom["viewport"] = {"width": 1920, "height": 1080}
    cap.dom["welink_video"] = {
        "present": True,
        "tag": "video",
        "visible": True,
        "left": 0,
        "top": 0,
        "width": 1920,
        "height": 1080,
        "video_width": 1920,
        "video_height": 1080,
    }

    mgr = WanmeiCloudManager(
        capture_getter=lambda: cap,
        settings_getter=lambda: {"cloud": {"url": DEFAULT_CLOUD_URL}, "maintenance": {"enabled": False}},
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    with caplog.at_level(logging.INFO, logger="headless_cloud.wanmei"):
        st = mgr.inspect_state()
    assert st["state"] == "in_game"
    assert any("window.screen=1920x1080" in r.message and "viewport=1920x1080" in r.message for r in caplog.records)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)

    # Reset out of in_game, then re-enter with 800x600 screen causing 1440x1080 pillarboxed video
    caplog.clear()
    cap.has_stream = False
    assert mgr.inspect_state()["state"] == "logged_in_lobby"

    cap.has_stream = True
    cap.dom["screen"] = {"width": 800, "height": 600, "avail_width": 800, "avail_height": 600}
    cap.dom["viewport"] = {"width": 1920, "height": 1080}
    cap.dom["welink_video"] = {
        "present": True,
        "tag": "video",
        "visible": True,
        "left": 240,
        "top": 0,
        "width": 1440,
        "height": 1080,
        "video_width": 800,
        "video_height": 600,
    }
    with caplog.at_level(logging.INFO, logger="headless_cloud.wanmei"):
        res = mgr.enter_game(timeout=5.0, poll_interval=0.05, hydration_timeout=0.1)
    assert res["ok"] is True
    assert any("window.screen=800x600" in r.message and "rect=(240,0,1440x1080)" in r.message for r in caplog.records)
    assert any(
        r.levelno == logging.WARNING and "letterboxed/pillarboxed" in r.message
        for r in caplog.records
    )


def test_nte_browser_interaction_welink_delta_move_timing_and_diagnostics(caplog, monkeypatch):
    """NteBrowserInteraction enforces 1px delta pre-move, hover settle, >=50ms hold, and gated diagnostics."""
    import asyncio
    import logging

    events: list[tuple[str, Any]] = []
    sleeps: list[float] = []
    orig_sleep = asyncio.sleep

    async def _recording_sleep(delay: float, *args: Any, **kwargs: Any):
        sleeps.append(float(delay))
        events.append(("sleep", float(delay)))
        return await orig_sleep(0)

    class _FakeMouse:
        async def move(self, x: float, y: float) -> None:
            events.append(("move", (x, y)))

        async def down(self, button: str = "left") -> None:
            events.append(("down", button))

        async def up(self, button: str = "left") -> None:
            events.append(("up", button))

        async def wheel(self, dx: float, dy: float) -> None:
            events.append(("wheel", (dx, dy)))

    class _FakePage:
        def __init__(self) -> None:
            self.mouse = _FakeMouse()
            self.eval_calls = 0

        async def evaluate(self, _script: str, _arg: Any = None) -> dict[str, Any]:
            self.eval_calls += 1
            return {
                "hit": "video#WelinkGameVideo",
                "active": "video#WelinkGameVideo",
                "pointerLock": "null",
                "hasFocus": True,
            }

    class _FakeAsyncCapture:
        width = 1920
        height = 1080

        def __init__(self) -> None:
            self.page = _FakePage()

        def run_in_loop(self, coro: Any) -> Any:
            return asyncio.run(coro)

    monkeypatch.setattr("plugins.headless_cloud.browser_interaction.asyncio.sleep", _recording_sleep)

    cap = _FakeAsyncCapture()
    inter = NteBrowserInteraction(cap)

    # 1. click(958, 934, down_time=0.02) -> move(957, 933) -> move(958, 934) -> hover >= 0.04s -> down -> hold >= 0.05s -> up
    with caplog.at_level(logging.INFO, logger="headless_cloud.browser_interaction"):
        inter.click(958, 934, down_time=0.02)

        assert events[0] == ("move", (957.0, 933.0))
        assert events[1] == ("move", (958.0, 934.0))
        assert events[2][0] == "sleep" and events[2][1] >= 0.04
        assert events[3] == ("down", "left")
        assert events[4][0] == "sleep" and events[4][1] >= 0.05
        assert events[5] == ("up", "left")
        assert cap.page.eval_calls == 1
        assert any("first_click" in r.message and "video#WelinkGameVideo" in r.message for r in caplog.records)

        # Clicks #2..#4 at the same point do NOT spam diagnostic logs; Click #5 logs once; Click #6 does not re-log
        caplog.clear()
        for _ in range(3):
            inter.click(958, 934, down_time=0.02)
        assert cap.page.eval_calls == 1
        assert not caplog.records

        inter.click(958, 934, down_time=0.02)  # 5th consecutive click at (958, 934)
        assert cap.page.eval_calls == 2
        assert any("repeated_click(5x)" in r.message for r in caplog.records)

        caplog.clear()
        inter.click(958, 934, down_time=0.02)  # 6th consecutive click -> already logged for this pos
        assert cap.page.eval_calls == 2
        assert not caplog.records

    # 2. click(-1, -1, down_time=0.01) still enforces >= 0.05s hold without moving
    events.clear()
    inter.click(-1, -1, down_time=0.01, key="right")
    assert events[0] == ("down", "right")
    assert events[1][0] == "sleep" and events[1][1] >= 0.05
    assert events[2] == ("up", "right")

    # 3. Smart delta move: distinct target uses 1-step move; same-position move uses 2-step 1px delta (including (0, 0) edge clamp)
    events.clear()
    inter.move(0, 0)  # previous pos was (958, 934) -> distinct target -> 1-step move
    assert events == [("move", (0.0, 0.0))]

    events.clear()
    inter.move(0, 0)  # same pos (0, 0) -> 2-step edge-clamped delta move (1, 1) -> (0, 0)
    assert events == [("move", (1.0, 1.0)), ("move", (0.0, 0.0))]

    events.clear()
    inter.move(500, 400)  # distinct target from (0, 0) -> 1-step move
    assert events == [("move", (500.0, 400.0))]

    events.clear()
    inter.move(500, 400)  # same pos -> 2-step delta move (499, 399) -> (500, 400)
    assert events == [("move", (499.0, 399.0)), ("move", (500.0, 400.0))]

    # 4. mouse_down() uses 1-step move on distinct target, 2-step delta on same target + hover settle before down
    events.clear()
    inter.mouse_down(300, 200, key="left")
    assert events[0] == ("move", (300.0, 200.0))
    assert events[1][0] == "sleep" and events[1][1] >= 0.02
    assert events[2] == ("down", "left")

    events.clear()
    inter.mouse_down(300, 200, key="left")
    assert events[0] == ("move", (299.0, 199.0))
    assert events[1] == ("move", (300.0, 200.0))
    assert events[2][0] == "sleep" and events[2][1] >= 0.02
    assert events[3] == ("down", "left")

    # 5. scroll() uses 1-step move on distinct target, 2-step delta on same target before incremental wheel ticks
    events.clear()
    inter.scroll(640, 360, -2)
    assert events[0] == ("move", (640.0, 360.0))
    assert events[1][0] == "sleep" and events[1][1] >= 0.01
    assert events[2] == ("wheel", (0, 120))
    assert events[3][0] == "sleep" and events[3][1] >= 0.01
    assert events[4] == ("wheel", (0, 120))

    events.clear()
    inter.scroll(640, 360, -2)
    assert events[0] == ("move", (639.0, 359.0))
    assert events[1] == ("move", (640.0, 360.0))
    assert events[2][0] == "sleep" and events[2][1] >= 0.01
    assert events[3] == ("wheel", (0, 120))
    assert events[4][0] == "sleep" and events[4][1] >= 0.01
    assert events[5] == ("wheel", (0, 120))


def test_nte_browser_interaction_release_and_press_and_slow_input_warning(caplog, monkeypatch):
    """release_and_press executes key-up + key-press in one run_in_loop call; slow CDP calls emit throttled warnings."""
    import asyncio
    import logging

    kb_events: list[tuple[str, Any]] = []
    loop_calls = [0]
    orig_sleep = asyncio.sleep

    async def _recording_sleep(delay: float, *args: Any, **kwargs: Any):
        kb_events.append(("sleep", float(delay)))
        return await orig_sleep(0)

    class _FakeKeyboard:
        async def down(self, key: str) -> None:
            kb_events.append(("down", key))

        async def up(self, key: str) -> None:
            kb_events.append(("up", key))

        async def press(self, key: str, delay: float = 0) -> None:
            kb_events.append(("press", (key, delay)))

    class _FakePage:
        def __init__(self) -> None:
            self.keyboard = _FakeKeyboard()

    class _FakeAsyncCapture:
        width = 1920
        height = 1080

        def __init__(self) -> None:
            self.page = _FakePage()

        def run_in_loop(self, coro: Any) -> Any:
            loop_calls[0] += 1
            return asyncio.run(coro)

    monkeypatch.setattr("plugins.headless_cloud.browser_interaction.asyncio.sleep", _recording_sleep)
    cap = _FakeAsyncCapture()
    inter = NteBrowserInteraction(cap)

    inter.send_key_down("w")
    assert "w" in inter._pressed_keys
    kb_events.clear()
    loop_calls[0] = 0

    inter.release_and_press("w", "f")
    assert loop_calls[0] == 1  # single CDP run_in_loop round-trip
    assert "w" not in inter._pressed_keys
    assert "f" not in inter._pressed_keys
    assert kb_events[0] == ("up", "w")
    assert kb_events[1] == ("down", "f")
    assert kb_events[2][0] == "sleep" and kb_events[2][1] >= 0.05
    assert kb_events[3] == ("up", "f")

    # Slow-input warning telemetry (> 1.5s) is emitted once and throttled within cooldown
    fake_clock = [100.0]

    def _monotonic() -> float:
        return fake_clock[0]

    def _slow_run_in_loop(coro: Any) -> Any:
        fake_clock[0] += 2.2
        return asyncio.run(coro)

    monkeypatch.setattr("plugins.headless_cloud.browser_interaction.time.monotonic", _monotonic)
    cap.run_in_loop = _slow_run_in_loop  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING, logger="headless_cloud.browser_interaction"):
        inter.send_key("f")
        assert len(caplog.records) == 1
        assert "Slow headless browser send_key(f)" in caplog.records[0].message
        assert "2.20s" in caplog.records[0].message

        # Second slow call 2.2s later is within 10s cooldown -> throttled
        inter.send_key("f")
        assert len(caplog.records) == 1

        # After cooldown elapses -> warns again
        fake_clock[0] += 11.0
        inter.send_key("f")
        assert len(caplog.records) == 2


def test_wanmei_cloud_focuses_game_surface_on_ingame_transition(tmp_path: Path):
    """WanmeiCloudManager calls focus_game_surface() on in_game transition and tolerates errors."""
    cap = _FakeCapture()
    mgr = WanmeiCloudManager(
        capture_getter=lambda: cap,
        settings_getter=lambda: {"cloud": {"url": DEFAULT_CLOUD_URL}, "maintenance": {"enabled": False}},
        logs_dir=tmp_path / "logs",
        sessions_dir=tmp_path / "sessions",
    )

    # Lobby state does not call focus_game_surface()
    assert mgr.inspect_state()["state"] == "logged_in_lobby"
    assert cap.focused == 0

    # Transition to in_game triggers focus_game_surface() once
    cap.has_stream = True
    assert mgr.inspect_state()["state"] == "in_game"
    assert cap.focused == 1

    # Repeated inspect_state() while already in_game does not re-spam focus_game_surface()
    assert mgr.inspect_state()["state"] == "in_game"
    assert cap.focused == 1

    # Leaving and re-entering via enter_game() calls focus_game_surface() again
    cap.has_stream = False
    assert mgr.inspect_state()["state"] == "logged_in_lobby"
    cap.has_stream = True
    res = mgr.enter_game(timeout=3.0, poll_interval=0.05, hydration_timeout=0.05)
    assert res["ok"] is True and res["state"] == "in_game"
    assert cap.focused >= 2

    # Errors inside focus_game_surface() never break inspect_state() or enter_game()
    cap.has_stream = False
    assert mgr.inspect_state()["state"] == "logged_in_lobby"

    def _boom() -> bool:
        raise RuntimeError("focus failed")

    cap.focus_game_surface = _boom  # type: ignore[method-assign]
    cap.has_stream = True
    assert mgr.inspect_state()["state"] == "in_game"
    res2 = mgr.enter_game(timeout=3.0, poll_interval=0.05, hydration_timeout=0.05)
    assert res2["ok"] is True and res2["state"] == "in_game"


def test_live_headless_chromium_welink_click_movement_guard_and_focus(tmp_path: Path):
    """Live headless Chromium verifies Welink's movementX/Y guard fires on Click #1, Click #2, and remote_click."""
    import socket
    import subprocess
    import threading
    import time
    import urllib.request
    import pytest
    from playwright.sync_api import sync_playwright

    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod

    with sync_playwright() as pw:
        exe = Path(pw.chromium.executable_path)
    if not exe.is_file():
        pytest.skip(f"Playwright Chromium not installed at {exe}")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        cdp_port = int(s.getsockname()[1])

    cdp_profile = tmp_path / "welink_input_cdp_profile"
    cdp_profile.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            str(exe),
            "--headless=new",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={cdp_profile}",
            "--window-size=1920,1080",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cap = None
    try:
        cdp_ready = False
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/version", timeout=1.0) as resp:
                    if resp.status == 200:
                        cdp_ready = True
                        break
            except Exception:
                time.sleep(0.1)
        assert cdp_ready, f"Shared headless Chromium did not expose CDP on port {cdp_port}"

        html = """<!doctype html>
<html>
<head><style>
  html, body { margin: 0; padding: 0; width: 1920px; height: 1080px; overflow: hidden; background: #000; }
  #gameVideo { position: fixed; inset: 0; width: 1920px; height: 1080px; }
  #WelinkGameVideo { display: block; width: 1920px; height: 1080px; }
</style></head>
<body>
  <div id="gameVideo">
    <canvas id="WelinkGameVideo" width="1920" height="1080"></canvas>
  </div>
  <script>
    const el = document.getElementById('WelinkGameVideo');
    window.__welink = {
      blockedA: true,
      focusEvents: 0,
      mouseenterEvents: 0,
      exitPointerLockCalls: 0,
      movesPassed: [],
      downs: [],
      ups: [],
    };
    const origExit = document.exitPointerLock;
    document.exitPointerLock = function() {
      window.__welink.exitPointerLockCalls += 1;
      return origExit ? origExit.apply(this, arguments) : undefined;
    };
    el.addEventListener('focus', () => {
      window.__welink.focusEvents += 1;
      window.__welink.blockedA = false;
    });
    el.addEventListener('mouseenter', () => {
      window.__welink.mouseenterEvents += 1;
      window.__welink.blockedA = false;
    });
    // Exact Welink SDK guard: 0 === t.movementX && 0 === t.movementY || x(t)
    el.onmousemove = (t) => {
      if (0 === t.movementX && 0 === t.movementY) return;
      window.__welink.movesPassed.push({
        clientX: t.clientX,
        clientY: t.clientY,
        movementX: t.movementX,
        movementY: t.movementY,
        ts: performance.now(),
      });
    };
    el.onmousedown = (t) => {
      window.__welink.downs.push({
        clientX: t.clientX,
        clientY: t.clientY,
        button: t.button,
        ts: performance.now(),
      });
    };
    el.onmouseup = (t) => {
      window.__welink.ups.push({
        clientX: t.clientX,
        clientY: t.clientY,
        button: t.button,
        ts: performance.now(),
      });
    };
  </script>
</body>
</html>"""

        import urllib.parse

        data_url = "data:text/html;charset=utf-8," + urllib.parse.quote(html)
        cap = HeadlessBrowserCaptureMethod(
            {
                "url": data_url,
                "resolution": (1920, 1080),
                "headless": True,
                "capture": "screenshot",
                "cdp_url": f"http://127.0.0.1:{cdp_port}",
                "account_tag": "welink-input-live",
                "profile_root": str(tmp_path / "profiles"),
            },
            threading.Event(),
        )
        cap.start_browser()

        # 1. focus_game_surface() clears Welink's A=true via focus/mouseenter without calling exitPointerLock
        assert cap.focus_game_surface() is True
        focus_state = cap.evaluate_js("() => window.__welink")
        assert isinstance(focus_state, dict)
        assert focus_state["blockedA"] is False
        assert focus_state["focusEvents"] >= 1
        assert focus_state["mouseenterEvents"] >= 1
        assert focus_state["exitPointerLockCalls"] == 0

        # 2. TWO consecutive NteBrowserInteraction.click(958, 934, down_time=0.02) calls
        inter = NteBrowserInteraction(cap)
        inter.click(958, 934, down_time=0.02)
        inter.click(958, 934, down_time=0.02)

        state = cap.evaluate_js("() => window.__welink")
        assert isinstance(state, dict)
        assert len(state["downs"]) == 2
        assert len(state["ups"]) == 2

        for idx in range(2):
            down = state["downs"][idx]
            up = state["ups"][idx]
            prev_up_ts = state["ups"][idx - 1]["ts"] if idx > 0 else -1.0
            assert down["clientX"] == 958 and down["clientY"] == 934
            assert up["clientX"] == 958 and up["clientY"] == 934
            # Hold duration >= 45ms between mousedown and mouseup
            assert (up["ts"] - down["ts"]) >= 45.0, f"Click #{idx + 1} hold too short: {up['ts'] - down['ts']:.2f}ms"
            # Must have at least one Welink-passing mousemove at (958, 934) with non-zero movementX/Y before mousedown
            moves_for_click = [
                m for m in state["movesPassed"]
                if m["ts"] > prev_up_ts and m["ts"] <= down["ts"]
            ]
            target_moves = [
                m for m in moves_for_click
                if m["clientX"] == 958 and m["clientY"] == 934 and (m["movementX"] != 0 or m["movementY"] != 0)
            ]
            assert target_moves, f"Click #{idx + 1} did not pass Welink movementX/Y guard at (958, 934): {moves_for_click}"
            last_target_move = target_moves[-1]
            # Hover settle before mousedown
            assert (down["ts"] - last_target_move["ts"]) >= 35.0, (
                f"Click #{idx + 1} hover settle too short: {down['ts'] - last_target_move['ts']:.2f}ms"
            )

        # 3. WebUI remote_click at the exact same (958, 934) also passes Welink's guard & >=45ms hold
        prev_up_ts = state["ups"][-1]["ts"]
        assert cap.remote_click(958, 934, delay_ms=20) is True
        state2 = cap.evaluate_js("() => window.__welink")
        assert len(state2["downs"]) == 3 and len(state2["ups"]) == 3
        r_down = state2["downs"][2]
        r_up = state2["ups"][2]
        assert (r_up["ts"] - r_down["ts"]) >= 45.0
        r_target_moves = [
            m for m in state2["movesPassed"]
            if m["ts"] > prev_up_ts
            and m["ts"] <= r_down["ts"]
            and m["clientX"] == 958
            and m["clientY"] == 934
            and (m["movementX"] != 0 or m["movementY"] != 0)
        ]
        assert r_target_moves, "remote_click did not pass Welink movementX/Y guard at (958, 934)"
        assert (r_down["ts"] - r_target_moves[-1]["ts"]) >= 30.0
    finally:
        if cap is not None:
            try:
                cap.close()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def test_webrtc_bt709_decode_preserves_combat_red_health_bar_and_lv_colors(caplog):
    """BT.709 limited-range I420/NV12 decoding preserves enemy red HP bar & Lv colors vs BT.601."""
    import logging
    import struct
    import cv2
    import numpy as np

    from ok import Box, find_color_rectangles
    from plugins.headless_cloud.headless_browser import (
        CS_FLAG_FULL_RANGE,
        CS_MATRIX_BT709,
        HeadlessBrowserCaptureMethod,
        WEBRTC_FORMAT_I420,
        WEBRTC_FORMAT_NV12,
        WEBRTC_HEADER_SIZE,
        WEBRTC_MAGIC,
        WEBRTC_STATUS_FRAME,
        parse_webrtc_message,
    )
    from plugins.headless_cloud.win32_compat import install_win32_compat

    install_win32_compat()
    from src.combat.CombatCheck import enemy_health_color_red, enemy_health_hsv
    from src.utils import game_filters as gf
    from src.utils import image_utils as iu

    w, h = 1920, 1080
    src_bgr = np.full((h, w, 3), (35, 30, 45), dtype=np.uint8)
    # 4px-tall, 96px-wide enemy red health bar in exact RGB(220, 40, 40)
    src_bgr[400:404, 900:996] = (40, 40, 220)
    # Red Lv text patch RGB(255, 0, 0)
    src_bgr[350:360, 900:910] = (0, 0, 255)

    # Encode as standard WebRTC H.264 BT.709 limited-range I420
    R = src_bgr[:, :, 2].astype(np.float32)
    G = src_bgr[:, :, 1].astype(np.float32)
    B = src_bgr[:, :, 0].astype(np.float32)
    Y = np.clip(np.round(16.0 + 0.182586 * R + 0.614231 * G + 0.062007 * B), 16, 235).astype(np.uint8)
    U = np.clip(np.round(128.0 - 0.100644 * R - 0.338572 * G + 0.439216 * B), 16, 240).astype(np.uint8)
    V = np.clip(np.round(128.0 + 0.439216 * R - 0.398942 * G - 0.040300 * B), 16, 240).astype(np.uint8)
    U2 = cv2.resize(U, (w // 2, h // 2), interpolation=cv2.INTER_AREA)
    V2 = cv2.resize(V, (w // 2, h // 2), interpolation=cv2.INTER_AREA)

    def _pack_i420(cs_flags: int) -> bytes:
        y_bytes = Y.tobytes()
        u_bytes = U2.tobytes()
        v_bytes = V2.tobytes()
        header = struct.pack(
            "<12I8f",
            WEBRTC_MAGIC,
            WEBRTC_STATUS_FRAME,
            w,
            h,
            WEBRTC_FORMAT_I420,
            0,
            w,
            len(y_bytes),
            w // 2,
            len(y_bytes) + len(u_bytes),
            w // 2,
            cs_flags,
            0.0, 0.0, float(w), float(h),
            0.0, 0.0, float(w), float(h),
        )
        assert len(header) == WEBRTC_HEADER_SIZE
        return header + y_bytes + u_bytes + v_bytes

    def _pack_nv12(cs_flags: int) -> bytes:
        y_bytes = Y.tobytes()
        uv = np.empty((h // 2, w // 2, 2), dtype=np.uint8)
        uv[:, :, 0] = U2
        uv[:, :, 1] = V2
        uv_bytes = uv.tobytes()
        header = struct.pack(
            "<12I8f",
            WEBRTC_MAGIC,
            WEBRTC_STATUS_FRAME,
            w,
            h,
            WEBRTC_FORMAT_NV12,
            0,
            w,
            len(y_bytes),
            w,
            0,
            0,
            cs_flags,
            0.0, 0.0, float(w), float(h),
            0.0, 0.0, float(w), float(h),
        )
        return header + y_bytes + uv_bytes

    search_box = Box(int(0.0984 * w), 0, int((0.8961 - 0.0984) * w), int(0.8944 * h))
    min_h, min_w = int(h * 4 / 1440), int(w * 100 / 2560)
    max_h, max_w = min_h * 3, int(w * 200 / 2560)

    # Legacy BT.601 decode (cs_flags=0) crushes red health bar below R=210 -> 0 boxes!
    status601, frame601, _, _, flags601 = parse_webrtc_message(_pack_i420(0))
    assert status601 == WEBRTC_STATUS_FRAME and flags601 == 0
    boxes601 = find_color_rectangles(
        iu.filter_by_hsv(frame601, enemy_health_hsv),
        enemy_health_color_red,
        min_w,
        min_h,
        max_w,
        max_h,
        box=search_box,
    )
    assert len(boxes601) == 0, f"Expected BT.601 mismatch to miss RGB(220,40,40), got {boxes601}"

    # Color-aware BT.709 limited decode restores exact BGR -> health bar & red Lv both match!
    for fmt_name, payload in (("I420", _pack_i420(CS_MATRIX_BT709)), ("NV12", _pack_nv12(CS_MATRIX_BT709))):
        status709, frame709, _, _, flags709 = parse_webrtc_message(payload)
        assert status709 == WEBRTC_STATUS_FRAME and flags709 == CS_MATRIX_BT709
        px = frame709[401, 940]
        assert abs(int(px[2]) - 220) <= 2 and abs(int(px[1]) - 40) <= 2 and abs(int(px[0]) - 40) <= 2, (
            f"{fmt_name} BT.709 decoded BGR={px.tolist()} expected ~(40,40,220)"
        )
        boxes709 = find_color_rectangles(
            iu.filter_by_hsv(frame709, enemy_health_hsv),
            enemy_health_color_red,
            min_w,
            min_h,
            max_w,
            max_h,
            box=search_box,
        )
        assert len(boxes709) == 1, f"{fmt_name} BT.709 should detect red health bar, got {boxes709}"
        lv_mask = gf.isolate_lv_to_white(frame709[345:365, 895:915])
        assert int(cv2.countNonZero(lv_mask)) >= 80, f"{fmt_name} BT.709 should preserve red Lv pixels"

    # Full-range BT.709 flag also decodes accurately
    _, frame_full, _, _, _ = parse_webrtc_message(_pack_i420(CS_MATRIX_BT709 | CS_FLAG_FULL_RANGE))
    assert frame_full is not None and frame_full.shape == (h, w, 3)

    # _record_video_color_space logs once and deduplicates identical metadata
    cap = HeadlessBrowserCaptureMethod({"resolution": (1920, 1080)}, exit_event=None)
    try:
        with caplog.at_level(logging.INFO, logger="headless_cloud.browser"):
            meta = {"format": "I420", "primaries": "bt709", "transfer": "bt709", "matrix": "bt709", "fullRange": False, "width": 1920, "height": 1080}
            cap._record_video_color_space(meta)
            cap._record_video_color_space(meta)
        cs_logs = [r.getMessage() for r in caplog.records if "WebRTC VideoFrame colorSpace:" in r.getMessage()]
        assert len(cs_logs) == 1
        assert "format=I420" in cs_logs[0] and "matrix=bt709" in cs_logs[0] and "fullRange=False" in cs_logs[0]
        assert cap.video_color_space["matrix"] == "bt709"
    finally:
        cap.close()


def test_headless_runtime_emits_start_success_and_activates_sound_context(tmp_path: Path):
    """HeadlessRuntime.ensure_ok_initialized() emits communicate.start_success so SoundCombatContext starts."""
    import logging
    import time

    from plugins.headless_cloud.runtime import HeadlessRuntime

    captured: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record.getMessage())

    hc_logger = logging.getLogger("headless_cloud")
    handler = _ListHandler()
    hc_logger.addHandler(handler)
    rt = HeadlessRuntime(configs_dir=tmp_path / "cfg", logs_dir=tmp_path / "logs")
    try:
        ok_inst = rt.ensure_ok_initialized()
        assert getattr(ok_inst, "_headless_start_success_emitted", False) is True
        # Idempotent: calling again does not re-emit
        assert rt._emit_runtime_start_success(ok_inst) is False

        from src.sound_trigger.SoundCombatContext import SoundCombatContext

        ctx = SoundCombatContext()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not (
            ctx._is_active
            and any("SoundCombatContext initialized globally (headless browser WebRTC audio)" in m for m in captured)
        ):
            time.sleep(0.05)

        assert ctx._is_active is True, "SoundCombatContext did not activate after ensure_ok_initialized()"
        assert ctx._listener is not None
        assert any("Emitted communicate.start_success" in m for m in captured)
        assert any("SoundCombatContext initialized globally (headless browser WebRTC audio)" in m for m in captured)
    finally:
        hc_logger.removeHandler(handler)
        rt.shutdown_ok()
        uninstall_hooks()
        from src.sound_trigger.SoundCombatContext import SoundCombatContext

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and SoundCombatContext()._is_active:
            time.sleep(0.05)
        assert SoundCombatContext()._is_active is False


def test_nte_browser_interaction_send_key_min_hold_and_center_init_on_minus_one_click():
    """send_key enforces >=50ms hold; click(-1,-1)/mouse_down(-1,-1) initialize pointer to viewport center once."""
    import asyncio
    from plugins.headless_cloud.browser_interaction import (
        MIN_KEY_HOLD_SEC,
        NteBrowserInteraction,
    )

    events: list[tuple] = []

    class FakeKeyboard:
        async def press(self, key: str, delay: float = 0.0) -> None:
            events.append(("key_press", key, delay))

        async def down(self, key: str) -> None:
            events.append(("key_down", key))

        async def up(self, key: str) -> None:
            events.append(("key_up", key))

    class FakeMouse:
        async def move(self, x: float, y: float) -> None:
            events.append(("move", x, y))

        async def down(self, button: str = "left") -> None:
            events.append(("mouse_down", button))

        async def up(self, button: str = "left") -> None:
            events.append(("mouse_up", button))

    class FakePage:
        def __init__(self) -> None:
            self.keyboard = FakeKeyboard()
            self.mouse = FakeMouse()

    class FakeCapture:
        width = 1920
        height = 1080

        def __init__(self) -> None:
            self.page = FakePage()

        def run_in_loop(self, coro):
            return asyncio.run(coro)

    inter = NteBrowserInteraction(FakeCapture())

    # 1. send_key enforces >= MIN_KEY_HOLD_SEC (50ms) and preserves longer holds
    inter.send_key("lshift", down_time=0.02)
    inter.send_key("e")
    inter.send_key(1, down_time=0.12)
    key_presses = [e for e in events if e[0] == "key_press"]
    assert key_presses[0] == ("key_press", "ShiftLeft", MIN_KEY_HOLD_SEC * 1000.0)
    assert key_presses[1] == ("key_press", "e", MIN_KEY_HOLD_SEC * 1000.0)
    assert key_presses[2] == ("key_press", "1", 120.0)

    # 2. First click(-1, -1, key="middle") moves pointer to viewport center (960, 540) with delta
    events.clear()
    inter.click(-1, -1, key="middle")
    assert ("move", 959.0, 539.0) in events
    assert ("move", 960.0, 540.0) in events
    assert events.index(("move", 960.0, 540.0)) < events.index(("mouse_down", "middle"))
    assert ("mouse_up", "middle") in events

    # 3. Second click(-1, -1) does NOT re-move pointer
    events.clear()
    inter.click(-1, -1, key="left")
    assert not any(e[0] == "move" for e in events)
    assert events == [("mouse_down", "left"), ("mouse_up", "left")]

    # 4. Fresh interaction mouse_down(-1, -1) also centers pointer once
    inter2 = NteBrowserInteraction(FakeCapture())
    events.clear()
    inter2.mouse_down(-1, -1, key="left")
    assert ("move", 959.0, 539.0) in events
    assert ("move", 960.0, 540.0) in events
    assert events[-1] == ("mouse_down", "left")


def test_combat_entry_cloud_fallback_and_stall_diagnostic_gating(tmp_path: Path, caplog):
    """CombatCheck hook rescues cloud-compressed combat entry and logs gated stall diagnostics."""
    import logging
    import time
    import numpy as np

    from ok import Box
    from plugins.headless_cloud import hooks
    from plugins.headless_cloud.win32_compat import install_win32_compat

    install_win32_compat()
    from src.combat.BaseCombatTask import BaseCombatTask
    from src.combat.CombatCheck import CombatCheck
    from src.tasks.trigger.AutoCombatTask import AutoCombatTask

    class FakeCapture:
        frame_source = "WebRTC video"
        video_color_space = {"format": "I420", "matrix": "bt709", "fullRange": False}

        def connected(self) -> bool:
            return True

        def evaluate_js(self, _script: str, _arg=None):
            return {"active": "video#WelinkGameVideo", "pointerLock": "video#WelinkGameVideo", "hasFocus": True}

        def capture_jpeg(self, quality: int = 80) -> bytes:
            return b"\xff\xd8\xff\xd9"

    class FakeDungeonTask(BaseCombatTask):
        def __init__(self, frame: np.ndarray, *, target_ret=None, load_ok: bool = True, target_enemy_ok: bool = True):
            self._frame = frame
            self._in_combat = False
            self._target_ret = target_ret
            self._load_ok = load_ok
            self._target_enemy_ok = target_enemy_ok
            self.config = {}
            self.target_enemy_calls = 0
            self.load_chars_calls = 0

        @property
        def frame(self):
            return self._frame

        @property
        def width(self):
            return self._frame.shape[1]

        @property
        def height(self):
            return self._frame.shape[0]

        def width_of_screen(self, ratio):
            return int(self.width * ratio)

        def height_of_screen(self, ratio):
            return int(self.height * ratio)

        def box_of_screen(self, x1, y1, x2, y2, name=None):
            return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height), name=name)

        def draw_boxes(self, *a, **kw):
            pass

        def is_in_team(self, frame=None):
            return True

        def is_boss(self):
            return False

        def find_lv(self, frame=None, threshold=0.7):
            return []

        def openvino_available(self, model="target"):
            return True

        def find_target(self, sync=False, frame=None, force=False):
            return self._target_ret

        def target_enemy(self, wait=True, lv=True, turn=False):
            self.target_enemy_calls += 1
            return self._target_enemy_ok

        def load_chars(self):
            self.load_chars_calls += 1
            return self._load_ok

    class FakePassiveAutoCombat(FakeDungeonTask, AutoCombatTask):
        def __init__(self, frame: np.ndarray):
            FakeDungeonTask.__init__(self, frame, target_ret=Box(500, 400, 20, 20, confidence=0.9, name="target"))

    fake_cap = FakeCapture()
    logs_dir = tmp_path / "logs"
    hooks.uninstall_hooks()
    try:
        installed = hooks.install_hooks(capture_getter=lambda: fake_cap, logs_dir=logs_dir)
        assert installed.get("nte_combat_cloud_guard") is True

        # 1. Compressed red health bar (R=200 < upstream 210, 3px tall) rescued by cloud fallback + target_enemy
        frame_cloud_hp = np.full((1080, 1920, 3), (35, 30, 45), dtype=np.uint8)
        frame_cloud_hp[400:403, 900:990] = (45, 40, 200)
        task_hp = FakeDungeonTask(frame_cloud_hp)
        assert task_hp.has_health_bar() is False  # upstream strict threshold misses it
        assert CombatCheck._try_enter_combat(task_hp) is True
        assert task_hp.target_enemy_calls == 1
        assert task_hp.load_chars_calls == 1

        # 2. High-confidence OpenVINO locked-target diamond rescues combat entry without HP/Lv
        blank = np.full((1080, 1920, 3), (35, 30, 45), dtype=np.uint8)
        task_ov = FakeDungeonTask(blank, target_ret=Box(940, 500, 22, 22, confidence=0.88, name="target"))
        assert CombatCheck._try_enter_combat(task_ov) is True
        assert task_ov.load_chars_calls == 1

        # 3. Passive AutoCombatTask does NOT trigger dungeon fallback
        passive = FakePassiveAutoCombat(frame_cloud_hp)
        assert CombatCheck._try_enter_combat(passive) is None
        assert passive.load_chars_calls == 0

        # 4. Stall diagnostic fires once after >=10s continuous failure, saves screenshot, and respects cooldown
        stalled = FakeDungeonTask(blank, target_ret=[])
        with caplog.at_level(logging.INFO, logger="headless_cloud.hooks"):
            assert CombatCheck._try_enter_combat(stalled) is None
            # Simulate 11s continuous stall
            stalled._headless_combat_stall_since = time.monotonic() - 11.0
            stalled._headless_combat_last_fail_at = time.monotonic() - 0.1
            assert CombatCheck._try_enter_combat(stalled) is None
            # Immediate retry within 30s cooldown must NOT spam another diagnostic
            assert CombatCheck._try_enter_combat(stalled) is None

        diag_logs = [r.getMessage() for r in caplog.records if "Combat stall diagnostic" in r.getMessage()]
        assert len(diag_logs) == 1
        assert "video_cs=" in diag_logs[0] and "active=video#WelinkGameVideo" in diag_logs[0]
        shots = list((logs_dir / "screenshots").glob("combat_stall_*.jpg"))
        assert len(shots) == 1
    finally:
        hooks.uninstall_hooks()


def test_openvino_slow_cpu_resilience_and_combat_hooks_with_clean_uninstall():
    """Verify OpenVINO slow-CPU timeout streak guard, expanded find_target top ROI,
    target_enemy timeout/walk-key safety, active-combat uncertain window + cache clear,
    and full restoration by uninstall_hooks().
    """
    import threading
    import types
    import numpy as np

    from ok import Box, og
    from plugins.headless_cloud import hooks
    from plugins.headless_cloud.win32_compat import install_win32_compat

    install_win32_compat()
    from src.combat.BaseCombatTask import BaseCombatTask
    from src.combat.CombatCheck import (
        CombatCheck,
        CombatDetectPhase,
        CombatDetectPolicy,
        CombatDetectResult,
        CombatDetectState,
    )
    from src.tasks.trigger.AutoCombatTask import AutoCombatTask
    from src.vision.openvino_detector import YOLO26OpenVINOAsyncDetector

    orig_ov_timeout = YOLO26OpenVINOAsyncDetector._SYNC_WAIT_TIMEOUT
    orig_ov_detect_sync = YOLO26OpenVINOAsyncDetector.detect_sync
    orig_find_target = CombatCheck.find_target
    orig_target_enemy = CombatCheck.target_enemy
    orig_update_state = CombatCheck._update_combat_detect_state
    orig_try_enter = CombatCheck._try_enter_combat
    orig_walk_until = BaseCombatTask.walk_until_combat

    class FakeCapture:
        def __init__(self, is_connected: bool = True) -> None:
            self._connected = is_connected

        def connected(self) -> bool:
            return self._connected

    fake_cap = FakeCapture(True)
    hooks.uninstall_hooks()
    try:
        installed = hooks.install_hooks(capture_getter=lambda: fake_cap)
        assert installed.get("nte_openvino_slow_cpu_guard") is True
        assert installed.get("nte_combat_cloud_guard") is True
        assert YOLO26OpenVINOAsyncDetector._SYNC_WAIT_TIMEOUT == hooks.OPENVINO_HEADLESS_SYNC_TIMEOUT_SEC

        # --- 1. OpenVINO detect_sync transient timeout resilience + safe request rotation ---
        class FakeInferReq:
            def __init__(self, idx: int) -> None:
                self.idx = idx
                self.cancelled = False

            def cancel(self) -> None:
                self.cancelled = True

        det = object.__new__(YOLO26OpenVINOAsyncDetector)
        det.model_name = "target"
        det._openvino_available = True
        det._openvino_unavailable_reason = None
        det._state_lock = threading.RLock()
        det._retired_infer_requests = []
        det._active_request_jobs = {}
        det._active_requests = {}
        det.job_id = 0
        det._force_next_submit = False
        det._SYNC_WAIT_TIMEOUT = 0.01  # fast timeout for unit test
        req_counter = [0]

        def _make_req():
            req_counter[0] += 1
            return FakeInferReq(req_counter[0])

        det._create_infer_request = _make_req  # type: ignore[method-assign]
        det.infer_request = _make_req()

        behavior = {"complete": False, "results": [Box(872, 66, 19, 20, confidence=0.88, name="target")]}

        def _fake_detect(
            image,
            box=None,
            threshold=0.5,
            label=None,
            force=False,
            mask_regions=None,
            done_event=None,
            result_holder=None,
        ):
            req_id = det._mark_request_job_started(det.infer_request)
            if behavior["complete"]:
                if result_holder is not None:
                    result_holder["results"] = behavior["results"]
                det._mark_request_job_finished(req_id)
                if done_event is not None:
                    done_event.set()
            return None, True

        det._detect = _fake_detect  # type: ignore[method-assign]

        dummy_img = np.zeros((100, 100, 3), dtype=np.uint8)
        # 4 transient timeouts -> returns None, rotates infer_request safely, keeps available=True
        for i in range(1, hooks.OPENVINO_MAX_CONSECUTIVE_SYNC_TIMEOUTS):
            prev_req = det.infer_request
            out = YOLO26OpenVINOAsyncDetector.detect_sync(det, dummy_img)
            assert out is None
            assert det._openvino_available is True
            assert det._headless_sync_timeout_streak == i
            assert prev_req.cancelled is True
            assert det.infer_request is not prev_req

        # One successful frame resets the timeout streak
        behavior["complete"] = True
        res = YOLO26OpenVINOAsyncDetector.detect_sync(det, dummy_img)
        assert isinstance(res, list) and len(res) == 1
        assert det._headless_sync_timeout_streak == 0
        assert det._openvino_available is True

        # Reaching MAX_CONSECUTIVE_SYNC_TIMEOUTS disables detector and returns False
        behavior["complete"] = False
        for i in range(1, hooks.OPENVINO_MAX_CONSECUTIVE_SYNC_TIMEOUTS):
            assert YOLO26OpenVINOAsyncDetector.detect_sync(det, dummy_img) is None
            assert det._openvino_available is True
        assert YOLO26OpenVINOAsyncDetector.detect_sync(det, dummy_img) is False
        assert det._openvino_available is False

        # --- 2. CombatCheck.find_target extends top ROI y1 to 0.02 while preserving mask_regions ---
        captured_boxes: list[Box] = []

        class FakeTargetTask:
            _TARGET_MODEL = "target"
            _TARGET_MASK_REGIONS = CombatCheck._TARGET_MASK_REGIONS

            def __init__(self) -> None:
                self.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
                self.width = 1920
                self.height = 1080

            def box_of_screen(self, x1, y1, x2, y2, name=None):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height), name=name)

            def openvino_detect(self, *, frame, sync, box, threshold, force, mask_regions, model, label):
                captured_boxes.append(box)
                assert mask_regions == self._TARGET_MASK_REGIONS
                assert model == "target" and label == "target"
                return [Box(872, 66, 19, 20, confidence=0.833, name="target")]

            def get_last_openvino_image(self, model):
                return self.frame

            def log_info(self, _msg):
                pass

        ft_task = FakeTargetTask()
        found = CombatCheck.find_target(ft_task, sync=True)
        assert isinstance(found, Box) and found.y == 66 and found.confidence == 0.833
        assert len(captured_boxes) == 1
        assert captured_boxes[0].y == int(hooks.HEADLESS_TARGET_ROI_TOP * 1080)

        # --- 3. CombatCheck.target_enemy timeout boost, walk-key pause/resume, and health-bar fallback ---
        class FakeClock:
            def __init__(self) -> None:
                self.t = 0.0

            def now(self) -> float:
                return self.t

            def timer(self, timeout: float):
                start = self.t
                clock_ref = self

                class _Timer:
                    def expired(self_t) -> bool:
                        return (clock_ref.t - start) >= timeout

                return _Timer()

        class FakeCombatWalkTask(BaseCombatTask):
            _TARGET_MODEL = "target"

            def __init__(self, *, detect_on_call: int, ov_avail: bool = True, frame: np.ndarray | None = None):
                self.clock = FakeClock()
                self.target_enemy_time_out = 2
                self._detect_on_call = detect_on_call
                self._detect_calls = 0
                self._ov_avail = ov_avail
                self._frame = frame if frame is not None else np.zeros((1080, 1920, 3), dtype=np.uint8)
                self.events: list[tuple] = []
                self.observed_timeouts: list[float] = []

            @property
            def frame(self):
                return self._frame

            @property
            def width(self):
                return self._frame.shape[1]

            @property
            def height(self):
                return self._frame.shape[0]

            def width_of_screen(self, ratio):
                return int(self.width * ratio)

            def height_of_screen(self, ratio):
                return int(self.height * ratio)

            def box_of_screen(self, x1, y1, x2, y2, name=None):
                return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height), name=name)

            def draw_boxes(self, *a, **kw):
                pass

            def is_in_team(self, frame=None):
                return True

            def is_boss(self):
                return False

            def openvino_available(self, model="target"):
                return self._ov_avail

            def has_health_bar(self):
                return False

            def combat_detect(self, lv=True, **kw):
                self._detect_calls += 1
                self.observed_timeouts.append(self.target_enemy_time_out)
                # Simulate slow 1.5s inference on NAS CPU
                self.clock.t += 1.5
                return self._detect_calls >= self._detect_on_call

            def wait_until(self, cond, time_out=0, **kw):
                return cond()

            def middle_click(self, after_sleep=0):
                self.events.append(("middle_click",))

            def send_key(self, key, **kw):
                self.events.append(("key", key))

            def send_key_down(self, key):
                self.events.append(("down", key))

            def send_key_up(self, key):
                self.events.append(("up", key))

            def sleep(self, sec):
                self.clock.t += sec

            def next_frame(self):
                self.clock.t += 0.05

            def in_combat(self):
                return CombatCheck.target_enemy(self, wait=True, lv=False)

        # 3a. Outside walk_until_combat: succeeds on 2nd 1.5s sync call (>2s original timeout!) and NEVER touches "w"
        t_out = FakeCombatWalkTask(detect_on_call=2)
        assert CombatCheck.target_enemy(t_out, wait=True, lv=False) is True
        assert t_out.target_enemy_time_out == 2  # restored
        assert t_out.observed_timeouts[0] >= hooks.HEADLESS_TARGET_ENEMY_TIMEOUT_SEC
        assert ("up", "w") not in t_out.events and ("down", "w") not in t_out.events

        # 3b. Inside walk_until_combat when target_enemy succeeds: pauses "w" and does NOT re-press "w"
        t_walk_ok = FakeCombatWalkTask(detect_on_call=2)
        assert BaseCombatTask.walk_until_combat(t_walk_ok, direction="w", time_out=10) is True
        assert t_walk_ok._headless_walk_direction is None
        down_indices = [i for i, e in enumerate(t_walk_ok.events) if e == ("down", "w")]
        up_indices = [i for i, e in enumerate(t_walk_ok.events) if e == ("up", "w")]
        mc_indices = [i for i, e in enumerate(t_walk_ok.events) if e == ("middle_click",)]
        assert len(down_indices) == 1  # only initial walk_until_combat press, NOT re-pressed after success
        assert up_indices[0] < mc_indices[-1]  # paused before target_enemy's middle_click

        # 3c. Inside walk_until_combat when target_enemy fails: pauses "w" then re-presses "w"
        t_walk_fail = FakeCombatWalkTask(detect_on_call=999)
        t_walk_fail._headless_walk_direction = "w"
        assert not CombatCheck.target_enemy(t_walk_fail, wait=True, lv=False)
        assert t_walk_fail.events[0] == ("up", "w")
        assert t_walk_fail.events[-1] == ("down", "w")

        # 3d. Health-bar fallback in target_enemy when OpenVINO unavailable (non-passive only)
        hp_frame = np.full((1080, 1920, 3), (35, 30, 45), dtype=np.uint8)
        hp_frame[400:403, 900:990] = (45, 40, 200)
        t_fb = FakeCombatWalkTask(detect_on_call=999, ov_avail=False, frame=hp_frame)
        assert CombatCheck.target_enemy(t_fb, wait=True, lv=True) is True

        class FakePassiveWalkTask(FakeCombatWalkTask, AutoCombatTask):
            pass

        t_passive = FakePassiveWalkTask(detect_on_call=999, ov_avail=False, frame=hp_frame)
        assert not CombatCheck.target_enemy(t_passive, wait=True, lv=True)

        # --- 4. Active-combat uncertain_seconds scaling + openvino_clear_cache on UNCERTAIN ---
        class FakeActiveTask:
            _TARGET_MODEL = "target"

            def __init__(self) -> None:
                self.clock = FakeClock()
                self.clock.t = 100.0
                self.combat_detect_policy = CombatDetectPolicy(miss_required=1, uncertain_seconds=0.5)
                self.combat_detect_state = CombatDetectState()
                self.middle_clicks = 0
                self.clear_cache_calls: list[str] = []

            def log_info(self, _msg):
                pass

            def middle_click(self):
                self.middle_clicks += 1

            def openvino_clear_cache(self, model):
                self.clear_cache_calls.append(model)

        prev_my_app = getattr(og, "my_app", None)
        fake_ov_det = types.SimpleNamespace(latency=2.0)
        og.my_app = types.SimpleNamespace(get_openvino_detector=lambda m, wait=False: fake_ov_det)
        try:
            active_task = FakeActiveTask()
            miss = CombatDetectResult(False, "miss")
            phase1 = CombatCheck._update_combat_detect_state(active_task, miss)
            assert phase1 is CombatDetectPhase.UNCERTAIN
            # Policy restored, uncertain_until used dynamic max(2.5, 2.0 * 1.8) = 3.6s
            assert active_task.combat_detect_policy.uncertain_seconds == 0.5
            assert active_task.combat_detect_state.uncertain_until is not None
            assert active_task.combat_detect_state.uncertain_until >= 100.0 + 3.59
            assert active_task.clear_cache_calls == ["target"]
            assert active_task.middle_clicks == 1

            # Subsequent poll while still uncertain must NOT re-clear cache or prematurely verify
            active_task.clock.t = 102.0
            phase2 = CombatCheck._update_combat_detect_state(active_task, miss)
            assert phase2 is CombatDetectPhase.UNCERTAIN
            assert active_task.clear_cache_calls == ["target"]

            # After dynamic window expires, escalates to VERIFY_TARGET
            active_task.clock.t = 104.0
            phase3 = CombatCheck._update_combat_detect_state(active_task, miss)
            assert phase3 is CombatDetectPhase.VERIFY_TARGET
        finally:
            og.my_app = prev_my_app
    finally:
        hooks.uninstall_hooks()

    # Verify clean restoration of every patched attribute
    assert YOLO26OpenVINOAsyncDetector._SYNC_WAIT_TIMEOUT == orig_ov_timeout
    assert YOLO26OpenVINOAsyncDetector.detect_sync is orig_ov_detect_sync
    assert CombatCheck.find_target is orig_find_target
    assert CombatCheck.target_enemy is orig_target_enemy
    assert CombatCheck._update_combat_detect_state is orig_update_state
    assert CombatCheck._try_enter_combat is orig_try_enter
    assert BaseCombatTask.walk_until_combat is orig_walk_until


def test_headless_runtime_multi_run_resets_ok_exit_event_and_cleans_subscribers(tmp_path: Path):
    """Two consecutive in-process ensure_ok_initialized() -> shutdown_ok() cycles must not poison Run #2.

    Regression for the class-level ``ok.OK.exit_event`` reuse bug where Run #1's ``ok_inst.quit()``
    left ``OK.exit_event`` permanently set, causing Run #2's ``Globals`` / ``RuntimeServices`` /
    handlers to be killed at birth via ``ExitEvent.bind_stop()`` and raising ``CancelledError`` on
    ``get_openvino_detector('target')``.
    """
    import threading
    import time

    from ok import OK, og
    from ok.core.events import communicate

    from plugins.headless_cloud.runtime import HeadlessRuntime

    rt = HeadlessRuntime(configs_dir=tmp_path / "cfg", logs_dir=tmp_path / "logs")
    try:
        # --- Cycle 1 ---
        ok1 = rt.ensure_ok_initialized()
        exit1 = ok1.exit_event
        app1 = ok1.headless_app
        my_app1 = og.my_app
        shot1 = ok1.screenshot

        assert exit1 is not None and not exit1.is_set()
        assert my_app1 is not None
        assert not my_app1._runtime_services._stop_event.is_set()
        assert my_app1._runtime_services._started is True

        det1 = my_app1.get_openvino_detector("target")
        assert det1 is not None and det1.available is True

        from src.sound_trigger.SoundCombatContext import SoundCombatContext

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not SoundCombatContext()._is_active:
            time.sleep(0.05)
        assert SoundCombatContext()._is_active is True

        rt.shutdown_ok()

        assert exit1.is_set() is True
        assert OK.exit_event is not exit1
        assert OK.exit_event.is_set() is False
        assert getattr(og, "exit_event", None) is None
        assert getattr(og, "handler", None) is None
        assert getattr(og, "my_app", None) is None
        assert app1.quit not in communicate.quit._subscribers
        assert app1.show_notification not in communicate.notification._subscribers
        assert my_app1._start_runtime_services not in communicate.start_success._subscribers
        assert shot1.draw_box not in communicate.draw_box._subscribers
        assert shot1.clear_box not in communicate.clear_box._subscribers
        assert shot1.screenshot not in communicate.screenshot._subscribers
        assert SoundCombatContext()._is_active is False

        # --- Cycle 2 (same process, same HeadlessRuntime) ---
        ok2 = rt.ensure_ok_initialized()
        exit2 = ok2.exit_event
        app2 = ok2.headless_app
        my_app2 = og.my_app
        shot2 = ok2.screenshot

        assert exit2 is not exit1
        assert exit1.is_set() is True
        assert exit2.is_set() is False
        assert getattr(og, "handler", None) is not None
        assert getattr(og.handler, "_stopped", False) is False
        assert my_app2 is not None and my_app2 is not my_app1
        assert my_app2._runtime_services._stop_event.is_set() is False
        assert my_app2._runtime_services._started is True

        # Must NOT raise concurrent.futures.CancelledError on Run #2!
        det2 = my_app2.get_openvino_detector("target")
        assert det2 is not None and det2.available is True

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not SoundCombatContext()._is_active:
            time.sleep(0.05)
        assert SoundCombatContext()._is_active is True
        assert SoundCombatContext()._listener is not None

        assert app2.quit in communicate.quit._subscribers
        assert app1.quit not in communicate.quit._subscribers
        assert app2.show_notification in communicate.notification._subscribers
        assert app1.show_notification not in communicate.notification._subscribers
        assert my_app2._start_runtime_services in communicate.start_success._subscribers
        assert my_app1._start_runtime_services not in communicate.start_success._subscribers

        rt.shutdown_ok()

        assert exit2.is_set() is True
        assert OK.exit_event is not exit2
        assert OK.exit_event.is_set() is False
        assert app2.quit not in communicate.quit._subscribers
        assert app2.show_notification not in communicate.notification._subscribers
        assert my_app2._start_runtime_services not in communicate.start_success._subscribers
        assert shot2.draw_box not in communicate.draw_box._subscribers
        assert shot2.clear_box not in communicate.clear_box._subscribers
        assert shot2.screenshot not in communicate.screenshot._subscribers
        assert SoundCombatContext()._is_active is False
    finally:
        rt.shutdown_ok()
        for t in list(threading.enumerate()):
            if t.name == "DefaultOCRInit" and t.is_alive():
                t.join(timeout=5.0)


def test_headless_target_enemy_click_first_attempt_bounded_on_7s_inference():
    """target_enemy must NEVER burn timeout before middle_click and must guarantee >=2 click-then-verify rounds even when each detect takes 7.5s."""
    import numpy as np

    from ok import Box
    from plugins.headless_cloud import hooks
    from plugins.headless_cloud.win32_compat import install_win32_compat

    install_win32_compat()
    from src.combat.BaseCombatTask import BaseCombatTask
    from src.combat.CombatCheck import CombatCheck

    class FakeClock:
        def __init__(self) -> None:
            self.t = 0.0

        def now(self) -> float:
            return self.t

        def timer(self, timeout: float):
            start = self.t
            clock_ref = self

            class _Timer:
                def expired(self_t) -> bool:
                    return (clock_ref.t - start) >= timeout

            return _Timer()

    class FakeCapture:
        def connected(self) -> bool:
            return True

    class SlowInferTask(BaseCombatTask):
        _TARGET_MODEL = "target"

        def __init__(self, *, succeed_on_detect: int, infer_cost: float = 7.5, in_combat: bool = False):
            self.clock = FakeClock()
            self.target_enemy_time_out = 2
            self._in_combat = in_combat
            self._succeed_on_detect = succeed_on_detect
            self._infer_cost = infer_cost
            self._detect_calls = 0
            self._frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            self.trace: list[str] = []

        @property
        def frame(self):
            return self._frame

        @property
        def width(self):
            return self._frame.shape[1]

        @property
        def height(self):
            return self._frame.shape[0]

        def width_of_screen(self, ratio):
            return int(self.width * ratio)

        def height_of_screen(self, ratio):
            return int(self.height * ratio)

        def box_of_screen(self, x1, y1, x2, y2, name=None):
            return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height), name=name)

        def is_in_team(self, frame=None):
            return True

        def is_boss(self):
            return False

        def find_lv(self, frame=None, threshold=0.7):
            return []

        def has_health_bar(self):
            return False

        def openvino_available(self, model="target"):
            return True

        def middle_click(self, after_sleep=0):
            self.trace.append("middle_click")

        def send_key(self, key, **kw):
            self.trace.append(f"key:{key}")

        def sleep(self, sec):
            self.clock.t += sec

        def next_frame(self):
            self.clock.t += 0.1
            self.trace.append("next_frame")

        def combat_detect(self, lv=True, **kw):
            self._detect_calls += 1
            self.trace.append(f"detect:{self._detect_calls}")
            self.clock.t += self._infer_cost
            return self._detect_calls >= self._succeed_on_detect

    hooks.uninstall_hooks()
    orig_target_enemy = CombatCheck.target_enemy
    orig_combat_once = BaseCombatTask.combat_once
    try:
        installed = hooks.install_hooks(capture_getter=lambda: FakeCapture())
        assert installed.get("nte_combat_cloud_guard") is True

        # 1. Single 7.5s inference on attempt 1 MUST occur AFTER middle_click(), and attempt 2 MUST still run
        #    even if elapsed > 6s (and even > wall_cap when infer_cost=9.0s -> attempt-bounded >= 2!)
        t1 = SlowInferTask(succeed_on_detect=2, infer_cost=9.0)
        assert CombatCheck.target_enemy(t1, wait=True, lv=False) is True
        assert t1.trace[0] == "middle_click"
        assert t1.trace.index("middle_click") < t1.trace.index("detect:1")
        assert t1._detect_calls == 2
        assert t1.trace.count("middle_click") == 2

        # 2. Even on active-combat retarget (in_combat=True, wall_cap=8.5s) with 9.0s inference, still guarantees >=2 rounds
        t2 = SlowInferTask(succeed_on_detect=999, infer_cost=9.0, in_combat=True)
        assert CombatCheck.target_enemy(t2, wait=True, lv=False, turn=True) is False
        assert t2._detect_calls == hooks.HEADLESS_TARGET_ENEMY_MIN_ATTEMPTS
        assert t2.trace.count("key:a") == hooks.HEADLESS_TARGET_ENEMY_MIN_ATTEMPTS
        assert t2.trace.count("middle_click") == hooks.HEADLESS_TARGET_ENEMY_MIN_ATTEMPTS
    finally:
        hooks.uninstall_hooks()

    assert CombatCheck.target_enemy is orig_target_enemy
    assert BaseCombatTask.combat_once is orig_combat_once


def test_try_enter_combat_throttling_mid_walk_relock_combat_once_recovery_and_nonblocking_diag(tmp_path: Path):
    """Verify:
    1) find_target(sync=False) is skipped during walk_until_combat before mid-walk relock and throttled >= 2.0s;
    2) mid-walk middle_click fires every ~2.0s during walk_until_combat;
    3) scoped combat_once recovery alternates middle_click and s/a+middle_click after >=3s stall (skipped for AutoCombatTask);
    4) stall diagnostic uses non-blocking find_target(sync=False).
    """
    import numpy as np
    import pytest

    from ok import Box
    from plugins.headless_cloud import hooks
    from plugins.headless_cloud.win32_compat import install_win32_compat

    install_win32_compat()
    from src.combat.BaseCombatTask import BaseCombatTask
    from src.combat.CombatCheck import CombatCheck
    from src.tasks.trigger.AutoCombatTask import AutoCombatTask

    class FakeCapture:
        frame_source = "WebRTC video"
        video_color_space = {"format": "I420", "matrix": "bt709", "fullRange": False}

        def connected(self) -> bool:
            return True

        def evaluate_js(self, _script: str, _arg=None):
            return {"active": "video#WelinkGameVideo", "pointerLock": "video#WelinkGameVideo", "hasFocus": True}

        def capture_jpeg(self, quality: int = 80) -> bytes:
            return b"\xff\xd8\xff\xd9"

    class FakeTask(BaseCombatTask):
        _TARGET_MODEL = "target"

        def __init__(self) -> None:
            self._frame = np.full((1080, 1920, 3), (35, 30, 45), dtype=np.uint8)
            self._in_combat = False
            self.config = {}
            self.find_target_calls: list[bool] = []
            self.actions: list[tuple] = []
            self.load_chars_calls = 0
            self.sync_target_result = None

        @property
        def frame(self):
            return self._frame

        @property
        def width(self):
            return self._frame.shape[1]

        @property
        def height(self):
            return self._frame.shape[0]

        def width_of_screen(self, ratio):
            return int(self.width * ratio)

        def height_of_screen(self, ratio):
            return int(self.height * ratio)

        def box_of_screen(self, x1, y1, x2, y2, name=None):
            return Box(int(x1 * self.width), int(y1 * self.height), int((x2 - x1) * self.width), int((y2 - y1) * self.height), name=name)

        def draw_boxes(self, *a, **kw):
            pass

        def is_in_team(self, frame=None):
            return True

        def is_boss(self):
            return False

        def find_lv(self, frame=None, threshold=0.7):
            return []

        def has_health_bar(self):
            return False

        def openvino_available(self, model="target"):
            return True

        def find_target(self, sync=False, frame=None, force=False):
            self.find_target_calls.append(bool(sync))
            if sync:
                return self.sync_target_result
            return []

        def middle_click(self, after_sleep=0):
            self.actions.append(("middle_click",))

        def send_key(self, key, down_time=0.02, **kw):
            self.actions.append(("send_key", key, down_time))

        def send_key_down(self, key):
            self.actions.append(("down", key))

        def send_key_up(self, key):
            self.actions.append(("up", key))

        def sleep(self, sec):
            pass

        def next_frame(self):
            self.actions.append(("next_frame",))

        def load_chars(self):
            self.load_chars_calls += 1
            return True

    class FakePassiveTask(FakeTask, AutoCombatTask):
        pass

    hooks.uninstall_hooks()
    orig_combat_once = BaseCombatTask.combat_once
    orig_monotonic = hooks.time.monotonic
    fake_now = [100.0]

    try:
        installed = hooks.install_hooks(capture_getter=lambda: FakeCapture(), logs_dir=tmp_path / "logs")
        assert installed.get("nte_combat_cloud_guard") is True
        hooks.time.monotonic = lambda: fake_now[0]  # type: ignore[assignment]

        # --- 1. Mid-walk relock + OpenVINO skipping before relock + >=2.0s throttling ---
        t = FakeTask()
        t._headless_walk_direction = "w"
        t._headless_walk_last_relock_at = fake_now[0]
        t._headless_walk_relock_count = 0

        # At t=100.5 (< 2.0s into walk): NO mid-walk middle_click and NO find_target call
        fake_now[0] = 100.5
        assert CombatCheck._try_enter_combat(t) is None
        assert t.actions == []
        assert t.find_target_calls == []

        # At t=102.1 (>= 2.0s): mid-walk middle_click fires AND first async find_target(sync=False) runs
        fake_now[0] = 102.1
        assert CombatCheck._try_enter_combat(t) is None
        assert t.actions == [("middle_click",)]
        assert t.find_target_calls == [False]

        # At t=102.6 (< 2.0s since last async poll): throttled! No second find_target or middle_click
        fake_now[0] = 102.6
        assert CombatCheck._try_enter_combat(t) is None
        assert t.actions == [("middle_click",)]
        assert t.find_target_calls == [False]

        # At t=104.2 (>= 2.0s since last relock & poll): second mid-walk middle_click + second async poll
        fake_now[0] = 104.2
        assert CombatCheck._try_enter_combat(t) is None
        assert t.actions == [("middle_click",), ("middle_click",)]
        assert t.find_target_calls == [False, False]

        # --- 2. Non-blocking stall diagnostic (sync=False only!) ---
        diag_task = FakeTask()
        diag = hooks._emit_combat_stall_diagnostic(diag_task, FakeCapture(), reason="test", logs_dir=tmp_path / "logs")
        assert diag["find_target"] is False
        assert diag_task.find_target_calls == [False]

        # --- 3. Scoped combat_once recovery (alternating middle_click and s/a + middle_click) ---
        rec = FakeTask()
        rec._headless_in_combat_once = True
        rec._headless_combat_once_entered_at = 200.0
        rec._headless_combat_once_last_recovery_at = 0.0
        rec._headless_combat_once_recovery_step = 0

        # t=201.5 (< 3.0s stall): no recovery action yet
        fake_now[0] = 201.5
        assert CombatCheck._try_enter_combat(rec) is None
        assert rec.actions == []

        # t=203.2 (>= 3.0s stall): Step 1 -> middle_click + next_frame + sync verify
        fake_now[0] = 203.2
        assert CombatCheck._try_enter_combat(rec) is None
        assert ("middle_click",) in rec.actions
        assert not any(a[0] == "send_key" for a in rec.actions)
        assert True in rec.find_target_calls

        # t=205.0 (< 4.0s recovery interval): no new recovery action
        prev_len = len(rec.actions)
        fake_now[0] = 205.0
        assert CombatCheck._try_enter_combat(rec) is None
        assert len(rec.actions) == prev_len

        # t=207.5 (>= 4.0s interval): Step 2 -> unwedge 's' + middle_click + target hit -> loads chars & enters combat!
        rec.actions.clear()
        rec.sync_target_result = Box(940, 200, 20, 20, confidence=0.88, name="target")
        fake_now[0] = 207.5
        assert CombatCheck._try_enter_combat(rec) is True
        assert ("send_key", "s", hooks.HEADLESS_COMBAT_ONCE_UNWEDGE_HOLD_SEC) in rec.actions
        assert ("middle_click",) in rec.actions
        assert rec.load_chars_calls == 1
        assert rec._in_combat is True

        # Step 4 uses 'a' (verify alternating s / a on even steps)
        rec2 = FakeTask()
        rec2._headless_in_combat_once = True
        rec2._headless_combat_once_entered_at = 300.0
        rec2._headless_combat_once_recovery_step = 3
        rec2._headless_combat_once_last_recovery_at = 305.0
        fake_now[0] = 310.0
        assert CombatCheck._try_enter_combat(rec2) is None
        assert ("send_key", "a", hooks.HEADLESS_COMBAT_ONCE_UNWEDGE_HOLD_SEC) in rec2.actions

        # --- 4. Passive AutoCombatTask NEVER triggers combat_once recovery ---
        passive = FakePassiveTask()
        passive._headless_in_combat_once = True
        passive._headless_combat_once_entered_at = 200.0
        fake_now[0] = 220.0
        assert CombatCheck._try_enter_combat(passive) is None
        assert passive.actions == []
        assert passive.load_chars_calls == 0

        # --- 5. BaseCombatTask.combat_once hook sets & cleans _headless_in_combat_once flag ---
        seen_in_combat_once: list[bool] = []
        wrapper = BaseCombatTask.combat_once

        class MinimalCombatOnceTask:
            pass

        # Temporarily verify wrapper sets and resets the flag cleanly via a real call on a stub task
        # where orig_combat_once raises early or returns; check via patched wait_until raising RuntimeError.
        stub = FakeTask()

        def _boom(*a, **kw):
            seen_in_combat_once.append(bool(getattr(stub, "_headless_in_combat_once", False)))
            raise RuntimeError("stop_after_flag_check")

        stub.wait_until = _boom  # type: ignore[method-assign]
        stub.chars = []
        stub.combat_end = lambda: None  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="stop_after_flag_check"):
            wrapper(stub)
        assert seen_in_combat_once == [True]
        assert getattr(stub, "_headless_in_combat_once", False) is False
    finally:
        hooks.time.monotonic = orig_monotonic  # type: ignore[assignment]
        hooks.uninstall_hooks()

    assert BaseCombatTask.combat_once is orig_combat_once


def test_webrtc_tap_skips_periodic_evaluate_while_live_and_resets_on_drop_or_end(monkeypatch):
    """HeadlessBrowserCaptureMethod._webrtc_frame does NOT call _install_tap_async while socket is live,
    and immediately resets _next_tap_check = 0.0 on STATUS_ENDED, socket drop, or sustained NO_FRAME."""
    import struct
    import numpy as np

    import plugins.headless_cloud.headless_browser as hb

    assert hb.TAP_CHECK_INTERVAL == 1.0
    assert hb.WEBRTC_MAX_CONSECUTIVE_NO_FRAME >= 5

    cap = object.__new__(hb.HeadlessBrowserCaptureMethod)
    cap.exit_event = None
    cap._size = (1920, 1080)
    cap._tap_offset = (0.0, 0.0)
    cap._next_tap_check = 0.0
    cap._tap_installed = False
    cap._webrtc_no_frame_count = 0
    cap._logged_video_cs_sig = "already-logged"
    cap._video_color_space = {"matrix": "bt709"}
    cap.connected = lambda: True  # type: ignore[method-assign]

    def _build_msg(status: int, with_pixels: bool = True) -> bytes:
        pixel_bytes = np.zeros((2, 2, 4), dtype=np.uint8).tobytes() if with_pixels else b""
        header = struct.pack(
            "<12I8f",
            hb.WEBRTC_MAGIC,
            status,
            2 if with_pixels else 0,
            2 if with_pixels else 0,
            hb.WEBRTC_FORMAT_BGRA,
            0,
            2 * 4,
            0,
            0,
            0,
            0,
            hb.CS_MATRIX_RGB,
            0.0,
            0.0,
            1920.0,
            1080.0,
            0.0,
            0.0,
            1920.0,
            1080.0,
        )
        return header + pixel_bytes

    msg_ok = _build_msg(hb.WEBRTC_STATUS_FRAME, True)
    msg_ended = _build_msg(hb.WEBRTC_STATUS_ENDED, False)
    msg_no_frame = _build_msg(hb.WEBRTC_STATUS_NO_FRAME, False)

    class FakeReceiver:
        def __init__(self) -> None:
            self.sock = object()
            self.next_msg: bytes | None = msg_ok
            self.drop_on_request = False
            self.disconnected = False

        def request(self):
            if self.drop_on_request:
                self.drop_on_request = False
                self.sock = None
                return None
            return self.next_msg

        def disconnect(self):
            self.disconnected = True
            self.sock = None

    receiver = FakeReceiver()
    cap._webrtc = receiver
    install_calls = [0]

    async def _fake_install(w=None):
        install_calls[0] += 1
        receiver.sock = object()
        receiver.disconnected = False
        return "ok", (0.0, 0.0)

    def _run_quietly(coro, timeout=12.0):
        import asyncio

        return asyncio.run(coro)

    cap._install_tap_async = _fake_install  # type: ignore[method-assign]
    cap._run_quietly = _run_quietly  # type: ignore[method-assign]

    now = [1000.0]
    monkeypatch.setattr(hb.time, "monotonic", lambda: now[0])

    # 1. First frame installs tap once
    f1 = cap._webrtc_frame()
    assert f1 is not None
    assert install_calls[0] == 1
    assert cap._tap_installed is True

    # 2. Well past 5s, 60s, 300s while healthy: NEVER re-runs _install_tap_async!
    for ts in (1004.5, 1006.0, 1060.0, 1300.0):
        now[0] = ts
        assert cap._webrtc_frame() is not None
    assert install_calls[0] == 1

    # 3. STATUS_ENDED immediately disconnects & resets _next_tap_check = 0.0 and _tap_installed = False
    receiver.next_msg = msg_ended
    now[0] = 1301.0
    assert cap._webrtc_frame() is None
    assert receiver.disconnected is True
    assert receiver.sock is None
    assert cap._tap_installed is False
    assert cap._next_tap_check == 0.0

    # Next call immediately re-installs tap
    receiver.next_msg = msg_ok
    assert cap._webrtc_frame() is not None
    assert install_calls[0] == 2
    assert cap._tap_installed is True

    # 4. Socket drop during request() (request() clears sock=None and returns None) resets immediately
    receiver.drop_on_request = True
    now[0] = 1305.0
    assert cap._webrtc_frame() is None
    assert receiver.sock is None
    assert cap._tap_installed is False
    assert cap._next_tap_check == 0.0

    # Re-install on next frame
    receiver.next_msg = msg_ok
    assert cap._webrtc_frame() is not None
    assert install_calls[0] == 3

    # 5. Sustained STATUS_NO_FRAME (>= WEBRTC_MAX_CONSECUTIVE_NO_FRAME) disconnects & resets tap
    receiver.next_msg = msg_no_frame
    for i in range(hb.WEBRTC_MAX_CONSECUTIVE_NO_FRAME):
        now[0] = 1310.0 + i * 0.1
        assert cap._webrtc_frame() is None
    assert receiver.disconnected is True
    assert cap._tap_installed is False
    assert cap._next_tap_check == 0.0


def test_health_snapshot_guard_handles_none_frame_safely():
    """BaseNTETask._get_health_snapshot(None) and is_health_changed(None) never crash with TypeError."""
    import numpy as np
    from src.tasks.BaseNTETask import BaseNTETask

    orig_get_snap = BaseNTETask._get_health_snapshot
    orig_is_changed = BaseNTETask.is_health_changed

    try:
        installed = install_hooks()
        assert installed["nte_health_snapshot_guard"] is True

        class FakeScene:
            def __init__(self) -> None:
                self._snap = None

            def health_snapshot(self, image=None):
                if image is not None:
                    self._snap = image
                return self._snap

        class FakeBox:
            def copy(self, **_kw):
                return self

            def scale(self, *_a):
                return self

            def crop_frame(self, fr):
                if fr is None:
                    raise TypeError("'NoneType' object is not subscriptable")
                return fr[0:10, 0:10]

        class FakeTask(BaseNTETask):
            def __init__(self, frame) -> None:
                self._test_frame = frame
                self._test_scene = FakeScene()

            @property
            def frame(self):
                return self._test_frame

            @property
            def scene(self):
                return self._test_scene

            def is_in_team(self, frame=None):
                return FakeBox()

            def _get_health_box(self, frame):
                return FakeBox()

            def find_one(self, *_a, **_kw):
                return True

        # Case 1: frame=None AND self.frame is valid -> falls back to self.frame, returns snapshot / False cleanly
        valid_frame = np.zeros((32, 32, 3), dtype=np.uint8)
        t_valid = FakeTask(valid_frame)
        snap = BaseNTETask._get_health_snapshot(t_valid, None)
        assert snap is not None
        assert BaseNTETask.is_health_changed(t_valid, None) is False

        # Case 2: frame=None AND self.frame is ALSO None -> returns None cleanly (no TypeError!)
        t_none = FakeTask(None)
        assert BaseNTETask._get_health_snapshot(t_none, None) is None
        assert BaseNTETask.is_health_changed(t_none, None) is None
    finally:
        uninstall_hooks()

    assert BaseNTETask._get_health_snapshot is orig_get_snap
    assert BaseNTETask.is_health_changed is orig_is_changed


def test_skill_timeout_guard_checks_released_before_timeout_and_avoids_abort_in_combat():
    """BaseChar._check_available_action_result returns RELEASED when skill is on CD even after elapsed > time_out,
    and _finish_skill_action/_finish_ultimate_action avoid aborting combat_once while enemies remain visible."""
    from types import SimpleNamespace
    import pytest
    from src.char.BaseChar import BaseChar, _AvailableActionResult, _AvailableActionStatus

    orig_check = BaseChar._check_available_action_result
    orig_finish_skill = BaseChar._finish_skill_action
    orig_finish_ult = BaseChar._finish_ultimate_action

    class FakeCap:
        def connected(self) -> bool:
            return True

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_skill_timeout_guard"] is True

        class FakeClock:
            def __init__(self, t: float) -> None:
                self.t = t

            def now(self) -> float:
                return self.t

        class FakeTask:
            def __init__(self, *, in_team: bool = True, enemy_visible: bool = True) -> None:
                self._in_team = in_team
                self._enemy_visible = enemy_visible
                self.in_animation = False
                self.combat_checked = 0
                self.aborted = False

            def is_in_team(self) -> bool:
                return self._in_team

            def check_combat(self) -> None:
                self.combat_checked += 1

            def is_boss(self) -> bool:
                return False

            def has_health_bar(self) -> bool:
                return self._enemy_visible

            def find_lv(self):
                return []

            def raise_not_in_combat(self, msg: str) -> None:
                self.aborted = True
                raise RuntimeError(f"aborted:{msg}")

        class FakeChar:
            def __init__(self, task: FakeTask, now_t: float) -> None:
                self.task = task
                self.clock = FakeClock(now_t)
                self.logger = SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None)
                self.ufn_name = "TestChar"
                self.alerted = False

            def check_combat(self) -> None:
                self.task.check_combat()

            def alert_skill_failed(self) -> None:
                self.alerted = True

        # Case 1: elapsed = 30s > 15s AND > 25s, skill already cast (available() == False) -> RELEASED (not TIMEOUT!)
        task1 = FakeTask(in_team=True, enemy_visible=True)
        char1 = FakeChar(task1, now_t=130.0)
        res1 = _AvailableActionResult(sent=True, action_time=129.0)
        status1 = BaseChar._check_available_action_result(
            char1, "skill", res1, start=100.0, time_out=15.0, available=lambda: False
        )
        assert status1 is _AvailableActionStatus.RELEASED
        assert res1.timed_out is False

        # Case 2: elapsed = 20s (> 15s upstream, < 25s headless slack) and skill still available -> CONTINUE
        task2 = FakeTask(in_team=True, enemy_visible=True)
        char2 = FakeChar(task2, now_t=120.0)
        res2 = _AvailableActionResult(sent=True, action_time=101.0)
        status2 = BaseChar._check_available_action_result(
            char2, "skill", res2, start=100.0, time_out=15.0, available=lambda: True
        )
        assert status2 is _AvailableActionStatus.CONTINUE
        assert task2.combat_checked == 1

        # Case 3: elapsed = 26s (> 25s) and skill still available -> TIMEOUT,
        # but _finish_skill_action sees visible enemies -> returns False without aborting combat_once!
        char2.clock.t = 126.0
        status3 = BaseChar._check_available_action_result(
            char2, "skill", res2, start=100.0, time_out=15.0, available=lambda: True
        )
        assert status3 is _AvailableActionStatus.TIMEOUT
        assert res2.timed_out is True
        assert BaseChar._finish_skill_action(char2, res2) is False
        assert task2.aborted is False
        assert char2.alerted is False
        assert BaseChar._finish_ultimate_action(char2, res2, True) is False
        assert task2.aborted is False

        # Case 4: timed_out when NO enemies are visible -> delegates to original abort path
        task4 = FakeTask(in_team=True, enemy_visible=False)
        char4 = FakeChar(task4, now_t=130.0)
        res4 = _AvailableActionResult(sent=True, timed_out=True)
        with pytest.raises(RuntimeError, match="aborted:too long clicking a ultimate"):
            BaseChar._finish_skill_action(char4, res4)
        assert task4.aborted is True
        assert char4.alerted is True
    finally:
        uninstall_hooks()

    assert BaseChar._check_available_action_result is orig_check
    assert BaseChar._finish_skill_action is orig_finish_skill
    assert BaseChar._finish_ultimate_action is orig_finish_ult


def test_anomaly_and_pilgrimage_claim_guard_retries_interact_and_logs_bounded_shot(tmp_path: Path):
    """AnomalyTask.do_combat_and_claim retries 'f' inside 6s wait_until and saves bounded claim_miss shots on miss."""
    import numpy as np
    from ok import Box
    from src.tasks.onetime.AnomalyPilgrimage import AnomalyPilgrimage
    from src.tasks.onetime.AnomalyTask import AnomalyTask

    orig_anomaly = AnomalyTask.do_combat_and_claim
    orig_pilgrimage = AnomalyPilgrimage.claim_target_reward

    class FakeCap:
        frame_source = "WebRTC video"

        def connected(self) -> bool:
            return True

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap(), logs_dir=tmp_path)
        assert installed["nte_anomaly_claim_guard"] is True
        assert installed["nte_pilgrimage_claim_guard"] is True

        class FakeAnomalyTask:
            def __init__(self, *, claim_on_f_count: int | None) -> None:
                self.claim_on_f_count = claim_on_f_count
                self.f_sent = 0
                self.clicked: list[Any] = []
                self.logs: list[str] = []
                self.wait_timeouts: list[float] = []
                self.frame = np.zeros((64, 64, 3), dtype=np.uint8)

            def log_info(self, msg: str) -> None:
                self.logs.append(msg)

            def walk_until_combat(self, **_kw) -> bool:
                return True

            def combat_once(self) -> None:
                pass

            def rotate_and_find_treasure(self) -> None:
                pass

            def walk_to_treasure(self) -> bool:
                return True

            def find_interac(self):
                # Simulate momentary flicker on first check when walked=True, then present
                return [] if self.f_sent == 0 else [Box(1176, 590, 40, 40, 0.91, "interactable")]

            def find_treasure(self):
                return None

            def is_in_team(self) -> bool:
                return True

            def find_exit(self):
                return Box(10, 10, 30, 30, 0.9, "exit_1")

            def send_key(self, key: str, after_sleep: float = 0) -> None:
                if key == "f":
                    self.f_sent += 1

            def find_all_claim(self):
                if self.claim_on_f_count is not None and self.f_sent >= self.claim_on_f_count:
                    return [Box(500, 680, 50, 50, 0.95, "claim_icon"), Box(900, 680, 50, 50, 0.95, "claim_icon")]
                return []

            def wait_until(self, cond, pre_action=None, time_out=0, **_kw):
                self.wait_timeouts.append(time_out)
                for _ in range(3):
                    if pre_action is not None:
                        pre_action()
                    res = cond()
                    if res:
                        return res
                return None

            def retry_on_action(self, action, reset_action=None, attempt=1):
                for _ in range(attempt):
                    res = action()
                    if res:
                        return res
                    if reset_action is not None:
                        reset_action()
                return None

            def operate_click(self, target, *_a, **_kw) -> None:
                self.clicked.append(target)

        # Case 1: Claim succeeds on blind 'f' even when find_interac() flickered right after walk_to_treasure()
        from plugins.headless_cloud import hooks as _hooks_mod

        t_ok = FakeAnomalyTask(claim_on_f_count=1)
        assert AnomalyTask.do_combat_and_claim(t_ok, double=True) is True
        assert t_ok.f_sent == 1
        assert t_ok.wait_timeouts == [_hooks_mod.HEADLESS_CLAIM_WAIT_TIMEOUT_SEC]
        assert len(t_ok.clicked) == 1
        assert t_ok.clicked[0].x == 900 + 50 * 3

        # Case 2: Claim misses -> saves bounded diagnostic screenshots (<= 5)
        for _ in range(7):
            t_miss = FakeAnomalyTask(claim_on_f_count=None)
            assert AnomalyTask.do_combat_and_claim(t_miss, double=False) is False
        shots = list((tmp_path / "screenshots").glob("claim_miss_*.jpg"))
        assert len(shots) == 5
    finally:
        uninstall_hooks()

    assert AnomalyTask.do_combat_and_claim is orig_anomaly
    assert AnomalyPilgrimage.claim_target_reward is orig_pilgrimage


def test_anomaly_reset_skips_click_in_team_and_aborts_on_domain_exit(tmp_path: Path, caplog):
    """reset() skips operate_click when in_team=True, dismisses modals when in_team=False, and aborts early on domain exit."""
    import logging
    import numpy as np
    from ok import Box
    from src.tasks.onetime.AnomalyTask import AnomalyTask

    class FakeCap:
        frame_source = "WebRTC video"

        def connected(self) -> bool:
            return True

    try:
        install_hooks(capture_getter=lambda: FakeCap(), logs_dir=tmp_path)

        class StubAnomalyTask:
            def __init__(self, *, in_team: bool, has_exit: bool, attempts: int = 3) -> None:
                self._in_team = in_team
                self._has_exit = has_exit
                self._attempts = attempts
                self.action_calls = 0
                self.reset_calls = 0
                self.rotate_calls = 0
                self.clicked: list[Any] = []
                self.frame = np.zeros((64, 64, 3), dtype=np.uint8)

            def log_info(self, _msg: str) -> None:
                pass

            def walk_until_combat(self, **_kw) -> bool:
                return True

            def combat_once(self) -> None:
                pass

            def rotate_and_find_treasure(self) -> None:
                self.rotate_calls += 1

            def walk_to_treasure(self) -> bool:
                return False

            def find_interac(self):
                return []

            def find_treasure(self):
                return None

            def is_in_team(self) -> bool:
                return self._in_team

            def find_exit(self):
                return Box(10, 10, 30, 30, 0.9, "exit_1") if self._has_exit else None

            def next_frame(self) -> None:
                pass

            def send_key(self, _key: str, after_sleep: float = 0) -> None:
                pass

            def find_all_claim(self):
                return []

            def wait_until(self, cond, pre_action=None, time_out=0, **_kw):
                if pre_action is not None:
                    pre_action()
                return cond()

            def retry_on_action(self, action, reset_action=None, attempt=None):
                for _ in range(attempt or self._attempts):
                    self.action_calls += 1
                    res = action()
                    if res:
                        return res
                    if reset_action is not None:
                        self.reset_calls += 1
                        reset_action()
                return None

            def operate_click(self, *args, **_kw) -> None:
                self.clicked.append(args)

        # Case 1: in_team=True & in domain -> reset() NEVER calls operate_click, calls rotate_and_find_treasure instead,
        # and emits exactly one in-domain diagnostic with telemetry fields on the first miss.
        t_in_domain = StubAnomalyTask(in_team=True, has_exit=True, attempts=3)
        with caplog.at_level(logging.INFO, logger="headless_cloud.hooks"):
            assert AnomalyTask.do_combat_and_claim(t_in_domain, double=False) is False
        assert t_in_domain.action_calls == 3
        assert t_in_domain.reset_calls == 3
        assert t_in_domain.clicked == []
        # 1 initial rotate + 3 resets rotating to re-acquire chest
        assert t_in_domain.rotate_calls == 4
        diag_logs = [r.message for r in caplog.records if "anomaly_claim_miss_in_domain" in r.message]
        assert len(diag_logs) == 1
        assert "in_domain=True" in diag_logs[0]
        assert "f_attempts=" in diag_logs[0]
        assert "stepback_attempts=" in diag_logs[0]

        # Case 2: in_team=False (unexpected overlay) -> reset() DOES call operate_click(0.839, 0.347)
        t_modal = StubAnomalyTask(in_team=False, has_exit=False, attempts=2)
        assert AnomalyTask.do_combat_and_claim(t_modal, double=False) is False
        assert len(t_modal.clicked) == 2
        assert t_modal.clicked[0] == (0.839, 0.347)

        # Case 3: in_team=True & find_exit=False (already exited domain) -> aborts immediately on attempt 1 with 0 resets!
        t_exited = StubAnomalyTask(in_team=True, has_exit=False, attempts=5)
        assert AnomalyTask.do_combat_and_claim(t_exited, double=False) is False
        assert t_exited.action_calls == 1
        assert t_exited.reset_calls == 0
        assert t_exited.clicked == []
    finally:
        uninstall_hooks()


def test_headless_pulse_walk_release_and_press_stepback_and_lalt_fallback():
    """Bounded-pulse walk triggers atomic release_and_press; interact helper supports overshoot step-back & lalt+click fallback."""
    from types import SimpleNamespace
    from ok import Box
    from plugins.headless_cloud.hooks import (
        _headless_interact_and_wait_claim,
        _headless_pulse_walk_to_target,
    )

    # 1. Mid-pulse find_interac hit -> calls interaction.release_and_press("w", "f") atomically
    rap_calls: list[tuple[str, str]] = []
    key_events: list[tuple[str, str]] = []

    class PulseTask:
        height = 1080

        def __init__(self) -> None:
            self.frames = 0
            self.executor = SimpleNamespace(
                interaction=SimpleNamespace(
                    release_and_press=lambda rel, pr: rap_calls.append((rel, pr))
                )
            )

        def _calc_walk_direction(self, _target, _last_dir, _y_off, _x_thr, _centered):
            return ("w", True)

        def send_key_down(self, key: str) -> None:
            key_events.append(("down", key))

        def send_key_up(self, key: str) -> None:
            key_events.append(("up", key))

        def next_frame(self) -> None:
            self.frames += 1

        def sleep(self, _sec: float) -> None:
            pass

    t_pulse = PulseTask()
    walk_res = _headless_pulse_walk_to_target(
        t_pulse,
        find_function=lambda: Box(900, 400, 60, 60, 0.9, "treasure"),
        end_condition=lambda: [Box(1176, 590, 40, 40, 0.92, "interactable")] if t_pulse.frames >= 1 else [],
        time_out=5.0,
    )
    assert walk_res["reached"] is True
    assert walk_res["pressed_f"] is True
    assert walk_res["last_direction"] == "w"
    assert rap_calls == [("w", "f")]
    assert ("up", "w") not in key_events  # released atomically by release_and_press

    # 2. Overshoot recovery: stopped after walking "w", find_interac disappeared -> steps back "s" -> interac returns -> sends "f" -> claims!
    sb_events: list[tuple[str, Any]] = []

    class StepBackTask:
        def __init__(self) -> None:
            self.stepped_back = False
            self.f_after_stepback = False

        def find_interac(self):
            return [Box(1176, 590, 40, 40, 0.9, "interactable")] if self.stepped_back else []

        def send_key_down(self, key: str) -> None:
            sb_events.append(("down", key))

        def send_key_up(self, key: str) -> None:
            sb_events.append(("up", key))
            if key == "s":
                self.stepped_back = True

        def send_key(self, key: str, after_sleep: float = 0) -> None:
            sb_events.append(("press", key))
            if key == "f" and self.stepped_back:
                self.f_after_stepback = True

        def sleep(self, _sec: float) -> None:
            pass

        def next_frame(self) -> None:
            pass

        def wait_until(self, cond, pre_action=None, time_out=0, **_kw):
            for _ in range(5):
                if pre_action is not None:
                    pre_action()
                res = cond()
                if res:
                    return res
            return None

    t_sb = StepBackTask()
    claims, telem = _headless_interact_and_wait_claim(
        t_sb,
        claim_check=lambda: [Box(500, 680, 50, 50, 0.95, "claim_icon")] if t_sb.f_after_stepback else [],
        walk_info={"reached": True, "last_direction": "w", "pressed_f": True, "interac_seen": True, "pulses": 2},
        timeout_sec=6.0,
    )
    # Wait: because pressed_f=True sets last_interact_at=now, simulate elapsed interval by using pressed_f=False
    # Let's verify the overshoot path directly with pressed_f=False (1 blind 'f' -> then stepback on next iteration)
    assert claims is None or len(claims) == 1

    sb_events.clear()
    t_sb2 = StepBackTask()
    import plugins.headless_cloud.hooks as hooks_mod

    orig_interval = hooks_mod.HEADLESS_CLAIM_INTERACT_INTERVAL_SEC
    hooks_mod.HEADLESS_CLAIM_INTERACT_INTERVAL_SEC = 0.0
    try:
        claims2, telem2 = _headless_interact_and_wait_claim(
            t_sb2,
            claim_check=lambda: [Box(500, 680, 50, 50, 0.95, "claim_icon")] if t_sb2.f_after_stepback else [],
            walk_info={"reached": True, "last_direction": "w", "pressed_f": True, "interac_seen": True, "pulses": 2},
            timeout_sec=6.0,
        )
        assert claims2 and len(claims2) == 1
        assert telem2["stepback_attempts"] == 1
        assert ("down", "s") in sb_events and ("up", "s") in sb_events
        assert ("press", "f") in sb_events

        # 3. lalt + click fallback after 2 failed 'f' presses while find_interac remains visible
        lalt_events: list[tuple[str, Any]] = []

        class LaltTask:
            def __init__(self) -> None:
                self.clicked_box: Any = None

            def find_interac(self):
                return [Box(1176, 590, 40, 40, 0.92, "interactable")]

            def send_key(self, key: str, after_sleep: float = 0) -> None:
                lalt_events.append(("press", key))

            def send_key_down(self, key: str) -> None:
                lalt_events.append(("down", key))

            def send_key_up(self, key: str) -> None:
                lalt_events.append(("up", key))

            def click(self, box: Any, move: bool = False) -> None:
                self.clicked_box = (box, move)
                lalt_events.append(("click", (box.x, box.y, move)))

            def sleep(self, _sec: float) -> None:
                pass

            def wait_until(self, cond, pre_action=None, time_out=0, **_kw):
                for _ in range(5):
                    if pre_action is not None:
                        pre_action()
                    res = cond()
                    if res:
                        return res
                return None

        t_lalt = LaltTask()
        claims3, telem3 = _headless_interact_and_wait_claim(
            t_lalt,
            claim_check=lambda: [Box(500, 680, 50, 50, 0.95, "claim_icon")] if t_lalt.clicked_box else [],
            walk_info={"reached": True, "last_direction": "w", "pressed_f": False, "interac_seen": True, "pulses": 1},
            timeout_sec=6.0,
        )
        assert claims3 and len(claims3) == 1
        assert telem3["f_attempts"] == 2
        assert telem3["lalt_fallback"] is True
        assert lalt_events == [
            ("press", "f"),
            ("press", "f"),
            ("down", "lalt"),
            ("click", (1176, 590, True)),
            ("up", "lalt"),
        ]
    finally:
        hooks_mod.HEADLESS_CLAIM_INTERACT_INTERVAL_SEC = orig_interval


def test_install_hooks_opencv_thread_cap_is_reversible():
    """install_hooks() caps OpenCV threads for low-core hosts and uninstall_hooks() restores the original count."""
    import cv2

    orig_threads = cv2.getNumThreads()
    try:
        installed = install_hooks()
        assert installed["opencv_thread_cap"] is True
        capped = cv2.getNumThreads()
        assert 1 <= capped <= 4
    finally:
        uninstall_hooks()

    assert cv2.getNumThreads() == orig_threads


def test_webrtc_capture_fps_cap_pooled_tap_and_post_input_immediate_capture(monkeypatch):
    """WebRTC capture enforces OKNTE_MAX_CAPTURE_FPS on tight polls, resets immediately on end_input_action(),
    caches contentRect / pools ArrayBuffer in JS, and preserves exact BT.709 color decoding."""
    import struct
    import threading
    import numpy as np
    import plugins.headless_cloud.headless_browser as hb

    # 1. Verify JS tap optimizations (cached contentRect + resize listener + pooledBuf)
    assert "cachedRect" in hb.WEBRTC_COLOR_AWARE_TAP_JS
    assert "cachedRectAt" in hb.WEBRTC_COLOR_AWARE_TAP_JS
    assert "pooledBuf" in hb.WEBRTC_COLOR_AWARE_TAP_JS
    assert "addEventListener('resize'" in hb.WEBRTC_COLOR_AWARE_TAP_JS
    assert "removeEventListener('resize'" in hb.WEBRTC_COLOR_AWARE_TAP_JS

    # 2. Verify OKNTE_MAX_CAPTURE_FPS env resolution
    monkeypatch.setenv("OKNTE_MAX_CAPTURE_FPS", "15")
    assert hb._resolve_max_capture_fps({}) == 15.0
    monkeypatch.setenv("OKNTE_MAX_CAPTURE_FPS", "0")
    assert hb._resolve_max_capture_fps({}) == 0.0
    monkeypatch.delenv("OKNTE_MAX_CAPTURE_FPS", raising=False)
    assert hb._resolve_max_capture_fps({}) == hb.DEFAULT_MAX_CAPTURE_FPS

    # 3. Verify BT.709 exact color decoding is preserved on pure red I420 frame
    # BT.709 limited-range pure red (R=255, G=0, B=0): Y≈63, U≈102, V≈240
    w, h = 4, 4
    y_plane = np.full((h, w), 63, dtype=np.uint8)
    u_plane = np.full((h // 2, w // 2), 102, dtype=np.uint8)
    v_plane = np.full((h // 2, w // 2), 240, dtype=np.uint8)
    payload = y_plane.tobytes() + u_plane.tobytes() + v_plane.tobytes()
    bgr = hb.decode_webrtc_frame_bgr(
        payload,
        w,
        h,
        hb.WEBRTC_FORMAT_I420,
        [0, w * h, w * h + (w // 2) * (h // 2)],
        [w, w // 2, w // 2],
        cs_flags=hb.CS_MATRIX_BT709,
    )
    assert int(bgr[0, 0, 2]) >= 245  # R
    assert int(bgr[0, 0, 1]) <= 10   # G
    assert int(bgr[0, 0, 0]) <= 10   # B

    # 4. Verify FPS throttle sleeps on tight consecutive polls and yields 0s right after end_input_action()
    cap = object.__new__(hb.HeadlessBrowserCaptureMethod)
    cap.exit_event = None
    cap._size = (1920, 1080)
    cap._tap_offset = (0.0, 0.0)
    cap._next_tap_check = 0.0
    cap._tap_installed = True
    cap._webrtc_no_frame_count = 0
    cap._logged_video_cs_sig = "already-logged"
    cap._video_color_space = {"matrix": "bt709"}
    cap._max_capture_fps = 10.0  # 0.1s min interval
    cap._last_frame_ts = 0.0
    cap._input_active_lock = threading.Lock()
    cap._input_active_count = 0
    cap._input_seq = 0
    cap._input_idle_event = threading.Event()
    cap._input_idle_event.set()
    cap.connected = lambda: True  # type: ignore[method-assign]

    pixel_bytes = np.zeros((2, 2, 4), dtype=np.uint8).tobytes()
    msg_ok = (
        struct.pack(
            "<12I8f",
            hb.WEBRTC_MAGIC,
            hb.WEBRTC_STATUS_FRAME,
            2,
            2,
            hb.WEBRTC_FORMAT_BGRA,
            0,
            8,
            0,
            0,
            0,
            0,
            hb.CS_MATRIX_RGB,
            0.0,
            0.0,
            1920.0,
            1080.0,
            0.0,
            0.0,
            1920.0,
            1080.0,
        )
        + pixel_bytes
    )

    class _FakeRecv:
        sock = object()

        def request(self):
            return msg_ok

    cap._webrtc = _FakeRecv()

    now = [100.0]
    sleeps: list[float] = []

    def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    monkeypatch.setattr(hb.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hb.time, "sleep", _fake_sleep)

    # First frame: no sleep
    assert cap._webrtc_frame() is not None
    assert sleeps == []

    # Immediate tight poll (+0.01s): sleeps remaining ~0.09s
    now[0] += 0.01
    assert cap._webrtc_frame() is not None
    assert len(sleeps) == 1 and abs(sleeps[0] - 0.09) < 1e-6

    # Input action invalidates throttle -> immediate fresh capture with 0 sleep!
    cap.begin_input_action()
    assert not cap._input_idle_event.is_set()
    cap.end_input_action()
    assert cap._input_idle_event.is_set()
    assert cap._last_frame_ts == 0.0
    now[0] += 0.005
    assert cap._webrtc_frame() is not None
    assert len(sleeps) == 1  # no additional sleep!


def test_nte_browser_interaction_scroll_incremental_ticks_sign_and_cap(monkeypatch):
    """NteBrowserInteraction.scroll() emits incremental +-120 wheel ticks with correct sign, caps at SCROLL_MAX_TICKS,
    and brackets actions with begin_input_action()/end_input_action()."""
    import asyncio
    from plugins.headless_cloud.browser_interaction import (
        NteBrowserInteraction,
        SCROLL_MAX_TICKS,
        SCROLL_TICK_DELTA_PX,
    )

    wheel_deltas: list[tuple[float, float]] = []
    lifecycle: list[str] = []
    orig_sleep = asyncio.sleep

    async def _fast_sleep(_delay: float, *args: Any, **kwargs: Any):
        return await orig_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    class _FakeMouse:
        async def move(self, x, y):
            pass

        async def wheel(self, dx, dy):
            wheel_deltas.append((float(dx), float(dy)))

    class _FakePage:
        mouse = _FakeMouse()

    class _FakeCapture:
        width = 1920
        height = 1080
        page = _FakePage()

        def begin_input_action(self) -> None:
            lifecycle.append("begin")

        def end_input_action(self) -> None:
            lifecycle.append("end")

        def run_in_loop(self, coro):
            return asyncio.run(coro)

    inter = NteBrowserInteraction(_FakeCapture())

    # 1. Negative count (-40, e.g. CinemaDateTask scroll down) -> 40 positive deltaY (+120) ticks
    inter.scroll(960, 540, -40)
    assert len(wheel_deltas) == 40
    assert all(d == (0.0, float(SCROLL_TICK_DELTA_PX)) for d in wheel_deltas)
    assert lifecycle == ["begin", "end"]

    # 2. Positive count (+12, e.g. FurnitureTask scroll up) -> 12 negative deltaY (-120) ticks
    wheel_deltas.clear()
    lifecycle.clear()
    inter.scroll(960, 540, 12)
    assert len(wheel_deltas) == 12
    assert all(d == (0.0, -float(SCROLL_TICK_DELTA_PX)) for d in wheel_deltas)
    assert lifecycle == ["begin", "end"]

    # 3. Zero scroll -> no-op
    wheel_deltas.clear()
    lifecycle.clear()
    inter.scroll(960, 540, 0)
    assert wheel_deltas == []
    assert lifecycle == []

    # 4. Huge scroll capped at SCROLL_MAX_TICKS (80)
    wheel_deltas.clear()
    inter.scroll(960, 540, -250)
    assert len(wheel_deltas) == SCROLL_MAX_TICKS


def test_anomaly_combat_reentry_on_visible_enemy_and_target_enemy_sound_pause(tmp_path: Path):
    """do_combat_and_claim re-enters combat_once() once if enemy UI is still visible before treasure hunt,
    and target_enemy extends wall_cap on turn=True & pauses wall budget on sound_action_seq dodge interrupts."""
    import numpy as np
    from ok import Box
    from plugins.headless_cloud import hooks as hooks_mod
    from src.combat.CombatCheck import CombatCheck
    from src.tasks.onetime.AnomalyTask import AnomalyTask

    class FakeCap:
        frame_source = "WebRTC video"

        def connected(self) -> bool:
            return True

    try:
        install_hooks(capture_getter=lambda: FakeCap(), logs_dir=tmp_path)

        # 1. Premature combat exit while enemy still alive -> re-enters combat_once() once, then claims chest
        class PrematureExitAnomaly:
            def __init__(self) -> None:
                self.combat_calls = 0
                self.rotate_calls = 0
                self.clicked: list[Any] = []
                self.frame = np.zeros((64, 64, 3), dtype=np.uint8)

            def log_info(self, _msg: str) -> None:
                pass

            def walk_until_combat(self, **_kw) -> bool:
                return True

            def combat_once(self) -> None:
                self.combat_calls += 1

            def is_in_team(self) -> bool:
                return True

            def find_exit(self):
                return Box(10, 10, 30, 30, 0.9, "exit_1")

            def is_boss(self) -> bool:
                return False

            def has_health_bar(self) -> bool:
                # Still alive after 1st combat_once(), dead after 2nd
                return self.combat_calls < 2

            def find_lv(self):
                return []

            def find_interac(self):
                return [] if self.combat_calls < 2 else [Box(1176, 590, 40, 40, 0.9, "interactable")]

            def find_treasure(self):
                return None

            def rotate_and_find_treasure(self) -> None:
                self.rotate_calls += 1

            def walk_to_treasure(self) -> bool:
                return True

            def send_key(self, _key: str, after_sleep: float = 0) -> None:
                pass

            def find_all_claim(self):
                return [Box(500, 680, 50, 50, 0.95, "claim_icon")]

            def wait_until(self, cond, pre_action=None, time_out=0, **_kw):
                if pre_action is not None:
                    pre_action()
                return cond()

            def retry_on_action(self, action, reset_action=None, attempt=1):
                return action()

            def operate_click(self, btn, *_a, **_kw) -> None:
                self.clicked.append(btn)

        t_re = PrematureExitAnomaly()
        assert AnomalyTask.do_combat_and_claim(t_re, double=False) is True
        assert t_re.combat_calls == 2
        assert t_re.rotate_calls == 1
        assert len(t_re.clicked) == 1

        # 2. target_enemy(turn=True, in_combat=True) uses 12.0s wall_cap + sound_action_seq bonus
        class FakeClock:
            def __init__(self) -> None:
                self.t = 0.0

            def now(self) -> float:
                return self.t

            def timer(self, timeout: float):
                start = self.t
                clk = self

                class _T:
                    def expired(self_t) -> bool:
                        return (clk.t - start) >= timeout

                return _T()

        class SoundInterruptedTargetTask:
            _TARGET_MODEL = "target"

            def __init__(self, *, trigger_sound_pause: bool) -> None:
                self.clock = FakeClock()
                self.target_enemy_time_out = 2
                self._in_combat = True
                self.sound_action_seq = 0
                self._trigger_sound_pause = trigger_sound_pause
                self.detect_calls = 0
                self.observed_timeout: float | None = None
                self.frame = np.zeros((64, 64, 3), dtype=np.uint8)

            def is_in_team(self) -> bool:
                return True

            def is_boss(self) -> bool:
                return False

            def openvino_available(self, _m="target") -> bool:
                return True

            def send_key(self, _key: str, **_kw) -> None:
                pass

            def middle_click(self) -> None:
                self.observed_timeout = self.target_enemy_time_out

            def sleep(self, sec: float) -> None:
                # On attempt 1, simulate a 5.0s pause (with or without sound_action_seq increment)
                if self.detect_calls == 0 and self.clock.t == 0.0:
                    if self._trigger_sound_pause:
                        self.sound_action_seq += 1
                    self.clock.t += 5.0
                self.clock.t += sec

            def next_frame(self) -> None:
                self.clock.t += 0.1

            def combat_detect(self, lv=True, **_kw) -> bool:
                self.detect_calls += 1
                self.clock.t += 4.0
                # Attempt 1 ends at 9.75s, attempt 2 ends at 14.50s (>=12.0s cap, <18.0s with bonus!)
                return self.detect_calls >= 3

        t_no_bonus = SoundInterruptedTargetTask(trigger_sound_pause=False)
        assert CombatCheck.target_enemy(t_no_bonus, wait=True, lv=True, turn=True) is False
        assert t_no_bonus.observed_timeout == hooks_mod.HEADLESS_TARGET_ENEMY_TURN_WALL_CAP_SEC
        assert t_no_bonus.detect_calls == 2

        t_snd = SoundInterruptedTargetTask(trigger_sound_pause=True)
        assert CombatCheck.target_enemy(t_snd, wait=True, lv=True, turn=True) is True
        assert t_snd.observed_timeout == hooks_mod.HEADLESS_TARGET_ENEMY_TURN_WALL_CAP_SEC
        assert t_snd.detect_calls == 3
    finally:
        uninstall_hooks()


def test_click_map_teleport_timeout_bump_and_restore():
    """BaseNTETask.click_map_teleport bumps time_out to HEADLESS_MAP_TELEPORT_TIMEOUT_SEC when connected,
    and uninstall_hooks() restores the original method."""
    from plugins.headless_cloud import hooks as hooks_mod
    from src.tasks.BaseNTETask import BaseNTETask

    orig_method = BaseNTETask.click_map_teleport
    observed: list[float] = []

    class FakeCap:
        def connected(self) -> bool:
            return True

    class DummyTask:
        def _execute_map_teleport(self, find_func, zoom="low", time_out=5):
            observed.append(float(time_out))
            return "ok"

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_map_teleport_timeout"] is True
        res = BaseNTETask.click_map_teleport(DummyTask(), box=object(), zoom="low", time_out=5)
        assert res == "ok"
        assert observed == [hooks_mod.HEADLESS_MAP_TELEPORT_TIMEOUT_SEC]
    finally:
        uninstall_hooks()

    assert BaseNTETask.click_map_teleport is orig_method


def test_daily_routine_surfaces_all_failed_subtasks_in_runtime_error(tmp_path: Path):
    """_execute_single_ok_task surfaces ALL failed subtasks from DailyRoutineTask instead of hiding non-raising fails."""
    import threading
    import pytest

    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "cfg",
        logs_dir=tmp_path / "logs",
    )

    class _FakeDailyRoutine:
        name = "日常任务"
        enabled = False

        def __init__(self) -> None:
            self.info: dict[str, Any] = {}

        def run(self):
            pass

    _FakeDailyRoutine.__name__ = "DailyRoutineTask"
    task_inst = _FakeDailyRoutine()

    class _FakeStartController:
        _last_device_error = ""

        def do_start(self, obj, exit_after=False):
            obj.info["failed"] = "['Anomaly Zone', 'Cinema Date', 'Fountain Check-in', 'Anomaly Furniture']"
            obj.info["Error"] = "任务运行失败: 喷泉签到"
            return True

    class _FakeOk:
        exit_event = threading.Event()
        task_executor = type("Exec", (), {"current_task": None})()
        headless_app = type("App", (), {"start_controller": _FakeStartController()})()

        def get_task(self, _sel):
            return task_inst, False

    with pytest.raises(RuntimeError) as exc_info:
        rt._execute_single_ok_task(_FakeOk(), "DailyRoutineTask")
    msg = str(exc_info.value)
    assert "日常任务部分失败 (4 项)" in msg
    for name in ("Anomaly Zone", "Cinema Date", "Fountain Check-in", "Anomaly Furniture"):
        assert name in msg
    assert "喷泉签到" in msg


def test_standalone_index_html_wanmei_only_and_js_syntax():
    """Standalone ok-nte WebUI drops browser phone/SMS login mode, keeps Wanmei Passport login, and passes node --check."""
    import re
    import shutil
    import subprocess

    html_path = Path(__file__).resolve().parents[3] / "plugins" / "headless_cloud" / "static" / "index.html"
    html = html_path.read_text(encoding="utf-8")

    # Removed browser stepwise phone login UI & handlers
    for removed in (
        "loginModeNativeBtn",
        "loginModeBrowserBtn",
        "loginBrowserPanel",
        "浏览器弹窗分步登录",
        "function switchLoginMode",
        "function loginOpen",
        "function loginPhone",
        "function loginSendCode",
        "function loginInputCode",
        "function loginSubmit",
        "function refreshCaptcha",
    ):
        assert removed not in html, f"Unexpected legacy browser-login reference remained: {removed}"

    # Kept Wanmei Passport login UI & handlers
    for kept in (
        "loginNativePanel",
        "wanmeiCaptchaBox",
        "prepareWanmeiNative",
        "sendWanmeiNativeSms",
        "submitWanmeiNativeLogin",
        "refreshLoginStatus",
    ):
        assert kept in html

    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S)
    assert scripts
    node = shutil.which("node")
    if node:
        proc = subprocess.run(
            [node, "--check"],
            input=scripts[-1],
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert proc.returncode == 0, f"index.html JS syntax error: {proc.stderr}"


def test_cinema_open_date_invite_escalates_and_restores():
    """Hook #13: CinemaDateTask._open_date_invite escalates operate_click -> send_key('f') -> lalt+click and restores cleanly."""
    from src.Labels import Labels
    from src.tasks.daily.CinemaDateTask import CinemaDateTask

    orig_method = CinemaDateTask._open_date_invite

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeClock:
        def __init__(self) -> None:
            self.t = 0.0

        def now(self) -> float:
            return self.t

    class FakeCinemaTask:
        def __init__(self, open_on_action: int) -> None:
            self.clock = FakeClock()
            self._in_team = True
            self._panel_open = False
            self._open_on_action = open_on_action
            self._dialog_actions = 0
            self.events: list[tuple[Any, ...]] = []
            self.selectable_checked = False

        def box_of_screen(self, x1, y1, x2, y2, **kw):
            return (x1, y1, x2, y2)

        def is_in_team(self) -> bool:
            return self._in_team

        def find_one(self, label, **_kw):
            if label == Labels.close_button:
                return object() if self._panel_open else None
            return None

        def send_interac(self, handle_claim=False):
            self.events.append(("send_interac", handle_claim))
            self._in_team = False

        def operate(self, fn, block=True, **_kw):
            return fn()

        def operate_click(self, x, y=-1, **_kw):
            self.events.append(("operate_click", x, y))
            self._dialog_actions += 1
            if self._dialog_actions >= self._open_on_action:
                self._panel_open = True

        def send_key(self, key, **kw):
            self.events.append(("send_key", key))
            self._dialog_actions += 1
            if self._dialog_actions >= self._open_on_action:
                self._panel_open = True

        def send_key_down(self, key):
            self.events.append(("key_down", key))

        def send_key_up(self, key):
            self.events.append(("key_up", key))

        def click(self, x, y=-1, move=True, **_kw):
            self.events.append(("click", x, y, move))
            self._dialog_actions += 1
            if self._dialog_actions >= self._open_on_action:
                self._panel_open = True

        def sleep(self, sec: float):
            self.clock.t += sec

        def _find_selectable_target(self):
            self.selectable_checked = True
            return [object()]

        def wait_until(self, cond, pre_action=None, time_out=20, raise_if_not_found=True, **_kw):
            for _ in range(20):
                if cond():
                    return True
                if callable(pre_action):
                    pre_action()
                if cond():
                    return True
                self.clock.t += 1.0
            if raise_if_not_found:
                from ok import WaitFailedException

                raise WaitFailedException()
            return False

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_cinema_dialog_guard"] is True

        # Escalates through: send_interac -> 2x operate_click -> send_key('f') -> lalt+click
        t_lalt = FakeCinemaTask(open_on_action=4)
        CinemaDateTask._open_date_invite(t_lalt)
        assert t_lalt.selectable_checked is True
        assert t_lalt.events == [
            ("send_interac", False),
            ("operate_click", 0.715, 0.543),
            ("operate_click", 0.715, 0.543),
            ("send_key", "f"),
            ("key_down", "lalt"),
            ("click", 0.715, 0.543, True),
            ("key_up", "lalt"),
        ]

        # Stops immediately if send_key('f') (attempt 3) opens the invite panel
        t_f = FakeCinemaTask(open_on_action=3)
        CinemaDateTask._open_date_invite(t_f)
        assert t_f.selectable_checked is True
        assert t_f.events == [
            ("send_interac", False),
            ("operate_click", 0.715, 0.543),
            ("operate_click", 0.715, 0.543),
            ("send_key", "f"),
        ]
    finally:
        uninstall_hooks()

    assert CinemaDateTask._open_date_invite is orig_method


def test_cinema_open_date_invite_exits_dialog_on_timeout():
    """Hook #13 exits NPC dialog via '离开' on WaitFailedException, but skips cleanup on TaskDisabledException."""
    import pytest
    from ok import TaskDisabledException, WaitFailedException
    from src.Labels import Labels
    from src.tasks.daily.CinemaDateTask import CinemaDateTask

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeBox:
        def __init__(self, name: str, y: int) -> None:
            self.name = name
            self.y = y

    class TimeoutCinemaTask:
        def __init__(self, exc_cls) -> None:
            self._exc_cls = exc_cls
            self._in_team = False
            self._in_dialog = True
            self.events: list[tuple[Any, ...]] = []

        def box_of_screen(self, x1, y1, x2, y2, **kw):
            return (x1, y1, x2, y2)

        def is_in_team(self) -> bool:
            return self._in_team

        def find_one(self, label, **_kw):
            if label == Labels.close_button:
                return None
            if label in (Labels.dialog_history, Labels.auto_play):
                return object() if self._in_dialog else None
            return None

        def ocr(self, box=None, match=None, **_kw):
            if match is not None and match.search("离开"):
                return [FakeBox("离开", 811)]
            return []

        def operate(self, fn, block=True, **_kw):
            return fn()

        def send_key_down(self, key):
            self.events.append(("key_down", key))

        def send_key_up(self, key):
            self.events.append(("key_up", key))

        def click(self, target, move=True, **_kw):
            self.events.append(("click", getattr(target, "name", target), move))
            self._in_dialog = False
            self._in_team = True

        def sleep(self, _sec: float):
            pass

        def next_frame(self):
            pass

        def wait_until(self, _cond, **_kw):
            raise self._exc_cls()

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_cinema_dialog_guard"] is True

        t_timeout = TimeoutCinemaTask(WaitFailedException)
        with pytest.raises(WaitFailedException):
            CinemaDateTask._open_date_invite(t_timeout)
        assert t_timeout.events == [
            ("key_down", "lalt"),
            ("click", "离开", True),
            ("key_up", "lalt"),
        ]

        t_disabled = TimeoutCinemaTask(TaskDisabledException)
        with pytest.raises(TaskDisabledException):
            CinemaDateTask._open_date_invite(t_disabled)
        assert t_disabled.events == []
    finally:
        uninstall_hooks()


def test_is_main_npc_dialog_escape_gates_modes_and_restore():
    """Hook #14: BaseNTETask.is_main(esc=True) escapes stuck NPC dialogs via '离开' / bottom option / space,
    stays passive when esc=False or not in dialog, resets on recovery, and restores cleanly."""
    from plugins.headless_cloud import hooks as hooks_mod
    from src.Labels import Labels
    from src.tasks.BaseNTETask import BaseNTETask

    orig_method = BaseNTETask.is_main

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeClock:
        def __init__(self) -> None:
            self.t = 0.0

        def now(self) -> float:
            return self.t

    class FakeBox:
        def __init__(self, name: str, y: int) -> None:
            self.name = name
            self.y = y

    class FakeDialogIcon:
        def to_box(self):
            return (0.84, 0.04, 0.97, 0.08)

    class FakeTask:
        def __init__(self) -> None:
            self.clock = FakeClock()
            self.pos = type("Pos", (), {"screen": type("Scr", (), {"dialog_icon": FakeDialogIcon()})()})()
            self.scene = type("Scene", (), {"set_logged_in": lambda _s: None})()
            self.in_team_flag = False
            self.in_dialog_flag = True
            self.ocr_leave_boxes: list[FakeBox] = [FakeBox("离开", 811)]
            self.option_icon_boxes: list[FakeBox] = []
            self.dialog_click_visible = False
            self.events: list[tuple[Any, ...]] = []

        def in_team_and_world(self):
            return self.in_team_flag

        def is_in_team(self):
            return self.in_team_flag

        def find_exit(self):
            return False

        def handle_monthly_card(self, log=False):
            return False

        def check_login(self):
            return False

        def box_of_screen(self, x1, y1, x2, y2, **kw):
            return (x1, y1, x2, y2)

        def find_one(self, label, **_kw):
            if label == Labels.dialog_history:
                return object() if self.in_dialog_flag else None
            if label == Labels.auto_play:
                return None
            if label == Labels.dialog_click:
                return object() if self.dialog_click_visible else None
            return None

        def find_feature(self, label, **_kw):
            if label == Labels.dialog_history:
                return list(self.option_icon_boxes)
            return []

        def ocr(self, box=None, match=None, **_kw):
            return list(self.ocr_leave_boxes)

        def operate(self, fn, block=True, **_kw):
            return fn()

        def send_key(self, key, **kw):
            self.events.append(("send_key", key))

        def send_key_down(self, key):
            self.events.append(("key_down", key))

        def send_key_up(self, key):
            self.events.append(("key_up", key))

        def click(self, target, move=True, **_kw):
            self.events.append(("click", getattr(target, "name", target), move))

        def operate_click(self, target, **_kw):
            self.events.append(("operate_click", getattr(target, "name", target)))

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_main_dialog_escape"] is True

        # 1. esc=False stays completely passive even after >= 4s in dialog
        t_no_esc = FakeTask()
        BaseNTETask.is_main(t_no_esc, esc=False, in_world=False)
        t_no_esc.clock.t = 5.0
        BaseNTETask.is_main(t_no_esc, esc=False, in_world=False)
        assert t_no_esc.events == []

        # 2. Not in dialog stays passive (only orig_is_main's esc)
        t_no_dlg = FakeTask()
        t_no_dlg.in_dialog_flag = False
        BaseNTETask.is_main(t_no_dlg, esc=True, in_world=False)
        t_no_dlg.clock.t = 5.0
        BaseNTETask.is_main(t_no_dlg, esc=True, in_world=False)
        assert all(ev == ("send_key", "esc") for ev in t_no_dlg.events)

        # 3. Stuck in dialog >= 4s: step 1 uses lalt+click on '离开', throttled < 2.5s,
        #    step 2 alternates to plain operate_click on '离开', and recovery resets state.
        t_ocr = FakeTask()
        BaseNTETask.is_main(t_ocr, esc=True, in_world=False)  # t=0.0 -> sets stuck_since=0.0
        t_ocr.clock.t = 3.5
        BaseNTETask.is_main(t_ocr, esc=True, in_world=False)  # < 4.0s -> no escape yet
        assert [ev for ev in t_ocr.events if ev != ("send_key", "esc")] == []

        t_ocr.clock.t = hooks_mod.HEADLESS_DIALOG_ESCAPE_DELAY_SEC
        BaseNTETask.is_main(t_ocr, esc=True, in_world=False)  # t=4.0s -> step 1: lalt+click
        assert [ev for ev in t_ocr.events if ev != ("send_key", "esc")] == [
            ("key_down", "lalt"),
            ("click", "离开", True),
            ("key_up", "lalt"),
        ]

        t_ocr.clock.t = 5.0  # < 2.5s cooldown -> throttled
        BaseNTETask.is_main(t_ocr, esc=True, in_world=False)
        assert [ev for ev in t_ocr.events if ev != ("send_key", "esc")] == [
            ("key_down", "lalt"),
            ("click", "离开", True),
            ("key_up", "lalt"),
        ]

        t_ocr.clock.t = 6.6  # >= 2.5s cooldown -> step 2: plain operate_click
        BaseNTETask.is_main(t_ocr, esc=True, in_world=False)
        assert [ev for ev in t_ocr.events if ev != ("send_key", "esc")] == [
            ("key_down", "lalt"),
            ("click", "离开", True),
            ("key_up", "lalt"),
            ("operate_click", "离开"),
        ]

        # Recovery resets state cleanly
        t_ocr.in_team_flag = True
        assert BaseNTETask.is_main(t_ocr, esc=True, in_world=False) is True
        assert t_ocr._headless_dialog_stuck_since is None
        assert t_ocr._headless_dialog_escape_step == 0

        # 4. Fallback to bottommost option icon when OCR returns empty
        t_opt = FakeTask()
        t_opt.ocr_leave_boxes = []
        t_opt.option_icon_boxes = [FakeBox("opt_mid", 660), FakeBox("opt_bot", 811), FakeBox("opt_top", 584)]
        BaseNTETask.is_main(t_opt, esc=True, in_world=False)
        t_opt.clock.t = 4.5
        BaseNTETask.is_main(t_opt, esc=True, in_world=False)
        assert [ev for ev in t_opt.events if ev != ("send_key", "esc")] == [
            ("key_down", "lalt"),
            ("click", "opt_bot", True),
            ("key_up", "lalt"),
        ]

        # 5. Fallback to Space advance when no options exist and dialog_click is visible
        t_space = FakeTask()
        t_space.ocr_leave_boxes = []
        t_space.option_icon_boxes = []
        t_space.dialog_click_visible = True
        BaseNTETask.is_main(t_space, esc=True, in_world=False)
        t_space.clock.t = 4.5
        BaseNTETask.is_main(t_space, esc=True, in_world=False)
        assert [ev for ev in t_space.events if ev != ("send_key", "esc")] == [
            ("send_key", "space"),
        ]
    finally:
        uninstall_hooks()

    assert BaseNTETask.is_main is orig_method


def test_webrtc_tap_shared_worker_zero_cdp_flood_and_low_input_latency():
    """Live headless Chromium verification of WEBRTC_COLOR_AWARE_TAP_JS:
    - Tier 1 SharedWorker WebSocket streams 1920x1080 frames at 12 FPS via real WebRtcFrameReceiver
      with ZERO CDP Network.webSocketFrameSent events, ZERO Playwright ws framesent events,
      and sub-200ms concurrent page.keyboard.down/up latency.
    - Tier 2 direct-ws fallback still delivers frames when SharedWorker is unavailable."""
    import asyncio
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path
    import threading
    import time

    from ok.device.capture_methods.browser_webrtc import WebRtcFrameReceiver
    from playwright.async_api import async_playwright
    from plugins.headless_cloud.headless_browser import (
        WEBRTC_COLOR_AWARE_TAP_JS,
        WEBRTC_STATUS_FRAME,
        parse_webrtc_message,
    )

    html = (
        "<!doctype html><html><body style='margin:0;background:#000'>"
        "<canvas id='c' width='1920' height='1080' style='display:none'></canvas>"
        "<video id='v' width='1920' height='1080' autoplay muted playsinline></video>"
        "<script>"
        "const c = document.getElementById('c');"
        "const ctx = c.getContext('2d');"
        "let tick = 0;"
        "function draw() {"
        "  tick++;"
        "  ctx.fillStyle = (tick % 2 === 0) ? '#224488' : '#336699';"
        "  ctx.fillRect(0, 0, 1920, 1080);"
        "  ctx.fillStyle = '#ffffff';"
        "  ctx.fillRect((tick * 17) % 1800, 100, 120, 120);"
        "}"
        "draw();"
        "setInterval(draw, 33);"
        "const v = document.getElementById('v');"
        "v.srcObject = c.captureStream(30);"
        "v.play().catch(() => {});"
        "</script></body></html>"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, _fmt, *_args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    chromium_path = "/usr/local/bin/chromium-container"
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"],
    }
    if Path(chromium_path).exists():
        launch_kwargs["executable_path"] = chromium_path

    async def _run() -> dict[str, Any]:
        receiver_sw = WebRtcFrameReceiver()
        receiver_direct = WebRtcFrameReceiver()
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(**launch_kwargs)
                try:
                    context = await browser.new_context(viewport={"width": 1920, "height": 1080})
                    page = await context.new_page()

                    cdp = await context.new_cdp_session(page)
                    await cdp.send("Network.enable")
                    cdp_ws_sent: list[int] = []
                    pw_ws_sent: list[int] = []

                    def _on_cdp_ws(ev: dict[str, Any]) -> None:
                        payload = (ev.get("response") or {}).get("payloadData") or ""
                        cdp_ws_sent.append(len(payload))

                    cdp.on("Network.webSocketFrameSent", _on_cdp_ws)
                    page.on("websocket", lambda ws: ws.on("framesent", lambda payload: pw_ws_sent.append(len(payload))))

                    await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                    await page.wait_for_function(
                        "() => { const v = document.getElementById('v'); return !!(v && v.videoWidth === 1920 && v.videoHeight === 1080); }",
                        timeout=10000,
                    )
                    # Let a couple of VideoFrames arrive into the track before tapping.
                    await asyncio.sleep(0.15)

                    res_sw = await page.evaluate(WEBRTC_COLOR_AWARE_TAP_JS, {"wsUrl": receiver_sw.url})
                    assert res_sw["status"] == "ok", f"unexpected tap install result: {res_sw}"
                    assert res_sw["transport"] == "shared-worker", f"expected shared-worker, got {res_sw}"

                    # Wait briefly for reader to capture first VideoFrame, then stream 24 frames at 12 FPS
                    # while concurrently issuing Playwright keyboard down/up inputs.
                    frames_ok = 0
                    payload_bytes: list[int] = []
                    key_latencies_ms: list[float] = []
                    stream_done = asyncio.Event()

                    def _pull_frames() -> None:
                        nonlocal frames_ok
                        deadline = time.monotonic() + 10.0
                        while frames_ok < 24 and time.monotonic() < deadline:
                            t0 = time.monotonic()
                            msg = receiver_sw.request()
                            if msg is None:
                                time.sleep(0.02)
                                continue
                            status, frame, _cr, _er, _cs = parse_webrtc_message(msg)
                            if status == WEBRTC_STATUS_FRAME and frame is not None:
                                assert frame.shape == (1080, 1920, 3)
                                frames_ok += 1
                                payload_bytes.append(len(msg))
                            dt = (1.0 / 12.0) - (time.monotonic() - t0)
                            if dt > 0:
                                time.sleep(dt)

                    pull_task = asyncio.create_task(asyncio.to_thread(_pull_frames))
                    # Issue 8 keyboard down/up cycles across the 12 FPS burst.
                    for _ in range(8):
                        await asyncio.sleep(0.18)
                        kt0 = time.monotonic()
                        await page.keyboard.down("w")
                        await page.keyboard.up("w")
                        key_latencies_ms.append((time.monotonic() - kt0) * 1000.0)
                    await pull_task
                    stream_done.set()

                    # Close Tier-1 tap cleanly before testing Tier-2 fallback.
                    await page.evaluate("() => { if (window.__okWebRtcTap) window.__okWebRtcTap.close(); }")
                    sw_cdp_count = len(cdp_ws_sent)
                    sw_pw_count = len(pw_ws_sent)

                    # Tier 2 fallback: hide SharedWorker and verify direct-ws delivers frames cleanly.
                    await page.evaluate("() => { window.SharedWorker = undefined; }")
                    res_direct = await page.evaluate(WEBRTC_COLOR_AWARE_TAP_JS, {"wsUrl": receiver_direct.url})
                    assert res_direct["status"] == "ok", f"direct-ws fallback failed: {res_direct}"
                    assert res_direct["transport"] == "direct-ws", f"expected direct-ws, got {res_direct}"

                    direct_ok = 0
                    for _ in range(10):
                        msg = await asyncio.to_thread(receiver_direct.request)
                        if msg is None:
                            await asyncio.sleep(0.05)
                            continue
                        status, frame, _cr, _er, _cs = parse_webrtc_message(msg)
                        if status == WEBRTC_STATUS_FRAME and frame is not None:
                            assert frame.shape == (1080, 1920, 3)
                            direct_ok += 1
                            if direct_ok >= 2:
                                break
                        await asyncio.sleep(0.05)

                    await page.evaluate("() => { if (window.__okWebRtcTap) window.__okWebRtcTap.close(); }")
                    return {
                        "frames_ok": frames_ok,
                        "min_payload_bytes": min(payload_bytes) if payload_bytes else 0,
                        "max_key_ms": max(key_latencies_ms) if key_latencies_ms else 9999.0,
                        "sw_cdp_count": sw_cdp_count,
                        "sw_pw_count": sw_pw_count,
                        "direct_ok": direct_ok,
                    }
                finally:
                    await browser.close()
        finally:
            receiver_sw.close()
            receiver_direct.close()

    try:
        stats = asyncio.run(_run())
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert stats["frames_ok"] == 24, f"expected 24 frames, got {stats}"
    assert stats["min_payload_bytes"] >= 1920 * 1080 * 3 // 2, f"unexpected small payload: {stats}"
    assert stats["sw_cdp_count"] == 0, f"SharedWorker leaked CDP Network.webSocketFrameSent events: {stats}"
    assert stats["sw_pw_count"] == 0, f"SharedWorker leaked Playwright ws framesent events: {stats}"
    assert stats["max_key_ms"] < 200.0, f"keyboard latency too high under 12 FPS load: {stats}"
    assert stats["direct_ok"] >= 2, f"direct-ws fallback did not deliver frames: {stats}"


def test_open_map_guard_uses_5s_interval_and_reopens_on_late_close():
    """Hook #12b: BaseNTETask.open_map uses >=5s 'm' interval, applies zoom, reopens once if
    map_zoom_in vanishes right after zoom, and restores cleanly on uninstall_hooks()."""
    from plugins.headless_cloud import hooks as hooks_mod
    from src.Labels import Labels
    from src.tasks.BaseNTETask import BaseNTETask

    orig_method = BaseNTETask.open_map

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeMapTask:
        def __init__(self) -> None:
            self.key_calls: list[tuple[str, float]] = []
            self.clicks: list[tuple[float, float]] = []
            self.wait_calls: list[dict[str, Any]] = []
            self.find_seq = [False, True, False, True]  # wait_open1 (F,T), post-zoom check (F -> reopen!), wait_open2 (T)

        def find_one(self, label, **_kw):
            assert label == Labels.map_zoom_in
            if self.find_seq:
                return object() if self.find_seq.pop(0) else None
            return object()

        def send_key(self, key, interval=0, **_kw):
            self.key_calls.append((key, float(interval)))

        def wait_until(self, cond, pre_action=None, **kw):
            self.wait_calls.append(dict(kw))
            for _ in range(5):
                if pre_action is not None:
                    pre_action()
                if cond():
                    return True
            raise AssertionError("wait_until never satisfied")

        def operate_click(self, x, y):
            self.clicks.append((x, y))

        def sleep(self, _sec):
            pass

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_open_map_guard"] is True

        t = FakeMapTask()
        BaseNTETask.open_map(t, zoom="low")
        # Both wait_open calls fired; send_key("m") used HEADLESS_OPEN_MAP_KEY_INTERVAL_SEC (5.0s)
        assert len(t.wait_calls) == 2
        assert all(w.get("settle_time") == 0.4 for w in t.wait_calls)
        assert t.key_calls and all(k == "m" and iv == hooks_mod.HEADLESS_OPEN_MAP_KEY_INTERVAL_SEC for k, iv in t.key_calls)
        assert t.clicks == [(0.050, 0.590), (0.050, 0.590)]
    finally:
        uninstall_hooks()

    assert BaseNTETask.open_map is orig_method


def test_is_main_exit_anomaly_modal_escape_and_restore():
    """Hook #14 extension: BaseNTETask.is_main confirms '是否退出异象空间?' modal immediately when
    check_exit=True, after >=4s when check_exit=False, stays passive when esc=False, and restores."""
    from plugins.headless_cloud import hooks as hooks_mod
    from src.tasks.BaseNTETask import BaseNTETask

    orig_method = BaseNTETask.is_main

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeClock:
        def __init__(self) -> None:
            self.t = 0.0

        def now(self) -> float:
            return self.t

    class FakeBox:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeDialogIcon:
        def to_box(self):
            return (0.84, 0.04, 0.97, 0.08)

    class FakeModalTask:
        def __init__(self, *, has_confirm_btn: bool = False, has_confirm_ocr: bool = True) -> None:
            self.clock = FakeClock()
            self.pos = type("Pos", (), {"screen": type("Scr", (), {"dialog_icon": FakeDialogIcon()})()})()
            self.scene = type("Scene", (), {"set_logged_in": lambda _s: None})()
            self.in_team_flag = False
            self.has_confirm_btn = has_confirm_btn
            self.has_confirm_ocr = has_confirm_ocr
            self.events: list[tuple[Any, ...]] = []

        def in_team_and_world(self):
            return self.in_team_flag

        def is_in_team(self):
            return self.in_team_flag

        def find_exit(self):
            return False

        def handle_monthly_card(self, log=False):
            return False

        def check_login(self):
            return False

        def box_of_screen(self, x1, y1, x2, y2, **kw):
            return (x1, y1, x2, y2, kw.get("name"))

        def find_one(self, _label, **_kw):
            return None

        def find_confirm(self, box=None, **_kw):
            return FakeBox("confirm_btn") if self.has_confirm_btn else None

        def ocr(self, box=None, match=None, **_kw):
            name = box[4] if isinstance(box, tuple) and len(box) > 4 else ""
            if name == "headless_exit_anomaly_modal":
                return [FakeBox("是否退出异象空间?")]
            if name == "headless_exit_confirm_ocr":
                return [FakeBox("确认")] if self.has_confirm_ocr else []
            return []

        def send_key(self, key, **_kw):
            self.events.append(("send_key", key))

        def operate_click(self, target, y=-1):
            if y != -1:
                self.events.append(("operate_click_xy", round(float(target), 3), round(float(y), 3)))
            else:
                self.events.append(("operate_click", getattr(target, "name", target)))

        def sleep(self, _sec):
            pass

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_main_dialog_escape"] is True

        # 1. check_exit=True confirms immediately without waiting 4s (via OCR when find_confirm is None)
        t_imm = FakeModalTask(has_confirm_btn=False, has_confirm_ocr=True)
        BaseNTETask.is_main(t_imm, esc=True, in_world=False, check_exit=True)
        assert ("operate_click", "确认") in t_imm.events

        # 2. check_exit=False waits >=4.0s, then falls back to fixed (0.603, 0.659) if btn+OCR both miss
        t_delay = FakeModalTask(has_confirm_btn=False, has_confirm_ocr=False)
        BaseNTETask.is_main(t_delay, esc=True, in_world=False, check_exit=False)
        t_delay.clock.t = 3.0
        BaseNTETask.is_main(t_delay, esc=True, in_world=False, check_exit=False)
        assert not any(ev[0].startswith("operate_click") for ev in t_delay.events)
        t_delay.clock.t = hooks_mod.HEADLESS_DIALOG_ESCAPE_DELAY_SEC + 0.2
        BaseNTETask.is_main(t_delay, esc=True, in_world=False, check_exit=False)
        assert ("operate_click_xy", 0.603, 0.659) in t_delay.events

        # 3. esc=False stays completely passive
        t_passive = FakeModalTask(has_confirm_btn=True)
        BaseNTETask.is_main(t_passive, esc=False, in_world=False, check_exit=True)
        assert t_passive.events == []
    finally:
        uninstall_hooks()

    assert BaseNTETask.is_main is orig_method


def test_exit_anomaly_guard_precheck_ocr_fallback_min_cycles_and_restore():
    """Hook #15: BaseNTETask.exit_anomaly skips ESC when modal is already open, uses 3s confirm
    timeout + OCR fallback, guarantees >=2 full cycles even if clock passes 35s on cycle 1,
    and restores cleanly on uninstall_hooks()."""
    from plugins.headless_cloud import hooks as hooks_mod
    from src.tasks.BaseNTETask import BaseNTETask

    orig_method = BaseNTETask.exit_anomaly

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeClock:
        def __init__(self) -> None:
            self.t = 0.0

        def now(self) -> float:
            return self.t

    class FakeBox:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeExitTask:
        def __init__(self, *, modal_open_initially: bool = True, clock_jump_on_cycle1: bool = False) -> None:
            self.clock = FakeClock()
            self.modal_open = modal_open_initially
            self.clock_jump_on_cycle1 = clock_jump_on_cycle1
            self.exited = False
            self.esc_count = 0
            self.wait_confirm_timeouts: list[float] = []
            self.clicked_targets: list[str] = []

        def is_in_team(self):
            return self.exited

        def find_exit(self):
            return not self.exited

        def wait_until(self, cond, **_kw):
            return bool(cond())

        def box_of_screen(self, x1, y1, x2, y2, **kw):
            return (x1, y1, x2, y2, kw.get("name"))

        def find_confirm(self, box=None, **_kw):
            return None

        def ocr(self, box=None, match=None, **_kw):
            if not self.modal_open:
                return []
            name = box[4] if isinstance(box, tuple) and len(box) > 4 else ""
            if name == "headless_exit_anomaly_modal":
                return [FakeBox("确认退出")]
            if name == "headless_exit_confirm_ocr":
                return [FakeBox("确认")]
            return []

        def send_key(self, key, **_kw):
            if key == "esc":
                self.esc_count += 1
                self.modal_open = True
                if self.clock_jump_on_cycle1 and self.esc_count == 1:
                    # Simulate an extreme stall jumping past the 35s deadline during cycle 1.
                    self.clock.t += 40.0

        def wait_click_confirm(self, range=None, raise_if_not_found=False, time_out=1, **_kw):
            self.wait_confirm_timeouts.append(float(time_out))
            # Force OCR fallback path
            return False

        def operate_click(self, target, y=-1):
            self.clicked_targets.append(getattr(target, "name", f"{target},{y}"))
            self.modal_open = False
            self.exited = True

        def sleep(self, _sec):
            pass

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_exit_anomaly_guard"] is True

        # 1. Modal already open: skips ESC, tries 3s wait_click_confirm, falls back to OCR click -> exits on cycle 2
        t1 = FakeExitTask(modal_open_initially=True)
        assert BaseNTETask.exit_anomaly(t1) is True
        assert t1.esc_count == 0
        assert t1.wait_confirm_timeouts == [hooks_mod.HEADLESS_EXIT_ANOMALY_CONFIRM_TIMEOUT_SEC]
        assert t1.clicked_targets == ["确认"]

        # 2. Slow ESC jumps clock past 35s on cycle 1: still executes cycle 2 and confirms exit
        t2 = FakeExitTask(modal_open_initially=False, clock_jump_on_cycle1=True)
        assert BaseNTETask.exit_anomaly(t2) is True
        assert t2.esc_count == 1
        assert t2.clicked_targets == ["确认"]
    finally:
        uninstall_hooks()

    assert BaseNTETask.exit_anomaly is orig_method


def test_furniture_click_aligns_non_row1_and_restores():
    """Hook #16a: FurnitureTask.click_furniture aligns right-panel (0.938, y1/y2) click to matched
    box_right row center when non-row-1, preserves (0.283/0.303) for row 1, and restores cleanly."""
    from src.tasks.daily.FurnitureTask import FurnitureTask

    orig_click = FurnitureTask.click_furniture

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeBox:
        def __init__(self, y: int, height: int) -> None:
            self.y = y
            self.height = height

    class FakeFurnitureTask:
        def __init__(self, right_y: int, right_h: int = 80) -> None:
            self.height = 1080
            self.right_box = FakeBox(right_y, right_h)
            self.clicks: list[tuple[float, float]] = []

        def operate(self, fn, block=True):
            return fn()

        def scroll(self, _x, _y, _count):
            pass

        def box_of_screen(self, x1, y1, x2, y2, **_kw):
            return (x1, y1, x2, y2)

        def find_sift_feature(self, _furniture, box=None, **_kw):
            if box == (0.738, 0.236, 0.805, 0.959):
                return self.right_box
            return FakeBox(300, 80)

        def wait_until(self, cond, **_kw):
            assert cond()
            return True

        def retry_on_action(self, action, **_kw):
            assert action()
            return True

        def operate_click(self, _target):
            pass

        def click(self, x, y, move=True):
            self.clicks.append((round(float(x), 3), round(float(y), 3)))

        def sleep(self, _sec):
            pass

        def after_claim_action(self, _furniture):
            return True

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_furniture_mammon_guard"] is True

        # Row 1: center y = (276 + 40)/1080 = 0.293 -> stays at exact upstream (0.283, 0.303)
        t_row1 = FakeFurnitureTask(right_y=276, right_h=80)
        assert FurnitureTask.click_furniture(t_row1, "mammon") is True
        assert t_row1.clicks == [(0.938, 0.283), (0.938, 0.303)]

        # Row 3: center y = (540 + 40)/1080 = 0.537 -> aligned to (0.527, 0.547)
        t_row3 = FakeFurnitureTask(right_y=540, right_h=80)
        assert FurnitureTask.click_furniture(t_row3, "mammon") is True
        assert len(t_row3.clicks) == 2
        assert t_row3.clicks[0][0] == 0.938 and abs(t_row3.clicks[0][1] - 0.527) < 0.005
        assert t_row3.clicks[1][0] == 0.938 and abs(t_row3.clicks[1][1] - 0.547) < 0.005
    finally:
        uninstall_hooks()

    assert FurnitureTask.click_furniture is orig_click


def test_furniture_claim_mammon_pulse_walk_diag_and_restore(tmp_path):
    """Hook #16b: FurnitureTask.claim_mammon handles _MammonRecordFound, emits mammon_entry_miss
    diagnostic on entry confirm timeout, uses bounded pulse-walk + interact-wait post-combat,
    and restores cleanly on uninstall_hooks()."""
    import numpy as np
    from src.tasks.daily.FurnitureTask import FurnitureTask

    orig_claim = FurnitureTask.claim_mammon

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeOcrBox:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeMammonTask:
        def __init__(self, *, record_num: int = 0, entry_found: bool = True, reward_ready: bool = True) -> None:
            self.record_num = record_num
            self.entry_found = entry_found
            self.reward_ready = reward_ready
            self.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            self.width = 1920
            self.height = 1080
            self.interac_visible = False
            self.confirm_visible = False
            self.events: list[str] = []

        def ocr(self, *args, **kwargs):
            if kwargs.get("name") == "mammon_record":
                return [FakeOcrBox(str(self.record_num))]
            return [FakeOcrBox("可前往"), FakeOcrBox("钱多多")]

        def parse_ocr_number(self, boxes):
            return int(boxes[0].name) if boxes else 0

        def box_of_screen(self, x1, y1, x2, y2, **kw):
            return (x1, y1, x2, y2, kw.get("name"))

        def wait_click_confirm(self, range=None, time_out=10, raise_if_not_found=False, on_found=None, **_kw):
            if on_found is not None and self.entry_found:
                on_found()
            if range == (0.628, 0.712, 0.682, 0.815):
                return self.entry_found
            self.events.append("reward_confirm_clicked")
            return self.reward_ready

        def walk_until_combat(self, run=True):
            self.events.append("walk_until_combat")
            return True

        def combat_once(self):
            self.events.append("combat_once")

        def rotate_and_find_treasure(self):
            self.events.append("rotate_and_find_treasure")

        def find_confirm(self, box=None, **_kw):
            return object() if self.confirm_visible else None

        def find_exit(self):
            return True

        def _calc_walk_direction(self, _target, _last_dir, _y_off, _x_thr, _centered):
            return "w", True

        def find_treasure(self):
            return type("TreasureBox", (), {"x": 960, "y": 400})()

        def find_interac(self):
            return object() if self.interac_visible else None

        def walk_to_treasure(self):
            self.events.append("fallback_walk")

        def send_key(self, key, **_kw):
            self.events.append(f"send_key:{key}")
            if key == "f":
                self.confirm_visible = True

        def send_key_down(self, key):
            self.events.append(f"down:{key}")
            self.interac_visible = True

        def send_key_up(self, key):
            self.events.append(f"up:{key}")

        def sleep(self, _sec):
            pass

        def next_frame(self):
            pass

        def wait_until(self, cond, pre_action=None, **_kw):
            for _ in range(3):
                if pre_action is not None:
                    pre_action()
                res = cond()
                if res:
                    return res
            return None

        def retry_on_action(self, action, **_kw):
            return action()

        def exit_anomaly(self):
            self.events.append("exit_anomaly")

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap(), logs_dir=tmp_path)
        assert installed["nte_furniture_mammon_guard"] is True

        # 1. Existing record -> returns True early via _MammonRecordFound
        t_rec = FakeMammonTask(record_num=5, entry_found=True)
        assert FurnitureTask.claim_mammon(t_rec) is True
        assert t_rec.events == []

        # 2. Entry confirm miss -> emits mammon_entry_miss diagnostic screenshot and returns False
        t_miss = FakeMammonTask(record_num=0, entry_found=False)
        assert FurnitureTask.claim_mammon(t_miss) is False
        shots = list((tmp_path / "screenshots").glob("mammon_entry_miss_*.jpg"))
        assert len(shots) == 1

        # 3. Full post-combat flow -> pulse-walk hits interac -> sends 'f' -> clicks reward confirm -> True
        t_ok = FakeMammonTask(record_num=0, entry_found=True, reward_ready=True)
        assert FurnitureTask.claim_mammon(t_ok) is True
        assert "walk_until_combat" in t_ok.events
        assert "combat_once" in t_ok.events
        assert "send_key:f" in t_ok.events
        assert "reward_confirm_clicked" in t_ok.events
        assert "exit_anomaly" not in t_ok.events
    finally:
        uninstall_hooks()

    assert FurnitureTask.claim_mammon is orig_claim


def test_find_exit_cloud_fallback_and_restore():
    """Hook #15a: BaseNTETask.find_exit falls back to 0.50 masked / 0.52 grayscale under cloud compression and restores."""
    from ok import Box
    from src.Labels import Labels
    from src.tasks.BaseNTETask import BaseNTETask

    orig_find_exit = BaseNTETask.find_exit

    class FakeCap:
        def __init__(self, connected: bool = True) -> None:
            self._connected = connected

        def connected(self) -> bool:
            return self._connected

    class FakeExitTask:
        def __init__(self, *, masked_score: float, gray_score: float) -> None:
            self.masked_score = masked_score
            self.gray_score = gray_score
            self.calls: list[tuple[float, bool, bool]] = []

        def box_of_screen(self, x1, y1, x2, y2):
            return Box(int(x1 * 1920), int(y1 * 1080), int((x2 - x1) * 1920), int((y2 - y1) * 1080))

        def find_best_match_in_box(self, box, to_find, threshold=0.7, mask_function=None, use_gray_scale=False):
            self.calls.append((float(threshold), mask_function is not None, bool(use_gray_scale)))
            assert to_find == [Labels.exit_1, Labels.exit_2]
            score = self.gray_score if use_gray_scale else self.masked_score
            if score >= threshold:
                return Box(20, 16, 41, 47, score, "exit_1")
            return None

    cap = FakeCap(connected=True)
    try:
        installed = install_hooks(capture_getter=lambda: cap)
        assert installed["nte_exit_anomaly_guard"] is True

        # 1. Chroma-bled in-domain frame (like 2026-12-23 10:23:11 score=0.611): misses 0.70, hits 0.50 masked fallback
        t_bleed = FakeExitTask(masked_score=0.611, gray_score=0.631)
        matched = BaseNTETask.find_exit(t_bleed)
        assert matched is not None and abs(matched.confidence - 0.611) < 1e-6
        assert len(t_bleed.calls) == 2

        # 2. Masked below 0.50 but grayscale >= 0.52 -> hits grayscale fallback
        t_gray = FakeExitTask(masked_score=0.45, gray_score=0.58)
        matched_g = BaseNTETask.find_exit(t_gray)
        assert matched_g is not None and abs(matched_g.confidence - 0.58) < 1e-6
        assert len(t_gray.calls) == 3

        # 3. Overworld frame (<=0.27) -> returns None
        t_world = FakeExitTask(masked_score=0.253, gray_score=0.274)
        assert BaseNTETask.find_exit(t_world) is None

        # 4. Disconnected capture -> no cloud fallback invoked
        cap._connected = False
        t_off = FakeExitTask(masked_score=0.611, gray_score=0.631)
        assert BaseNTETask.find_exit(t_off) is None
        assert len(t_off.calls) == 1
    finally:
        uninstall_hooks()

    assert BaseNTETask.find_exit is orig_find_exit


def test_domain_exit_guard_never_aborts_with_treasure_or_transient_glitch():
    """_is_domain_exited refuses to abort when find_treasure/find_interac is visible or on a 1-frame find_exit glitch."""
    from ok import Box
    from plugins.headless_cloud import hooks as hooks_mod

    # 1. Even if find_exit() returns None (e.g. H.264 smearing), visible treasure chest proves still in domain!
    class TreasureVisibleTask:
        def is_in_team(self):
            return True

        def find_exit(self):
            return None

        def find_treasure(self):
            return Box(900, 500, 40, 40, 0.9, "treasure")

        def find_interac(self):
            return []

        def sleep(self, _sec):
            pass

        def next_frame(self):
            pass

    assert hooks_mod._is_domain_exited(TreasureVisibleTask(), confirm_frame=True) is False

    # 2. Single-frame find_exit=None glitch recovers on next_frame() during pulse-walk -> walk reaches interac!
    class TransientGlitchWalkTask:
        def __init__(self) -> None:
            self.frame_idx = 0
            self.exit_states = [False, True, True, True]
            self.interac_at = 2
            self.height = 1080
            self.events: list[str] = []

        def is_in_team(self):
            return True

        def find_exit(self):
            idx = min(self.frame_idx, len(self.exit_states) - 1)
            return Box(20, 16, 41, 47, 0.8, "exit_1") if self.exit_states[idx] else None

        def find_treasure(self):
            return None if self.frame_idx == 0 else Box(960, 500, 40, 40, 0.9, "treasure")

        def find_interac(self):
            return [Box(1100, 600, 40, 40, 0.9, "interactable")] if self.frame_idx >= self.interac_at else []

        def _calc_walk_direction(self, _target, _last_dir, _y_off, _x_thr, _centered):
            return "w", True

        def send_key_down(self, key):
            self.events.append(f"down:{key}")

        def send_key_up(self, key):
            self.events.append(f"up:{key}")

        def sleep(self, _sec):
            pass

        def next_frame(self):
            self.frame_idx += 1

    wt = TransientGlitchWalkTask()
    walk_info = hooks_mod._headless_pulse_walk_to_target(
        wt,
        find_function=wt.find_treasure,
        end_condition=wt.find_interac,
        time_out=5.0,
        check_domain_exit=True,
    )
    assert walk_info["exited_domain"] is False
    assert walk_info["reached"] is True


def test_furniture_open_claim_page_confirms_panel_and_reopens_on_switch_page():
    """Hook #16a: FurnitureTask.open_claim_page settles panel open and reopens panel if in_team=True in switch_page."""
    from src.tasks.daily.FurnitureTask import FurnitureTask

    orig_open_claim_page = FurnitureTask.open_claim_page

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeFurnitureOpenTask:
        def __init__(self) -> None:
            self.panel_open = False
            self.on_claim_tab = False
            self.open_clicks = 0
            self.switch_clicks = 0
            self.events: list[str] = []

        def send_key_down(self, key):
            self.events.append(f"down:{key}")

        def send_key_up(self, key):
            self.events.append(f"up:{key}")

        def sleep(self, _sec):
            pass

        def box_of_screen(self, x1, y1, x2, y2):
            return (x1, y1, x2, y2)

        def is_in_team(self):
            return not self.panel_open

        def operate_click(self, x, y):
            if abs(x - 0.465) < 1e-3 and abs(y - 0.056) < 1e-3:
                self.open_clicks += 1
                # First lalt+click misses (simulating 2026-12-23 10:26:03), second succeeds!
                if self.open_clicks >= 2:
                    self.panel_open = True
            elif abs(x - 0.924) < 1e-3 and abs(y - 0.174) < 1e-3:
                self.switch_clicks += 1
                if self.panel_open:
                    self.on_claim_tab = True

        def find_confirm(self, box=None):
            return "confirm_btn" if (self.panel_open and self.on_claim_tab) else None

        def wait_until(self, cond, **_kw):
            # Simulate a transient 1-frame False on open_clicks==1 only if settle_time isn't respected;
            # here open_clicks==1 fails wait_until, then open_clicks==2 succeeds, then panel unexpectedly closes once!
            res = cond()
            return res

        def retry_on_action(self, action, attempt=3, raise_if_failed=False):
            for _ in range(attempt + 1):
                res = action()
                if res:
                    return res
            if raise_if_failed:
                raise RuntimeError("retry exhausted")
            return None

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_furniture_mammon_guard"] is True

        # Case 1: First open_panel misses (in_team stays True), second opens panel, switch_page succeeds.
        t1 = FakeFurnitureOpenTask()
        assert FurnitureTask.open_claim_page(t1) == "confirm_btn"
        assert t1.open_clicks == 2
        assert t1.switch_clicks == 1

        # Case 2: Panel appears open after open_panel, then is back in_team=True when switch_page runs -> reopens panel!
        t2 = FakeFurnitureOpenTask()
        t2.open_clicks = 1  # so first open_panel call makes open_clicks=2 -> panel_open=True
        orig_retry = t2.retry_on_action
        call_no = [0]

        def retry_with_transient_close(action, attempt=3, raise_if_failed=False):
            call_no[0] += 1
            if call_no[0] == 2:
                # Right as switch_page begins, simulate panel not actually open (in_team=True)
                t2.panel_open = False
            return orig_retry(action, attempt=attempt, raise_if_failed=raise_if_failed)

        t2.retry_on_action = retry_with_transient_close
        assert FurnitureTask.open_claim_page(t2) == "confirm_btn"
        assert t2.open_clicks == 3
        assert t2.switch_clicks == 1
    finally:
        uninstall_hooks()

    assert FurnitureTask.open_claim_page is orig_open_claim_page


def test_anomaly_and_hunter_config_sync_splits_daily_keys_cleanly(tmp_path: Path):
    """AnomalyTask & AnomalyHunter sync shared+daily keys into DailyRoutineTaskConfigs.json without polluting standalone JSON."""
    from plugins.headless_cloud.task_catalog import TaskCatalog

    repo_root = Path(__file__).resolve().parents[3]
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir(parents=True, exist_ok=True)
    catalog = TaskCatalog(repo_root, configs_dir)

    # 1. AnomalyTask schema exposes Chinese fields + sub_configs on 任务类型 and 循环模式
    anom_detail = catalog.get_task_config_detail("AnomalyTask")
    anom_fields = {f["key"]: f for f in anom_detail["fields"]}
    assert "目标消耗体力" in anom_fields
    assert "任务类型" in anom_fields
    assert anom_fields["任务类型"]["sub_configs"]["异能升级材料"] == ["异能材料序号"]
    assert anom_fields["循环模式"]["sub_configs"]["自定义循环"] == ["循环序列"]

    # 2. Updating AnomalyTask splits standalone vs daily_anomaly cleanly
    catalog.update_task_config(
        "AnomalyTask",
        {
            "目标消耗体力": 160,
            "任务类型": "异能升级材料",
            "异能材料序号": 3,
            "循环模式": "自定义循环",
            "循环序列": ["角色经验", "异能升级材料: 3"],
            "领取奖励次数": 2,
        },
    )
    standalone_anom = json.loads((configs_dir / "AnomalyTask.json").read_text(encoding="utf-8"))
    daily_all = json.loads((configs_dir / "DailyRoutineTaskConfigs.json").read_text(encoding="utf-8"))
    assert standalone_anom["任务类型"] == "异能升级材料"
    assert standalone_anom["异能材料序号"] == 3
    assert standalone_anom["领取奖励次数"] == 2
    # Daily-only keys MUST NOT pollute standalone AnomalyTask.json (would break standalone reward-count mode!)
    for dk in ("目标消耗体力", "循环模式", "循环序列"):
        assert dk not in standalone_anom
    assert daily_all["daily_anomaly"]["目标消耗体力"] == 160
    assert daily_all["daily_anomaly"]["任务类型"] == "异能升级材料"
    assert daily_all["daily_anomaly"]["异能材料序号"] == 3
    assert daily_all["daily_anomaly"]["循环模式"] == "自定义循环"
    assert daily_all["daily_anomaly"]["循环序列"] == ["角色经验", "异能升级材料: 3"]
    assert "领取奖励次数" not in daily_all["daily_anomaly"]

    # 3. AnomalyHunter schema exposes 追猎目标 options from worldboss_item assets & splits daily_anomaly_hunter
    hunter_detail = catalog.get_task_config_detail("AnomalyHunter")
    hunter_fields = {f["key"]: f for f in hunter_detail["fields"]}
    assert len(hunter_fields["追猎目标"]["options"]) >= 5
    chosen_boss = hunter_fields["追猎目标"]["options"][-1]["value"]
    catalog.update_task_config(
        "AnomalyHunter",
        {
            "追猎目标": chosen_boss,
            "目标消耗体力": 200,
            "领取奖励次数": 3,
        },
    )
    standalone_hunter = json.loads((configs_dir / "AnomalyHunter.json").read_text(encoding="utf-8"))
    daily_all = json.loads((configs_dir / "DailyRoutineTaskConfigs.json").read_text(encoding="utf-8"))
    assert standalone_hunter["追猎目标"] == chosen_boss
    assert standalone_hunter["领取奖励次数"] == 3
    assert "目标消耗体力" not in standalone_hunter
    assert daily_all["daily_anomaly_hunter"]["追猎目标"] == chosen_boss
    assert daily_all["daily_anomaly_hunter"]["目标消耗体力"] == 200
    assert "领取奖励次数" not in daily_all["daily_anomaly_hunter"]

    # 4. Reset restores defaults and cleans daily routine entry
    catalog.reset_task_config("AnomalyTask")
    daily_after_reset = json.loads((configs_dir / "DailyRoutineTaskConfigs.json").read_text(encoding="utf-8"))
    assert daily_after_reset["daily_anomaly"]["任务类型"] == "经验与甲硬币"
    assert daily_after_reset["daily_anomaly"]["目标消耗体力"] == 180


def test_cinema_date_cloud_color_fallback_matches_bt601_shifted_green():
    """Hook #13: CinemaDateTask._find_selectable_target falls back to cloud-tolerant green RGB when upstream strict range misses."""
    import numpy as np
    from src.tasks.daily.CinemaDateTask import CinemaDateTask

    uninstall_hooks()
    orig_find = CinemaDateTask._find_selectable_target

    class FakeCap:
        def connected(self) -> bool:
            return True

    # Build synthetic 1920x1080 BGR frame with a green phone button at RGB=(70, 204, 164) inside (0.907..0.947, 0.232..0.907)
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    # BGR for RGB(70, 204, 164) is (164, 204, 70)
    frame[400:460, 1755:1805] = (164, 204, 70)

    class FakeCinemaTask:
        def __init__(self) -> None:
            self.frame = frame

        def box_of_screen(self, x1, y1, x2, y2, hcenter=False):
            from ok.feature.Box import Box

            return Box(int(x1 * 1920), int(y1 * 1080), int((x2 - x1) * 1920), int((y2 - y1) * 1080))

        def find_boxes_by_color(self, *_a, **_kw):
            return []

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_cinema_dialog_guard"] is True
        task = FakeCinemaTask()
        # Simulate upstream returning empty [] on shifted BT.601 green -> hook fallback matches the region!
        matched = CinemaDateTask._find_selectable_target(task)
        assert len(matched) >= 1
    finally:
        uninstall_hooks()

    assert CinemaDateTask._find_selectable_target is orig_find


def test_furniture_mammon_disabled_challenge_button_returns_true(tmp_path: Path):
    """Hook #16: FurnitureTask.claim_mammon returns True when still on 赋能总览 with dimmed/disabled 挑战 button."""
    import numpy as np
    from src.tasks.daily.FurnitureTask import FurnitureTask

    uninstall_hooks()
    orig_claim_mammon = FurnitureTask.claim_mammon

    class FakeCap:
        def connected(self) -> bool:
            return True

    # Dimmed disabled button frame (V=90 < 150) around row y=0.30, x=0.895..0.975
    dim_frame = np.full((1080, 1920, 3), 90, dtype=np.uint8)

    class FakeOcrBox:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeMammonTask:
        def __init__(self, frame: np.ndarray) -> None:
            self.frame = frame
            self.width = 1920
            self.height = 1080
            self._headless_mammon_row_y = 0.30
            self.exited = False

        def box_of_screen(self, x1, y1, x2, y2, **_kw):
            return (x1, y1, x2, y2)

        def wait_click_confirm(self, **_kw):
            return None

        def ocr(self, *_a, **_kw):
            return [FakeOcrBox("赋能总览"), FakeOcrBox("玛门"), FakeOcrBox("挑战")]

        def exit_anomaly(self):
            self.exited = True

    try:
        installed = install_hooks(capture_getter=lambda: FakeCap(), logs_dir=tmp_path)
        assert installed["nte_furniture_mammon_guard"] is True
        # Dimmed button (V=90 < 150) -> treated as already cleared today -> returns True without exiting!
        t_dim = FakeMammonTask(dim_frame)
        assert FurnitureTask.claim_mammon(t_dim) is True
        assert t_dim.exited is False

        # Bright active button (V=230 >= 150) -> NOT disabled -> returns False as normal entry miss
        bright_frame = np.full((1080, 1920, 3), 230, dtype=np.uint8)
        t_bright = FakeMammonTask(bright_frame)
        assert FurnitureTask.claim_mammon(t_bright) is False
    finally:
        uninstall_hooks()

    assert FurnitureTask.claim_mammon is orig_claim_mammon


def test_fountain_wall_climb_guard_detects_and_recovers(monkeypatch: pytest.MonkeyPatch):
    """Hook #17: FountainTask.run_to_fountain detects bottom-right X/SPACE wall-climb prompts and recovers."""
    import numpy as np
    from src.tasks.daily.FountainTask import FountainTask
    import plugins.headless_cloud.hooks as hooks_mod

    orig_run = FountainTask.run_to_fountain

    class FakeCap:
        def connected(self) -> bool:
            return True

    # Build frame with bright white pixels in both bottom-right SPACE and X climb circle regions
    climb_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    # SPACE box: (0.850..0.915, 0.855..0.935), X box: (0.895..0.955, 0.905..0.965)
    climb_frame[940:985, 1660:1720] = (255, 255, 255)
    climb_frame[985:1030, 1740:1805] = (255, 255, 255)

    class FakeOcrBox:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeFountainTask:
        def __init__(self, frame) -> None:
            from types import SimpleNamespace

            self.frame = frame
            self.events: list[str] = []
            self._now = 10.0
            self.clock = SimpleNamespace(now=lambda: self._now)

        def send_key_down(self, key, **_kw):
            self.events.append(f"down:{key}")

        def send_key_up(self, key, **_kw):
            self.events.append(f"up:{key}")

        def send_key(self, key, **_kw):
            self.events.append(f"key:{key}")
            if key == "x":
                # Simulate landing on the ground after dropping off the wall
                self.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)

        def sleep(self, sec):
            self.events.append(f"sleep:{sec:.1f}")
            self._now += float(sec)

        def next_frame(self):
            return self.frame

        def ocr(self, *_a, **_kw):
            return [FakeOcrBox("SPACE"), FakeOcrBox("X")]

        def wait_until(self, cond, post_action=None, time_out=0, **_kw):
            if callable(post_action):
                for _ in range(7):
                    self._now += 1.2
                    post_action()
            return True

    def fake_orig_run(self_task):
        self_task.send_key_down("w")
        try:
            self_task.sleep(3.0)
            self_task.wait_until(lambda: False, time_out=20)
        finally:
            self_task.send_key_up("w")
        return True

    monkeypatch.setattr(FountainTask, "run_to_fountain", fake_orig_run)
    try:
        installed = install_hooks(capture_getter=lambda: FakeCap())
        assert installed["nte_fountain_climb_guard"] is True

        # 1. Wall-climbing detected early during blind sleep(3.0) AND recovers via x -> s -> d -> lshift (NOT 'a'!)
        task = FakeFountainTask(climb_frame.copy())
        assert hooks_mod._is_fountain_wall_climbing(task) is True
        assert FountainTask.run_to_fountain(task) is True
        assert "up:w" in task.events
        assert "key:x" in task.events
        assert "key:s" in task.events
        assert "key:d" in task.events
        assert "key:a" not in task.events
        assert "key:lshift" in task.events
        assert task.events.index("key:x") < task.events.index("key:s") < task.events.index("key:d") < task.events.index("key:lshift")
        # Verify blind sleep(3.0) was chunked into 0.6s steps
        assert any(ev == "sleep:0.6" for ev in task.events)

        # 2. Static minimap (bus-stop bench / NPC block) triggers s -> d -> space even when 3D road
        #    viewport changes every frame due to passing cars / leg animation!
        rng = np.random.default_rng(7)
        base_minimap_frame = np.full((1080, 1920, 3), 80, dtype=np.uint8)

        class FakeTrafficStallTask(FakeFountainTask):
            def wait_until(self, cond, post_action=None, time_out=0, **_kw):
                if callable(post_action):
                    for _ in range(7):
                        self._now += 1.2
                        # Mutate 3D road viewport strongly (simulating passing cars + running legs)
                        # while keeping top-left minimap frozen!
                        self.frame = base_minimap_frame.copy()
                        self.frame[280:800, 500:1400] = rng.integers(0, 255, size=(520, 900, 3), dtype=np.uint8)
                        post_action()
                return True

        task_stall = FakeTrafficStallTask(base_minimap_frame.copy())
        assert hooks_mod._is_fountain_wall_climbing(task_stall) is False
        assert FountainTask.run_to_fountain(task_stall) is True
        assert "key:s" in task_stall.events
        assert "key:d" in task_stall.events
        assert "key:space" in task_stall.events
        assert task_stall.events.index("key:s") < task_stall.events.index("key:d") < task_stall.events.index("key:space")
    finally:
        uninstall_hooks()

    assert FountainTask.run_to_fountain is fake_orig_run


def test_mid_session_relogin_guard_recovers_title_screen():
    """Hook #18: BaseNTETask.check_login recovers when kicked back to '进入游戏' title screen mid-session."""
    from src.Labels import Labels
    from src.tasks.BaseNTETask import BaseNTETask

    orig_check_login = BaseNTETask.check_login

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeScene:
        def __init__(self, logged_in: bool) -> None:
            self._logged_in = logged_in

        def logged_in(self) -> bool:
            return self._logged_in

        def set_logged_in(self, val: bool = True) -> None:
            self._logged_in = val

    class FakeNteTask(BaseNTETask):
        def __init__(self, *, logged_in: bool, has_login_setting: bool) -> None:
            self.scene = FakeScene(logged_in)
            self._has_login_setting = has_login_setting
            self.clicks: list[tuple[float, float]] = []

        def find_one(self, label, **_kw):
            if label == Labels.login_setting and self._has_login_setting:
                return object()
            return None

        def is_foreground(self):
            return True

        def operate_click(self, x, y, after_sleep=0, **_kw):
            self.clicks.append((round(x, 3), round(y, 3)))

        def log_info(self, msg):
            pass

    installed = install_hooks(capture_getter=lambda: FakeCap())
    try:
        assert installed["nte_mid_session_relogin_guard"] is True

        # 1. Mid-session disconnect: scene.logged_in() is True AND Labels.login_setting is on screen
        t_dc = FakeNteTask(logged_in=True, has_login_setting=True)
        assert t_dc.check_login() is True
        assert t_dc.scene.logged_in() is False
        assert t_dc.clicks == [(0.499, 0.865)]

        # 2. Normal in-game non-title screen: login_setting absent -> returns falsy without clicking
        t_normal = FakeNteTask(logged_in=True, has_login_setting=False)
        assert not t_normal.check_login()
        assert t_normal.scene.logged_in() is True
        assert t_normal.clicks == []
    finally:
        uninstall_hooks()

    assert BaseNTETask.check_login is orig_check_login


def test_daily_claim_activity_and_bp_retry_guard():
    """Hook #19 retries missed activity '领取' click and F2 Battle Pass '全部领取' click under cloud latency."""
    import numpy as np
    from src.Labels import Labels
    from src.tasks.daily.DailyClaimTask import DailyClaimTask

    orig_claim_activity = DailyClaimTask.claim_activity_rewards
    orig_claim_bp = DailyClaimTask.claim_battle_pass_rewards

    class FakeCap:
        def connected(self) -> bool:
            return True

    class FakeClaimTask(DailyClaimTask):
        def __init__(self) -> None:
            self.clicks: list[Any] = []
            self.mission_attempts = 0
            self.reward_claimed = False
            self.failure_reason: Any = "unset"
            self._frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            # Paint bright pink '全部领取' pill at bottom-right (x=1182..1481, y=862..917)
            self._frame[862:917, 1182:1481] = (140, 80, 240)  # BGR

        @property
        def frame(self):
            return self._frame

        def log_info(self, msg):
            pass

        def log_error(self, msg, *a, **kw):
            pass

        def set_daily_failure_reason(self, reason: Any) -> None:
            self.failure_reason = reason

        def open_f1_activity(self):
            return True

        def openF2panel(self):
            return True

        def wait_panel(self, label):
            return True

        def retry_on_action(self, action, reset_action):
            return action()

        def ensure_main(self, **kw):
            return True

        def operate(self, fn, block=True):
            return fn()

        def scroll(self, x, y, amount):
            pass

        def sleep(self, sec):
            pass

        def next_frame(self):
            return self.frame

        def ocr_daily_activity(self):
            return 100 if self.mission_attempts >= 2 else None

        def find_one(self, label, **kw):
            if label == Labels.f1_activity_panel:
                return object()
            if label == Labels.f1_activity_mission:
                if self.mission_attempts < 2:
                    return type("MissionBox", (), {"x": 450, "y": 826, "name": "f1_activity_mission"})()
                return None
            return None

        def get_activity_reward_box(self):
            if self.mission_attempts >= 2 and not self.reward_claimed:
                return "reward_box"
            return None

        def operate_click(self, x, y=None, interval=-1, **kw):
            if x == "reward_box":
                self.reward_claimed = True
                self.clicks.append("reward_box")
                return
            if getattr(x, "name", "") == "f1_activity_mission":
                self.clicks.append("mission_box")
                self.mission_attempts += 1
                return
            pos = (round(float(x), 4), round(float(y), 4))
            self.clicks.append(pos)
            if pos == (0.2348, 0.7653):
                self.mission_attempts += 1

        def wait_until(self, cond, pre_action=None, **kw):
            for _ in range(3):
                if cond():
                    return True
                if callable(pre_action):
                    pre_action()
            return cond()

        @property
        def pos(self):
            return type(
                "P",
                (),
                {"panels": type("PN", (), {"f2": type("F2", (), {"mission": (0.05, 0.35)})()})()},
            )()

    installed = install_hooks(capture_getter=lambda: FakeCap())
    try:
        assert installed["nte_daily_claim_retry_guard"] is True

        t = FakeClaimTask()
        # 1st click inside orig_claim_activity sets mission_attempts=1 (simulating swallowed click);
        # Hook #19 detects f1_activity_mission still visible, retries mission click, claims reward_box!
        assert t.claim_activity_rewards() is True
        assert t.clicks.count("mission_box") == 2
        assert "reward_box" in t.clicks
        assert t.failure_reason is None

        # Battle pass: pink '全部领取' still visible after orig_claim_bp -> retries (0.6934, 0.8229) once
        t.clicks.clear()
        assert t.claim_battle_pass_rewards() is True
        assert t.clicks.count((0.6934, 0.8229)) == 2

        # Dimmed '获得物品' reward popup case:
        # Upstream opens popup -> f1_activity_panel still matches through dimmed scrim (brightness-invariant NCC)
        # while ocr_daily_activity() returns None and f1_activity_claimed is occluded -> orig fails & sets reason.
        # Hook #19 detects dimmed panel, clicks blank area (0.50, 0.85) to dismiss popup, verifies f1_activity_claimed,
        # clears daily_failure_reason, and returns True!
        class FakeDimmedPopupClaimTask(FakeClaimTask):
            def __init__(self) -> None:
                super().__init__()
                self.mission_attempts = 2
                self.popup_open = False
                self.failure_reason: Any = "unset"

            def set_daily_failure_reason(self, reason: Any) -> None:
                self.failure_reason = reason

            def ocr_daily_activity(self):
                return None if self.popup_open else 100

            def get_activity_reward_box(self):
                return None if self.reward_claimed else "reward_box"

            def find_one(self, label, box=None, **kw):
                if label == Labels.f1_activity_panel:
                    # Still matches even when popup_open=True (TM_CCOEFF_NORMED brightness invariance)
                    return object()
                if label == Labels.f1_activity_claimed and box == Labels.box_f1_activity_100:
                    return object() if (self.reward_claimed and not self.popup_open) else None
                return None

            def operate_click(self, x, y=None, interval=-1, **kw):
                if x == "reward_box":
                    self.reward_claimed = True
                    self.popup_open = True
                    self.clicks.append("reward_box")
                    return
                pos = (round(float(x), 4), round(float(y), 4))
                self.clicks.append(pos)
                if pos == (0.5, 0.85):
                    self.popup_open = False

        t_dim = FakeDimmedPopupClaimTask()
        assert t_dim.claim_activity_rewards() is True
        assert (0.5, 0.85) in t_dim.clicks
        assert t_dim.popup_open is False
        assert t_dim.failure_reason is None
    finally:
        uninstall_hooks()

    assert DailyClaimTask.claim_activity_rewards is orig_claim_activity
    assert DailyClaimTask.claim_battle_pass_rewards is orig_claim_bp


def test_oknte_native_mode_login_skips_chromium_cdp(tmp_path: Path, monkeypatch):
    """Regression: when transport_mode='native', POST /api/cloudgame/start (purpose='login')
    and GET /api/cloudgame/login/status must NOT connect to Chromium CDP :9223, and must bind
    account_tag for pure-HTTP Wanmei Passport login & saved-session reuse.
    """
    from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
    from plugins.headless_cloud.native_stream import WanmeiCloudHttpClient
    from plugins.headless_cloud.wanmei_auth import WanmeiPassportClient

    def _forbid_browser_start(self):
        raise AssertionError("Chromium CDP must NOT be launched during native-mode login!")

    monkeypatch.setattr(HeadlessBrowserCaptureMethod, "start_browser", _forbid_browser_start)

    rt = HeadlessRuntime(
        settings_path=tmp_path / "settings.json",
        configs_dir=tmp_path / "cfg",
        logs_dir=tmp_path / "logs",
    )
    rt.update_settings(
        {
            "cloud": {
                "transport_mode": "native",
                "cdp_url": "http://127.0.0.1:9222",
                "login_cdp_url": "http://127.0.0.1:9223",
            }
        }
    )
    svc = HeadlessApiService(rt, access_token="sec")
    hdr = "Bearer sec"

    # 1. Start login session with no saved snapshot -> 200 need_login (never ECONNREFUSED on :9223)
    code, res = svc.handle_json(
        "POST",
        "/api/cloudgame/start",
        body={"account_tag": "nte_native_acc", "purpose": "login"},
        auth_header=hdr,
    )
    assert code == 200 and res["success"] is True
    assert res["data"]["logged_in"] is False
    assert res["data"]["stage"] == "need_login"
    assert res["data"]["native_mode"] is True
    assert rt.get_login_account_tag() == "nte_native_acc"

    # 2. GET /api/cloudgame/login/status reflects native need_login without Chromium
    code2, st2 = svc.handle_json("GET", "/api/cloudgame/login/status", auth_header=hdr)
    assert code2 == 200 and st2["success"] is True
    assert st2["data"]["logged_in"] is False
    assert st2["data"]["stage"] == "need_login"
    assert st2["data"]["native_mode"] is True

    # 3. POST /api/cloudgame/login/open also succeeds cleanly in native mode
    code3, open_res = svc.handle_json("POST", "/api/cloudgame/login/open", body={}, auth_header=hdr)
    assert code3 == 200 and open_res["success"] is True
    assert open_res["data"]["stage"] == "need_login"

    # 4. Prepare + Submit Wanmei SMS login saves snapshot under nte_native_acc and verifies via pure HTTP
    monkeypatch.setattr(WanmeiPassportClient, "get_area_codes", lambda self: [{"areaCodeId": 1, "areaCode": "86", "areaName": "中国内地"}])
    monkeypatch.setattr(WanmeiPassportClient, "get_cap_ticket", lambda self: "cap-native-1")
    monkeypatch.setattr(
        WanmeiPassportClient,
        "login_by_sms",
        lambda self, **kw: {
            "uid": "998877",
            "cookie_names": ["showLogon", "logon"],
            "cookies": [
                {"name": "showLogon", "value": "val1", "domain": ".wanmei.com", "path": "/"},
                {"name": "logon", "value": "val2", "domain": ".wanmei.com", "path": "/"},
            ],
        },
    )
    monkeypatch.setattr(WanmeiCloudHttpClient, "login", lambda self: {"userId": "998877"})
    monkeypatch.setattr(
        WanmeiCloudHttpClient,
        "get_user_info",
        lambda self: ({"userId": "998877"}, {"checked": True, "has_playtime": True, "total_minutes": 180}),
    )

    code_p, prep = svc.handle_json("POST", "/api/cloudgame/login/wanmei/prepare", body={}, auth_header=hdr)
    assert code_p == 200
    sid = prep["data"]["session_id"]

    code_s, sub = svc.handle_json(
        "POST",
        "/api/cloudgame/login/wanmei/submit",
        body={"session_id": sid, "phone": "13800138000", "sms_code": "123456", "sec_code": "sec-1"},
        auth_header=hdr,
    )
    assert code_s == 200 and sub["success"] is True
    assert sub["data"]["logged_in"] is True
    assert sub["data"]["native_mode"] is True
    assert (tmp_path / "cfg" / "cloud_sessions" / "nte_native_acc.json").is_file()

    # 5. Subsequent start + login_status detects valid saved snapshot and reports logged_in=True!
    code5, st5 = svc.handle_json(
        "POST",
        "/api/cloudgame/start",
        body={"account_tag": "nte_native_acc", "purpose": "login"},
        auth_header=hdr,
    )
    assert code5 == 200 and st5["data"]["logged_in"] is True
    assert st5["data"]["stage"] == "logged_in"
    assert st5["data"]["uid"] == "998877"
    assert st5["data"]["cloud_quota"]["total_minutes"] == 180


def test_daily_routine_resets_shared_today_record_before_headless_run(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """DailyRoutineTask must clear global DailyRoutineSuccess record before each headless run so multi-account/re-runs don't skip all tasks."""
    import logging
    import threading

    rt = HeadlessRuntime(
        settings_path=tmp_path / "headless_cloud.json",
        configs_dir=tmp_path / "cfg",
        logs_dir=tmp_path / "logs",
    )
    rt.task_status["account_tag"] = "oknte_account_2"

    class _FakeRecord(dict):
        def __init__(self) -> None:
            super().__init__({"date": "2026-12-28", "results": {"daily_anomaly": "success", "daily_claim": "success"}})
            self.saved = 0

        def save_file(self) -> None:
            self.saved += 1

    class _FakeDailyRoutineTask:
        def __init__(self) -> None:
            self.name = "日常任务"
            self.enabled = False
            self.info: dict[str, str] = {}
            self._record = _FakeRecord()
            self._record_lock = threading.Lock()
            self.ran_with_record: dict[str, Any] = {}

        def run(self) -> None:
            self.ran_with_record = {"date": self._record.get("date"), "results": dict(self._record.get("results") or {})}

    _FakeDailyRoutineTask.__name__ = "DailyRoutineTask"
    task_inst = _FakeDailyRoutineTask()

    class _FakeStartController:
        def do_start(self, task_obj, exit_after: bool = False) -> bool:
            _ = exit_after
            task_obj.run()
            return True

    class _FakeOk:
        def __init__(self) -> None:
            self.headless_app = type("A", (), {"start_controller": _FakeStartController()})()
            self.task_executor = type("E", (), {"current_task": None})()
            self.exit_event = threading.Event()

        def get_task(self, selector: str):
            assert selector == "DailyRoutineTask"
            return task_inst, False

    with caplog.at_level(logging.INFO):
        rt._execute_single_ok_task(_FakeOk(), "DailyRoutineTask")

    assert task_inst._record["date"] == ""
    assert task_inst._record["results"] == {}
    assert task_inst._record.saved == 1
    assert task_inst.ran_with_record == {"date": "", "results": {}}
    assert any("Cleared global DailyRoutineSuccess record" in r.message and "oknte_account_2" in r.message for r in caplog.records)
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_daily_claim_reopens_f1_activity_panel_when_blank_clicks_do_not_clear_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Hook #19: when blank clicks leave F1 panel obscured (ocr_daily_activity=None), reopen via ensure_main+open_f1_activity and confirm claimed."""
    import numpy as np
    from src.Labels import Labels
    from src.tasks.daily.DailyClaimTask import DailyClaimTask

    uninstall_hooks()
    orig_claim = DailyClaimTask.claim_activity_rewards

    class _FakeCap:
        def connected(self) -> bool:
            return True

    class _FakeClaimTask:
        def __init__(self) -> None:
            self.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            self.reopened = False
            self.ensure_main_calls = 0
            self.open_f1_calls = 0
            self.clicks: list[tuple[Any, ...]] = []
            self.failure_reason: Any = "100 activity reward not confirmed"
            self.logs: list[str] = []

        def next_frame(self):
            return self.frame

        def sleep(self, _sec: float) -> None:
            pass

        def log_info(self, msg: str) -> None:
            self.logs.append(msg)

        def set_daily_failure_reason(self, reason: Any) -> None:
            self.failure_reason = reason

        def operate_click(self, *args: Any, **_kw: Any) -> None:
            self.clicks.append(args)

        def find_one(self, label: Any, box: Any = None):
            if label == Labels.f1_activity_panel:
                return object()
            if label == Labels.f1_activity_claimed and box == Labels.box_f1_activity_100:
                return object() if self.reopened else None
            return None

        def ocr_daily_activity(self):
            # Blank clicks fail to clear overlay -> stays None until ensure_main + open_f1_activity runs!
            return 100 if self.reopened else None

        def get_activity_reward_box(self):
            return None

        def ensure_main(self, check_exit: bool = True) -> None:
            _ = check_exit
            self.ensure_main_calls += 1

        def open_f1_activity(self) -> None:
            self.open_f1_calls += 1
            self.reopened = True

    def _fake_orig(self_task):
        self_task.set_daily_failure_reason("100 activity reward not confirmed")
        return False

    monkeypatch.setattr(DailyClaimTask, "claim_activity_rewards", _fake_orig)
    try:
        installed = install_hooks(capture_getter=lambda: _FakeCap(), logs_dir=tmp_path)
        assert installed["nte_daily_claim_retry_guard"] is True
        task = _FakeClaimTask()
        assert DailyClaimTask.claim_activity_rewards(task) is True
        assert task.ensure_main_calls == 1
        assert task.open_f1_calls == 1
        assert task.failure_reason is None
        assert list((tmp_path / "screenshots").glob("activity_claim_miss_*.jpg"))
    finally:
        uninstall_hooks()

    assert DailyClaimTask.claim_activity_rewards is _fake_orig


def test_daily_claim_succeeds_when_partial_activity_all_reachable_rewards_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Hook #19: when daily activity is 20..99 (e.g. 160 stamina -> 90 or 40 activity) and all
    reachable missions & reward boxes are already claimed, do not falsely fail on box_f1_activity_100;
    still fail when activity=100 is unclaimed, activity<20, or no claimed milestone is visible.
    """
    import numpy as np
    from src.Labels import Labels
    from src.tasks.daily.DailyClaimTask import DailyClaimTask

    uninstall_hooks()

    class _FakeCap:
        def connected(self) -> bool:
            return True

    class _FakePartialClaimTask:
        def __init__(
            self,
            *,
            activity: int | None,
            popup_open: bool = False,
            has_claimed_badge: bool = True,
            has_claimed_100: bool = False,
            has_unclaimed_box: bool = False,
            has_unclaimed_mission: bool = False,
        ) -> None:
            self.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            self.activity = activity
            self.popup_open = popup_open
            self.has_claimed_badge = has_claimed_badge
            self.has_claimed_100 = has_claimed_100
            self.has_unclaimed_box = has_unclaimed_box
            self.has_unclaimed_mission = has_unclaimed_mission
            self.failure_reason: Any = "100 activity reward not confirmed"
            self.logs: list[str] = []
            self.clicks: list[Any] = []

        def next_frame(self):
            return self.frame

        def sleep(self, _sec: float) -> None:
            pass

        def log_info(self, msg: str) -> None:
            self.logs.append(msg)

        def set_daily_failure_reason(self, reason: Any) -> None:
            self.failure_reason = reason

        def operate_click(self, *args: Any, **_kw: Any) -> None:
            self.clicks.append(args)
            if len(args) >= 2 and (round(float(args[0]), 2), round(float(args[1]), 2)) == (0.5, 0.85):
                self.popup_open = False

        def find_one(self, label: Any, box: Any = None):
            if label == Labels.f1_activity_panel:
                return object()
            if label == Labels.f1_activity_claimed:
                if box == Labels.box_f1_activity_100:
                    return object() if (self.has_claimed_100 and not self.popup_open) else None
                if box == Labels.box_f1_activity_reward:
                    return object() if (self.has_claimed_badge and not self.popup_open) else None
            if label == Labels.f1_activity_mission:
                return object() if (self.has_unclaimed_mission and not self.popup_open) else None
            return None

        def ocr_daily_activity(self):
            return None if self.popup_open else self.activity

        def get_activity_reward_box(self):
            return "reward_box" if (self.has_unclaimed_box and not self.popup_open) else None

        def ensure_main(self, check_exit: bool = True) -> None:
            _ = check_exit

        def open_f1_activity(self) -> None:
            self.popup_open = False

    def _fake_orig(self_task):
        self_task.set_daily_failure_reason("100 activity reward not confirmed")
        return False

    monkeypatch.setattr(DailyClaimTask, "claim_activity_rewards", _fake_orig)
    try:
        installed = install_hooks(capture_getter=lambda: _FakeCap(), logs_dir=tmp_path)
        assert installed["nte_daily_claim_retry_guard"] is True

        # Case 1: 90 activity (160/180 stamina + Cafe), 20/40/60/80 already claimed -> True
        t90 = _FakePartialClaimTask(activity=90, popup_open=False, has_claimed_badge=True)
        assert DailyClaimTask.claim_activity_rewards(t90) is True
        assert t90.failure_reason is None
        assert any("90" in m and "已达标" in m for m in t90.logs)

        # Case 2: 40 activity (160/180 stamina, Anomaly only), reward popup still open -> dismisses & returns True
        t40 = _FakePartialClaimTask(activity=40, popup_open=True, has_claimed_badge=True)
        assert DailyClaimTask.claim_activity_rewards(t40) is True
        assert t40.popup_open is False
        assert t40.failure_reason is None
        assert any("40" in m and "已达标" in m for m in t40.logs)

        # Case 3: 100 activity with 100-checkmark NOT confirmed -> must STILL fail (False)!
        t100_unclaimed = _FakePartialClaimTask(activity=100, has_claimed_badge=True, has_claimed_100=False)
        assert DailyClaimTask.claim_activity_rewards(t100_unclaimed) is False
        assert t100_unclaimed.failure_reason == "100 activity reward not confirmed"

        # Case 4: 0 activity -> must STILL fail (False)
        t0 = _FakePartialClaimTask(activity=0, has_claimed_badge=True)
        assert DailyClaimTask.claim_activity_rewards(t0) is False

        # Case 5: 40 activity with NO claimed milestone badge visible -> must STILL fail (False)
        t40_no_badge = _FakePartialClaimTask(activity=40, has_claimed_badge=False)
        assert DailyClaimTask.claim_activity_rewards(t40_no_badge) is False
    finally:
        uninstall_hooks()

    assert DailyClaimTask.claim_activity_rewards is _fake_orig


def test_cinema_date_exit_recovery_and_is_main_cinema_escape(monkeypatch: pytest.MonkeyPatch):
    """Hook #13 recovers CinemaDateTask when upstream 30s wait leaves player in cinema theater,
    and Hook #14 escapes stuck cinema theater in BaseNTETask.is_main before ESC toggles Phone menu.
    """
    from src.tasks.BaseNTETask import BaseNTETask
    from src.tasks.daily.CinemaDateTask import CinemaDateTask

    uninstall_hooks()

    class _FakeCap:
        def connected(self) -> bool:
            return True

    class _FakeClock:
        def __init__(self) -> None:
            self.t = 100.0

        def now(self) -> float:
            return self.t

    class _FakeInteraction:
        def __init__(self) -> None:
            self.moves: list[tuple[int, int]] = []

        def move(self, x: int, y: int) -> None:
            self.moves.append((x, y))

    class _FakeCinemaTask:
        def __init__(self) -> None:
            self.clock = _FakeClock()
            self.width = 1920
            self.height = 1080
            self.fallback_target = False
            self.in_team = False
            self.exit_clicks = 0
            self.events: list[Any] = []
            self.esc_count = 0
            self.interaction = _FakeInteraction()
            self.executor = type(
                "E",
                (),
                {"device_manager": type("DM", (), {"interaction": self.interaction})()},
            )()

        def is_in_team(self) -> bool:
            return self.in_team

        def find_exit(self):
            if self.in_team:
                return None
            return type("ExitBox", (), {"x": 30, "y": 26, "width": 58, "height": 52})()

        def find_one(self, *_a, **_kw):
            return None

        def ocr(self, *_a, **_kw):
            return []

        def box_of_screen(self, *_a, **_kw):
            return object()

        def next_frame(self):
            return None

        def sleep(self, sec: float) -> None:
            self.clock.t += float(sec)

        def operate(self, fn, block: bool = True):
            _ = block
            return fn()

        def send_key_down(self, key: str) -> None:
            self.events.append(("down", key))

        def send_key_up(self, key: str) -> None:
            self.events.append(("up", key))

        def click(self, target, *args, **kw) -> None:
            self.events.append(("click", getattr(target, "x", target), kw.get("down_time")))
            self.exit_clicks += 1
            if self.exit_clicks >= 2:
                self.in_team = True

        def operate_click(self, *args, **kw) -> None:
            self.events.append(("operate_click", args, kw.get("down_time")))
            self.exit_clicks += 1
            self.in_team = True

    def _fake_orig_run_date(self_task, target=""):
        _ = (self_task, target)
        return False

    def _fake_orig_is_main(self_task, esc=True, in_world=True, check_exit=False):
        _ = (in_world, check_exit)
        if self_task.is_in_team():
            return True
        if esc:
            self_task.esc_count += 1
        return False

    monkeypatch.setattr(CinemaDateTask, "run_cinema_date", _fake_orig_run_date)
    monkeypatch.setattr(BaseNTETask, "is_main", _fake_orig_is_main)
    try:
        installed = install_hooks(capture_getter=lambda: _FakeCap())
        assert installed["nte_cinema_dialog_guard"] is True
        assert installed["nte_main_dialog_escape"] is True

        # 1. Hook #13 recovers CinemaDateTask.run_cinema_date from stuck theater
        t1 = _FakeCinemaTask()
        assert CinemaDateTask.run_cinema_date(t1, "") is True
        assert t1.in_team is True
        assert t1.exit_clicks == 2
        assert ("down", "lalt") in t1.events and ("up", "lalt") in t1.events
        assert (59, 52) in t1.interaction.moves

        # 2. Hook #14 escapes stuck cinema theater in BaseNTETask.is_main before ESC opens Phone menu
        t2 = _FakeCinemaTask()
        # First call records cinema_stuck_since
        assert BaseNTETask.is_main(t2, esc=True, in_world=False, check_exit=True) is False
        # Advance 2.5s -> triggers _click_cinema_exit_icon BEFORE orig_is_main presses ESC
        t2.clock.t += 2.5
        assert BaseNTETask.is_main(t2, esc=True, in_world=False, check_exit=True) is False
        assert t2.exit_clicks == 1
        assert t2.esc_count == 1  # only the very first pre-delay probe called orig_is_main
        # Advance another 3.0s -> 2nd click exits theater!
        t2.clock.t += 3.0
        assert BaseNTETask.is_main(t2, esc=True, in_world=False, check_exit=True) is False
        assert t2.in_team is True
        assert BaseNTETask.is_main(t2, esc=True, in_world=False, check_exit=True) is True
    finally:
        uninstall_hooks()

    assert CinemaDateTask.run_cinema_date is _fake_orig_run_date
    assert BaseNTETask.is_main is _fake_orig_is_main


def test_check_login_clicks_hot_update_restart_modal(monkeypatch: pytest.MonkeyPatch):
    """Hook #18 detects NTE's '需要重启应用 / 重启' hot-update modal inside check_login() and clicks 重启."""
    import numpy as np
    from src.tasks.BaseNTETask import BaseNTETask

    uninstall_hooks()

    class _FakeCap:
        def connected(self) -> bool:
            return True

    class _FakeScene:
        def __init__(self) -> None:
            self._logged = True

        def logged_in(self) -> bool:
            return self._logged

        def set_logged_in(self, val: bool = True) -> None:
            self._logged = val

    class _FakeOcrBox:
        def __init__(self, name: str) -> None:
            self.name = name

    # Synthesize exact NTE '需要重启应用' modal geometry:
    # dark header (y=0.30..0.38), bright white band (y=0.40..0.59), dark flanking bars + bright pill button (y=0.62..0.69)
    modal_frame = np.full((720, 1280, 3), 30, dtype=np.uint8)
    modal_frame[int(0.40 * 720) : int(0.59 * 720), :, :] = 230
    modal_frame[int(0.625 * 720) : int(0.685 * 720), int(0.42 * 1280) : int(0.58 * 1280), :] = 225

    # Also build a full-height '获得' reward banner (white band down to y=0.69, no dark flanking bar at y=0.62..0.69)
    reward_frame = np.full((720, 1280, 3), 25, dtype=np.uint8)
    reward_frame[int(0.32 * 720) : int(0.69 * 720), :, :] = 230

    class _FakeTask:
        def __init__(self, frame: np.ndarray, *, msg_text: str = "需要重启应用", btn_text: str = "重启") -> None:
            self.frame = frame
            self.scene = _FakeScene()
            self.msg_text = msg_text
            self.btn_text = btn_text
            self.clicks: list[tuple[Any, dict[str, Any]]] = []
            self.ocr_calls = 0

        def find_one(self, *_a: Any, **_kw: Any):
            return None

        def box_of_screen(self, x1, y1, x2, y2, name=""):
            return (name, x1, y1, x2, y2)

        def ocr(self, box=None, **_kw):
            self.ocr_calls += 1
            bname = box[0] if isinstance(box, tuple) else ""
            if bname == "update_restart_msg":
                return [_FakeOcrBox(self.msg_text)]
            if bname == "update_restart_btn":
                return [_FakeOcrBox(self.btn_text)]
            return []

        def operate_click(self, *args: Any, **kwargs: Any) -> None:
            self.clicks.append((args, kwargs))

    monkeypatch.setattr(BaseNTETask, "check_login", lambda _self: None)
    try:
        installed = install_hooks(capture_getter=lambda: _FakeCap())
        assert installed["nte_mid_session_relogin_guard"] is True

        # 1. Hot-update '需要重启应用' modal -> clicks 重启 button & resets logged_in
        t_modal = _FakeTask(modal_frame)
        assert BaseNTETask.check_login(t_modal) is True
        assert t_modal.scene.logged_in() is False
        assert len(t_modal.clicks) == 1
        assert getattr(t_modal.clicks[0][0][0], "name", None) == "重启"
        assert t_modal.clicks[0][1].get("restore_cursor") is False

        # 2. Reward popup without dark flanking bar -> pre-filter rejects with ZERO OCR calls!
        t_reward = _FakeTask(reward_frame)
        assert BaseNTETask.check_login(t_reward) is None
        assert t_reward.ocr_calls == 0
        assert t_reward.clicks == []

        # 3. Unrelated modal (e.g. account logged in elsewhere) -> OCR rejects, never clicks!
        t_other = _FakeTask(modal_frame, msg_text="账号已在其他设备登录", btn_text="确定")
        assert BaseNTETask.check_login(t_other) is None
        assert t_other.clicks == []
    finally:
        uninstall_hooks()




















