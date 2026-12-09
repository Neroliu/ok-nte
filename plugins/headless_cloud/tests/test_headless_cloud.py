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
from plugins.headless_cloud.server import HeadlessApiService, build_openapi_spec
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
        self._last_http_error: dict[str, Any] | None = None
        self._last_dialog_message: str = ""
        self.captcha_present = False

    def connected(self) -> bool:
        return self._connected

    def close(self) -> None:
        self._connected = False

    def get_current_url(self) -> str:
        return self.url

    def get_visible_text(self) -> str:
        return self.text

    def has_live_game_stream(self) -> bool:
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
