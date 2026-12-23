"""End-to-end tests for OK-NTE Browserless Native Protocol Mode (cgm-webrtc Go sidecar)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import shutil
import socket
import sqlite3
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import cv2
import numpy as np
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from plugins.headless_cloud.win32_compat import install_win32_compat

install_win32_compat()

from plugins.headless_cloud import (
    EXIT_NO_PLAYTIME,
    EXIT_OK,
    CloudLoginRequiredError,
    CloudPlaytimeExhaustedError,
    ServerMaintenanceError,
)
from plugins.headless_cloud.browser_audio import CAPTURE_SAMPLE_RATE, load_wav_mono_float32
from plugins.headless_cloud.config_overlay import PluginSettingsStore, build_headless_ok_config
from plugins.headless_cloud.hooks import install_hooks, uninstall_hooks
from plugins.headless_cloud.native_stream import (
    CGMA_MAGIC_BE,
    CGMF_FORMAT_BGR24,
    CGMF_MAGIC_BE,
    WANMEI_APP_ID,
    WANMEI_APP_VERSION,
    WANMEI_BID,
    WANMEI_CHANNEL_ID,
    WANMEI_ONE_APP_ID,
    WANMEI_ONE_PLATFORM_ID_PC,
    WANMEI_SDK_VERSION,
    WELINK_CODEC_H264,
    NativeStreamAudioCaptureSource,
    NativeStreamCaptureMethod,
    NativeStreamInteraction,
    WanmeiCloudHttpClient,
    check_sidecar_health,
    load_cookies_from_chromium_profile,
    parse_cgma_audio,
    parse_cgmf_frame,
    parse_wanmei_user_info_quota,
)
from plugins.headless_cloud.runtime import HeadlessRuntime

REPO_ROOT = Path(__file__).resolve().parents[3]
DODGE_WAV = REPO_ROOT / "assets" / "sounds" / "dodge.wav"
COUNTER_WAV = REPO_ROOT / "assets" / "sounds" / "counter.wav"


def _alloc_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_test_bgr_frame(width: int = 320, height: int = 180, *, seed: int = 1) -> np.ndarray:
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :, 0] = (seed * 37) % 256  # B
    frame[:, :, 1] = (seed * 73) % 256  # G
    frame[:, :, 2] = (seed * 113) % 256  # R
    # Distinct marker block in top-left for pixel-level verification
    frame[10:30, 10:40] = (12, 180, 240)
    return frame


class MockWanmeiServer:
    """Local mock HTTP server implementing id.wanmei.com/cloud/game/* endpoints."""

    def __init__(self) -> None:
        self.port = _alloc_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.received_cookies: list[str] = []

        # Configurable scenarios (matching live yh.wanmei.com/cloud/js/index-min.js)
        self.require_auth_cookie = True
        self.maintenance = False
        self.auth_error_code = 10004
        self.auth_error_message = "登录态失效"
        self.isp_response_type = "CUCC"
        self.user_info_payload: dict[str, Any] = {
            "userId": "10086123",
            "remainedVipDuration": 0,
            "remainedFreeDuration": 120,
            "remainedRechargeDuration": 60,
            "remainedDuration": 180,
            "perDayFirstLoginGiveDuration": 15,
        }
        self.login_payload: dict[str, Any] = {
            "oneUid": "one_10086123",
            "oneToken": "tok_wanmei_abc",
            "clientIp": "198.51.100.42",
        }
        self.nodes: list[dict[str, Any]] = [
            {"node": 101, "nodeName": "华北节点", "nodeStatus": 2},
            {"node": 202, "nodeName": "华东空闲节点", "nodeStatus": 0},
            {"node": 303, "nodeName": "华南良好节点", "nodeStatus": 1},
        ]
        self.queue_polls_before_dispatch = 2
        self.start_calls = 0
        self.quit_queue_calls = 0
        self.schedule_payload: dict[str, Any] = {
            "gsIp": "203.0.113.77",
            "webRtcPort": 19456,
            "codecType": "18",
            "userId": "10086123",
            "gsmToken": "gsm_tok_live_999",
            "packedData": "packed_base64_blob_xyz",
            "auth": "auth_sig_123",
            "verify": "verify_sig_456",
        }

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                _ = (format, args)

            def _read_body_dict(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length).decode("utf-8", errors="ignore")
                try:
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        return data
                except ValueError:
                    pass
                qs = parse_qs(raw)
                return {k: v[0] if len(v) == 1 else v for k, v in qs.items()}

            def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _dispatch(self, method: str) -> None:
                parsed = urlsplit(self.path)
                path = parsed.path
                query = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}
                body = self._read_body_dict() if method == "POST" else {}
                params = {**query, **body}
                cookie_hdr = self.headers.get("Cookie", "")
                parent.received_cookies.append(cookie_hdr)
                parent.calls.append((method, path, params))

                if path == "/sdk_api/web/getIsp":
                    self._send_json(
                        200,
                        {
                            "code": 200,
                            "data": {"type": parent.isp_response_type, "city": "Shanghai", "region": "Shanghai"},
                        },
                    )
                    return

                if parent.require_auth_cookie and ("showLogon=" not in cookie_hdr and "logon=" not in cookie_hdr):
                    self._send_json(200, {"code": parent.auth_error_code, "message": parent.auth_error_message})
                    return

                if path == "/cloud/game/initConfig":
                    if parent.maintenance:
                        self._send_json(
                            200,
                            {
                                "code": 0,
                                "result": {
                                    "isMaintain": True,
                                    "maintainNotice": "云·异环服务器维护中，请稍候",
                                },
                            },
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "result": {
                                "appTenantKey": "wanmei_yh_tenant_key",
                                "appAccessDomain": parent.base_url,
                                "firstGameGiveDuration": 60,
                                "perDayFirstLoginGiveDuration": 15,
                                "perDayResetTimePoint": 4,
                            },
                        },
                    )
                    return

                if path == "/cloud/game/login":
                    self._send_json(200, {"code": 0, "result": dict(parent.login_payload)})
                    return

                if path == "/cloud/game/getUserInfo":
                    self._send_json(200, {"code": 0, "result": dict(parent.user_info_payload)})
                    return

                if path == "/cloud/game/query/nodeList":
                    self._send_json(200, {"code": 0, "result": list(parent.nodes)})
                    return

                if path == "/cloud/game/start":
                    if method != "GET":
                        self._send_json(405, {"code": 405, "message": "method must be GET"})
                        return
                    parent.start_calls += 1
                    if parent.start_calls <= parent.queue_polls_before_dispatch:
                        q_status = 9001 if parent.start_calls == 1 else 9002
                        self._send_json(
                            200,
                            {
                                "code": 0,
                                "result": {
                                    "status": q_status,
                                    "rank": max(1, parent.queue_polls_before_dispatch - parent.start_calls + 1),
                                    "queueSize": 10,
                                    "estimate": "1",
                                    "queueId": "q_ticket_99",
                                },
                            },
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "code": 0,
                            "result": {
                                "status": 0,
                                "schedule": json.dumps(parent.schedule_payload, ensure_ascii=False),
                            },
                        },
                    )
                    return

                if path == "/cloud/game/queue/quit":
                    if method != "GET":
                        self._send_json(405, {"code": 405, "message": "method must be GET"})
                        return
                    parent.quit_queue_calls += 1
                    self._send_json(200, {"code": 0, "result": {"quit": True}})
                    return

                self._send_json(404, {"code": 404, "message": f"not found: {path}"})

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="MockWanmeiHTTP")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class MockCgmWebrtcSidecar:
    """Real HTTP + WebSocket mock server implementing the exact cgm-webrtc sidecar contract."""

    def __init__(self, *, token: str = "test-secret-token") -> None:
        self.token = token
        self.port = _alloc_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.sessions: dict[str, dict[str, Any]] = {}
        self.created_payloads: list[dict[str, Any]] = []
        self.deleted_sessions: list[str] = []
        self.inputs_received: list[dict[str, Any]] = []
        self.input_ws_received: list[dict[str, Any]] = []
        self.video_ws_requests: int = 0
        self.audio_ws_connects: int = 0
        self.audio_ws_active: int = 0
        self.audio_pcm_to_stream: np.ndarray | None = None
        self.audio_sample_rate: int = CAPTURE_SAMPLE_RATE
        self.audio_chunk_samples: int = 1280
        self.audio_chunk_delay_sec: float = 0.008
        self.frame_bgr: np.ndarray = _make_test_bgr_frame(320, 180, seed=3)
        self.frame_seq: int = 1
        self.return_204_on_wait_seq: bool = False
        self.status_connecting_polls: int = 1

        self._uvicorn_server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._app = self._build_app()

    def _check_http_auth(self, request: Request) -> bool:
        if not self.token:
            return True
        auth = request.headers.get("authorization") or ""
        return auth == f"Bearer {self.token}"

    def _check_ws_auth(self, ws: WebSocket) -> bool:
        if not self.token:
            return True
        tok_q = ws.query_params.get("token") or ""
        auth = ws.headers.get("authorization") or ""
        return tok_q == self.token or auth == f"Bearer {self.token}"

    def _build_app(self) -> Starlette:
        sidecar = self

        async def health(request: Request) -> Response:
            if not sidecar._check_http_auth(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return JSONResponse(
                {
                    "status": "ok",
                    "protocols": ["welink", "mihoyo"],
                    "codecs": {"h264": True, "opus": True},
                }
            )

        async def create_session(request: Request) -> Response:
            if not sidecar._check_http_auth(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            body = await request.json()
            sidecar.created_payloads.append(body)
            sid = f"sess-{len(sidecar.created_payloads)}"
            sidecar.sessions[sid] = {
                "session_id": sid,
                "protocol": body.get("protocol", "welink"),
                "state": "connecting",
                "status_polls": 0,
                "width": sidecar.frame_bgr.shape[1],
                "height": sidecar.frame_bgr.shape[0],
            }
            return JSONResponse({"session_id": sid, "protocol": "welink", "state": "connecting"})

        async def session_status(request: Request) -> Response:
            if not sidecar._check_http_auth(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            sid = request.path_params["sid"]
            sess = sidecar.sessions.get(sid)
            if sess is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            sess["status_polls"] += 1
            if sess["state"] == "connecting" and sess["status_polls"] > sidecar.status_connecting_polls:
                sess["state"] = "streaming"
            return JSONResponse(
                {
                    "session_id": sid,
                    "state": sess["state"],
                    "width": sidecar.frame_bgr.shape[1],
                    "height": sidecar.frame_bgr.shape[0],
                    "frame_seq": sidecar.frame_seq,
                    "fps": 30.0,
                    "color_space": "bt709-limited",
                    "audio_active": sidecar.audio_ws_active > 0,
                    "cursor_mode": "relative",
                    "last_error": "",
                    "ended_reason": "",
                }
            )

        async def frame_bgr(request: Request) -> Response:
            if not sidecar._check_http_auth(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            sid = request.path_params["sid"]
            if sid not in sidecar.sessions:
                return JSONResponse({"error": "not found"}, status_code=404)
            wait_seq = int(request.query_params.get("wait_seq", "0"))
            if sidecar.return_204_on_wait_seq and wait_seq >= sidecar.frame_seq:
                return Response(status_code=204)
            h, w, _ = sidecar.frame_bgr.shape
            headers = {
                "X-Frame-Width": str(w),
                "X-Frame-Height": str(h),
                "X-Frame-Seq": str(sidecar.frame_seq),
                "X-Frame-ColorSpace": "bt709-limited",
            }
            return Response(content=sidecar.frame_bgr.tobytes(), media_type="application/octet-stream", headers=headers)

        async def frame_jpg(request: Request) -> Response:
            if not sidecar._check_http_auth(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            sid = request.path_params["sid"]
            if sid not in sidecar.sessions:
                return JSONResponse({"error": "not found"}, status_code=404)
            quality = int(request.query_params.get("quality", "75"))
            req_w = int(request.query_params.get("width", "0"))
            img = sidecar.frame_bgr
            if req_w > 0 and img.shape[1] != req_w:
                new_h = max(1, int(round(img.shape[0] * req_w / img.shape[1])))
                img = cv2.resize(img, (req_w, new_h), interpolation=cv2.INTER_AREA)
            ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
            assert ok
            return Response(content=enc.tobytes(), media_type="image/jpeg")

        async def post_input(request: Request) -> Response:
            if not sidecar._check_http_auth(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            sid = request.path_params["sid"]
            if sid not in sidecar.sessions:
                return JSONResponse({"error": "not found"}, status_code=404)
            payload = await request.json()
            sidecar.inputs_received.append(payload)
            return JSONResponse({"ok": True})

        async def delete_session(request: Request) -> Response:
            if not sidecar._check_http_auth(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            sid = request.path_params["sid"]
            sidecar.deleted_sessions.append(sid)
            sidecar.sessions.pop(sid, None)
            return JSONResponse({"ok": True, "session_id": sid})

        async def video_ws(ws: WebSocket) -> None:
            if not sidecar._check_ws_auth(ws):
                await ws.close(code=4401)
                return
            sid = ws.path_params["sid"]
            if sid not in sidecar.sessions:
                await ws.close(code=4404)
                return
            await ws.accept()
            try:
                while True:
                    _ = await ws.receive_text()
                    sidecar.video_ws_requests += 1
                    sidecar.frame_seq += 1
                    h, w, _ = sidecar.frame_bgr.shape
                    hdr = CGMF_MAGIC_BE + struct.pack("<IIII", w, h, sidecar.frame_seq, CGMF_FORMAT_BGR24)
                    await ws.send_bytes(hdr + sidecar.frame_bgr.tobytes())
            except WebSocketDisconnect:
                pass

        async def input_ws(ws: WebSocket) -> None:
            if not sidecar._check_ws_auth(ws):
                await ws.close(code=4401)
                return
            sid = ws.path_params["sid"]
            if sid not in sidecar.sessions:
                await ws.close(code=4404)
                return
            await ws.accept()
            try:
                while True:
                    txt = await ws.receive_text()
                    sidecar.input_ws_received.append(json.loads(txt))
            except WebSocketDisconnect:
                pass

        async def audio_ws(ws: WebSocket) -> None:
            if not sidecar._check_ws_auth(ws):
                await ws.close(code=4401)
                return
            sid = ws.path_params["sid"]
            if sid not in sidecar.sessions:
                await ws.close(code=4404)
                return
            await ws.accept()
            sidecar.audio_ws_connects += 1
            sidecar.audio_ws_active += 1
            try:
                pcm = sidecar.audio_pcm_to_stream
                sr = sidecar.audio_sample_rate
                step = sidecar.audio_chunk_samples
                if pcm is not None and pcm.size > 0:
                    for pos in range(0, len(pcm), step):
                        chunk = np.ascontiguousarray(pcm[pos : pos + step], dtype="<f4")
                        if chunk.size == 0:
                            continue
                        hdr = CGMA_MAGIC_BE + struct.pack("<II", sr, int(chunk.size))
                        await ws.send_bytes(hdr + chunk.tobytes())
                        await asyncio.sleep(sidecar.audio_chunk_delay_sec)
                # Keep socket open until client disconnects (silence packets keep recv responsive)
                silence = np.zeros(step, dtype="<f4")
                hdr_sil = CGMA_MAGIC_BE + struct.pack("<II", sr, step)
                while True:
                    await ws.send_bytes(hdr_sil + silence.tobytes())
                    await asyncio.sleep(0.03)
            except Exception:
                pass
            finally:
                sidecar.audio_ws_active = max(0, sidecar.audio_ws_active - 1)

        return Starlette(
            routes=[
                Route("/health", health, methods=["GET"]),
                Route("/api/sessions", create_session, methods=["POST"]),
                Route("/api/sessions/{sid}/status", session_status, methods=["GET"]),
                Route("/api/sessions/{sid}/frame.bgr", frame_bgr, methods=["GET"]),
                Route("/api/sessions/{sid}/frame.jpg", frame_jpg, methods=["GET"]),
                Route("/api/sessions/{sid}/input", post_input, methods=["POST"]),
                Route("/api/sessions/{sid}", delete_session, methods=["DELETE"]),
                WebSocketRoute("/api/sessions/{sid}/video", video_ws),
                WebSocketRoute("/api/sessions/{sid}/input_ws", input_ws),
                WebSocketRoute("/api/sessions/{sid}/audio", audio_ws),
            ]
        )

    def start(self) -> None:
        config = uvicorn.Config(
            self._app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
            access_log=False,
        )
        self._uvicorn_server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._uvicorn_server.run,
            daemon=True,
            name="MockCgmWebrtcSidecar",
        )
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            ok, _ = check_sidecar_health(self.base_url, self.token, timeout=0.5)
            if ok:
                return
            time.sleep(0.05)
        raise RuntimeError("Mock cgm-webrtc sidecar failed to start")

    def stop(self) -> None:
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=3.0)


def _write_snapshot(path: Path, uid: str = "10086123") -> Path:
    uid_b64 = base64.b64encode(uid.encode("utf-8")).decode("ascii")
    payload = {
        "cookies": [
            {
                "name": "showLogon",
                "value": f"{uid_b64}|dXNlcg==|dG9rZW4=",
                "domain": ".wanmei.com",
                "path": "/",
                "expires": time.time() + 86400.0,
            },
            {
                "name": "logon",
                "value": "wanmei_secret_cookie_val",
                "domain": ".wanmei.com",
                "path": "/",
                "expires": time.time() + 86400.0,
            },
        ],
        "origins": [],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_config_overlay_transport_mode_and_sidecar_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for var in (
        "OKNTE_TRANSPORT_MODE",
        "CGM_TRANSPORT_MODE",
        "OKNTE_NATIVE_SIDECAR_URL",
        "CGM_NATIVE_SIDECAR_URL",
        "OKNTE_NATIVE_SIDECAR_TOKEN",
        "CGM_NATIVE_SIDECAR_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    settings_path = tmp_path / "headless_cloud.json"
    store = PluginSettingsStore(path=settings_path)
    cfg = store.get()
    assert cfg["cloud"]["transport_mode"] == "browser"
    assert cfg["cloud"]["native_sidecar_url"] == ""
    assert cfg["cloud"]["native_sidecar_token"] == ""

    # CGM_* env vars apply as runtime overlay without persisting to disk
    monkeypatch.setenv("CGM_TRANSPORT_MODE", "native")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_URL", "http://127.0.0.1:9225")
    monkeypatch.setenv("CGM_NATIVE_SIDECAR_TOKEN", "super-secret-sidecar-token")
    store.load()
    assert store.get()["cloud"]["transport_mode"] == "native"
    assert store.get()["cloud"]["native_sidecar_url"] == "http://127.0.0.1:9225"
    assert store.get()["cloud"]["native_sidecar_token"] == "super-secret-sidecar-token"

    # Public view masks sidecar token
    pub = store.get_public()
    assert pub["cloud"]["native_sidecar_token_set"] is True
    assert "****" in pub["cloud"]["native_sidecar_token"]
    assert "super-secret-sidecar-token" not in pub["cloud"]["native_sidecar_token"]

    # Updating other settings does not write orchestration env vars to disk
    store.update({"cloud": {"account_tag": "acc1", "transport_mode": "browser"}})
    disk_raw = json.loads(settings_path.read_text(encoding="utf-8"))
    assert disk_raw["cloud"]["transport_mode"] == "browser"
    assert disk_raw["cloud"]["native_sidecar_url"] == ""
    assert store.get()["cloud"]["transport_mode"] == "native"

    # OKNTE_TRANSPORT_MODE overrides CGM_TRANSPORT_MODE
    monkeypatch.setenv("OKNTE_TRANSPORT_MODE", "browser")
    store.load()
    assert store.get()["cloud"]["transport_mode"] == "browser"

    # build_headless_ok_config propagates transport fields into browser_cfg
    monkeypatch.setenv("OKNTE_TRANSPORT_MODE", "native")
    store.load()
    ok_cfg = build_headless_ok_config({"browser": {}}, store.get())
    assert ok_cfg["browser"]["transport_mode"] == "native"
    assert ok_cfg["browser"]["native_sidecar_url"] == "http://127.0.0.1:9225"
    assert ok_cfg["browser"]["native_sidecar_token"] == "super-secret-sidecar-token"


def test_wanmei_cloud_http_client_login_quota_queue_dispatch_and_guards(tmp_path: Path):
    wanmei = MockWanmeiServer()
    wanmei.start()
    try:
        snap = _write_snapshot(tmp_path / "cloud_sessions" / "acct1.json", uid="10086123")

        # 1. Full flow: initConfig -> login -> getUserInfo -> nodeList -> queued (9001/9002) -> schedule dispatch
        client = WanmeiCloudHttpClient.from_session_snapshot(snap, base_url=wanmei.base_url)
        quotas: list[dict[str, Any]] = []
        queues: list[dict[str, Any]] = []
        try:
            dispatch = client.acquire_session_dispatch(
                width=1920,
                height=1080,
                poll_interval=0.05,
                on_quota=quotas.append,
                on_queue=queues.append,
            )
        finally:
            client.close()

        assert dispatch["ok"] is True
        assert dispatch["uid"] == "10086123"
        assert len(quotas) == 1
        assert quotas[0]["checked"] is True
        assert quotas[0]["free_minutes"] == 120
        assert quotas[0]["paid_minutes"] == 60
        assert quotas[0]["remaining_minutes"] == 180
        assert quotas[0]["exhausted"] is False
        assert len(queues) == 2
        assert queues[0]["status"] == 9001
        assert queues[1]["status"] == 9002

        welink = dispatch["welink"]
        assert welink["ws_url"] == "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy"
        assert welink["gs_ip"] == "203.0.113.77"
        assert welink["webrtc_port"] == 19456
        assert welink["gs_url"] == "ws://203.0.113.77:19456"
        assert welink["isp_url"] == wanmei.base_url
        assert welink["tenant_key"] == "wanmei_yh_tenant_key"
        assert welink["packed_data"] == "packed_base64_blob_xyz"
        assert welink["auth"] == "auth_sig_123"
        assert welink["verify"] == "verify_sig_456"
        # Client-built sdpInfo matching WelinkCloudGame 5.15.3 getSDPInfo()
        assert welink["sdp_info"]["local"]["v"] == WANMEI_SDK_VERSION
        assert welink["sdp_info"]["local"]["decode"] == WELINK_CODEC_H264
        assert welink["sdp_info"]["local"]["screen_width"] == 1920
        assert welink["sdp_info"]["local"]["screen_height"] == 1080
        assert welink["sdp_info"]["user"]["u"] == "10086123"
        assert welink["sdp_info"]["user"]["t"] == "gsm_tok_live_999"
        assert welink["sdp_info"]["function"]["support_cmd_v2"] is True
        # OneSDK login & live _t device_info
        assert welink["onesdk_login"]["aes_key"] == "mrdyqnlcx2n87iy9"
        assert welink["onesdk_login"]["aes_iv"] == "PwrdCloudGame000"
        assert welink["onesdk_login"]["token"] == "tok_wanmei_abc"
        assert welink["onesdk_login"]["user_id"] == "one_10086123"
        assert welink["onesdk_login"]["user_ip"] == "198.51.100.42"
        dev_info = welink["onesdk_login"]["device_info"]
        assert dev_info["deviceSys"] == 6
        assert dev_info["platformOS"] == WANMEI_ONE_PLATFORM_ID_PC
        assert dev_info["channelMediaId"] == f"9_{WANMEI_CHANNEL_ID}"
        assert dev_info["channelPlatform"] == "laohu_9"

        # Verify exact live HTTP methods & query/form params on all control-plane endpoints
        login_calls = [(m, p) for m, path, p in wanmei.calls if path == "/cloud/game/login"]
        assert login_calls and login_calls[0][0] == "POST"
        assert login_calls[0][1]["oneAppId"] == str(WANMEI_ONE_APP_ID)
        assert login_calls[0][1]["onePlatformId"] == str(WANMEI_ONE_PLATFORM_ID_PC)
        assert login_calls[0][1]["userId"] == "10086123"
        assert login_calls[0][1]["provider"] == "0"
        assert login_calls[0][1]["version"] == WANMEI_APP_VERSION
        assert login_calls[0][1]["sdkVersion"] == WANMEI_SDK_VERSION

        ui_calls = [(m, p) for m, path, p in wanmei.calls if path == "/cloud/game/getUserInfo"]
        assert ui_calls and ui_calls[0][0] == "GET" and ui_calls[0][1]["userId"] == "10086123"

        nl_calls = [(m, p) for m, path, p in wanmei.calls if path == "/cloud/game/query/nodeList"]
        assert nl_calls and nl_calls[0][0] == "GET" and nl_calls[0][1]["userId"] == "10086123"

        # Verify GET /cloud/game/start with node=202 (nodeStatus=0 idle picked), clientSubmit & clientExt
        start_calls = [(m, p) for m, path, p in wanmei.calls if path == "/cloud/game/start"]
        assert start_calls and start_calls[0][0] == "GET"
        sp = start_calls[0][1]
        assert sp["node"] == "202"
        assert sp["userId"] == "10086123"
        assert sp["appId"] == str(WANMEI_APP_ID)
        assert sp["bid"] == WANMEI_BID
        cs = json.loads(sp["clientSubmit"])
        assert cs["fps"] == 60
        assert cs["resolution"] == "1920x1080"
        assert cs["codecType"] == WELINK_CODEC_H264
        assert cs["bitRate"] == 9000
        biz = json.loads(cs["bizData"])
        assert biz["clientVer"] == WANMEI_SDK_VERSION
        assert biz["isOneLine"] == 1
        ce = json.loads(sp["clientExt"])
        assert ce["cmdLine"] == "-windowed  -ResX=1920 -ResY=1080"

        # 2. Early no_playtime abort before nodeList/start using exact live getUserInfo keys
        wanmei.calls.clear()
        wanmei.user_info_payload = {
            "userId": "10086123",
            "remainedVipDuration": 0,
            "remainedFreeDuration": 0,
            "remainedRechargeDuration": 0,
            "remainedDuration": 0,
        }
        client_zero = WanmeiCloudHttpClient.from_session_snapshot(snap, base_url=wanmei.base_url)
        try:
            with pytest.raises(CloudPlaytimeExhaustedError) as exc_info:
                client_zero.acquire_session_dispatch(poll_interval=0.05)
            assert exc_info.value.cloud_quota["exhausted"] is True
            assert exc_info.value.cloud_quota["remaining_minutes"] == 0
            called_paths = [path for _, path, _ in wanmei.calls]
            assert "/cloud/game/query/nodeList" not in called_paths
            assert "/cloud/game/start" not in called_paths
        finally:
            client_zero.close()

        # 3. Queue cancel calls GET /cloud/game/queue/quit with node & userId when stop_event is set
        wanmei.calls.clear()
        wanmei.user_info_payload = {
            "userId": "10086123",
            "remainedVipDuration": 15,
            "remainedFreeDuration": 0,
            "remainedRechargeDuration": 0,
            "remainedDuration": 0,
        }
        wanmei.start_calls = 0
        wanmei.quit_queue_calls = 0
        wanmei.queue_polls_before_dispatch = 100
        stop_ev = threading.Event()
        client_cancel = WanmeiCloudHttpClient.from_session_snapshot(snap, base_url=wanmei.base_url)
        try:
            res_cancel = client_cancel.acquire_session_dispatch(
                poll_interval=0.5,
                stop_event=stop_ev,
                on_queue=lambda _q: stop_ev.set(),
            )
            assert res_cancel["ok"] is False
            assert res_cancel["stopped"] is True
            assert wanmei.quit_queue_calls == 1
            quit_calls = [(m, p) for m, path, p in wanmei.calls if path == "/cloud/game/queue/quit"]
            assert quit_calls and quit_calls[0][0] == "GET"
            assert quit_calls[0][1]["node"] == "202"
            assert quit_calls[0][1]["userId"] == "10086123"
        finally:
            client_cancel.close()

        # 4. Maintenance detection & live code=10004 / "登录态失效" auth error detection
        wanmei.maintenance = True
        client_maint = WanmeiCloudHttpClient.from_session_snapshot(snap, base_url=wanmei.base_url)
        try:
            with pytest.raises(ServerMaintenanceError):
                client_maint.acquire_session_dispatch(poll_interval=0.05)
        finally:
            client_maint.close()

        wanmei.maintenance = False
        client_no_auth = WanmeiCloudHttpClient(base_url=wanmei.base_url, cookies=[])
        try:
            with pytest.raises(CloudLoginRequiredError):
                client_no_auth.init_config()
            with pytest.raises(CloudLoginRequiredError):
                client_no_auth.acquire_session_dispatch(poll_interval=0.05)
        finally:
            client_no_auth.close()
    finally:
        wanmei.stop()


def test_native_sidecar_video_jpeg_interaction_and_graceful_delete():
    sidecar = MockCgmWebrtcSidecar(token="secret-tok-123")
    sidecar.start()
    try:
        # Auth enforcement on /health
        ok_bad, _ = check_sidecar_health(sidecar.base_url, token="wrong-token")
        assert ok_bad is False
        ok_good, info = check_sidecar_health(sidecar.base_url, token="secret-tok-123")
        assert ok_good is True
        assert "welink" in info["protocols"]

        welink_payload = {
            "ws_url": "wss://webrtc-signaling.vlinkcloud.cn/ws-proxy",
            "gs_url": "ws://203.0.113.77:19456",
            "gs_ip": "203.0.113.77",
            "webrtc_port": 19456,
            "isp_url": "https://paas-sdk.vlinkcloud.cn",
            "packed_data": "packed_xyz",
            "sdp_info": {},
            "auth": "a",
            "verify": "v",
            "onesdk_login": {
                "aes_key": "mrdyqnlcx2n87iy9",
                "aes_iv": "PwrdCloudGame000",
                "token": "t",
                "user_id": "u",
                "user_ip": "1.2.3.4",
            },
        }

        # 1. WS video transport (CGMF binary protocol)
        cap = NativeStreamCaptureMethod(
            {
                "native_sidecar_url": sidecar.base_url,
                "native_sidecar_token": "secret-tok-123",
                "account_tag": "acc_native",
                "resolution": (1920, 1080),
                "video_transport": "ws",
                "input_transport": "http",
                "max_capture_fps": 0,
            },
            exit_event=threading.Event(),
        )
        try:
            st = cap.start_session(welink_payload, game_id="oknte", wait_streaming_timeout=5.0, poll_interval=0.05)
            assert st["state"] == "streaming"
            assert cap.connected() is True
            assert sidecar.created_payloads[-1]["game_id"] == "oknte"
            assert sidecar.created_payloads[-1]["protocol"] == "welink"
            assert sidecar.created_payloads[-1]["account_tag"] == "acc_native"

            frame = cap.do_get_frame()
            assert frame is not None
            assert frame.shape == sidecar.frame_bgr.shape
            assert np.array_equal(frame, sidecar.frame_bgr)
            assert sidecar.video_ws_requests >= 1
            assert cap.frame_source == "Native WebRTC WS"

            # JPEG preview & PNG capture
            jpg = cap.capture_jpeg(quality=75, width=160)
            assert jpg is not None and jpg[:2] == b"\xff\xd8"
            decoded_jpg = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
            assert decoded_jpg is not None and decoded_jpg.shape[1] == 160
            png = cap.capture_png()
            assert png is not None and png[:4] == b"\x89PNG"

            # 2. HTTP /frame.bgr + 204 cached fallback
            cap.video_transport = "http"
            sidecar.frame_bgr = _make_test_bgr_frame(320, 180, seed=7)
            sidecar.frame_seq += 1
            frame_http = cap.capture_bgr()
            assert frame_http is not None
            assert np.array_equal(frame_http, sidecar.frame_bgr)
            assert cap.frame_source == "Native WebRTC HTTP"
            assert cap.video_color_space == {"color_space": "bt709-limited"}

            sidecar.return_204_on_wait_seq = True
            frame_cached = cap.do_get_frame()
            assert frame_cached is not None
            assert np.array_equal(frame_cached, sidecar.frame_bgr)
            sidecar.return_204_on_wait_seq = False

            # 3. NativeStreamInteraction: every input op
            inter = NativeStreamInteraction(cap)
            inter.send_key("escape", down_time=0.06)
            inter.send_key_down("w")
            inter.release_and_press("w", "f", press_delay=0.05)
            inter.send_key_up("lshift")
            inter.move(640, 360)
            inter.click(960, 540, down_time=0.05, key="left")
            inter.mouse_down(100, 200, key="right")
            inter.mouse_up(key="right")
            inter.move_mouse_relative(40, -10, steps=2, delay=0.0)
            inter.scroll(500, 500, 3)
            inter.scroll(500, 500, -2)
            assert cap.remote_wheel(400, 300, delta_y=-240) is True
            assert cap.remote_wheel(400, 300, delta_y=120) is True
            assert inter.smooth_drag((100, 100), (200, 200), duration=0.04) is True

            ops = [item["op"] for item in sidecar.inputs_received]
            assert "key_press" in ops
            assert "key_down" in ops
            assert "release_and_press" in ops
            assert "key_up" in ops
            assert "mouse_move" in ops
            assert "mouse_click" in ops
            assert "mouse_down" in ops
            assert "mouse_up" in ops
            assert "mouse_move_rel" in ops
            assert "mouse_wheel" in ops

            rap = next(item for item in sidecar.inputs_received if item["op"] == "release_and_press")
            assert rap == {"op": "release_and_press", "release_key": "w", "press_key": "f", "hold_ms": 50}

            rel_moves = [item for item in sidecar.inputs_received if item["op"] == "mouse_move_rel"]
            assert sum(m["dx"] for m in rel_moves) == 40
            assert sum(m["dy"] for m in rel_moves) == -10

            wheels = [item for item in sidecar.inputs_received if item["op"] == "mouse_wheel"]
            assert wheels[0] == {"op": "mouse_wheel", "delta": 120, "ticks": 3, "x": 500, "y": 500}
            assert wheels[1] == {"op": "mouse_wheel", "delta": -120, "ticks": 2, "x": 500, "y": 500}
            assert wheels[2] == {"op": "mouse_wheel", "delta": 120, "ticks": 2, "x": 400, "y": 300}
            assert wheels[3] == {"op": "mouse_wheel", "delta": -120, "ticks": 1, "x": 400, "y": 300}

            # 4. Persistent input_ws transport
            cap.input_transport = "ws"
            assert cap.send_input({"op": "key_press", "key": "q", "hold_ms": 50}) is True
            deadline = time.monotonic() + 2.0
            while not sidecar.input_ws_received and time.monotonic() < deadline:
                time.sleep(0.02)
            assert sidecar.input_ws_received == [{"op": "key_press", "key": "q", "hold_ms": 50}]

            sid = cap.session_id
        finally:
            cap.close()

        assert cap.connected() is False
        assert sid in sidecar.deleted_sessions
    finally:
        sidecar.stop()


def test_native_audio_capture_source_gates_ws_and_triggers_sound_listener_dodge_wav(tmp_path: Path):
    """Verify WS /audio connects ONLY when audio_forwarding=True and fires SoundListener.on_dodge_triggered."""
    dodge_copy = tmp_path / "dodge.wav"
    counter_copy = tmp_path / "counter.wav"
    shutil.copy2(DODGE_WAV, dodge_copy)
    shutil.copy2(COUNTER_WAV, counter_copy)

    wf, sr = load_wav_mono_float32(str(dodge_copy), sr=CAPTURE_SAMPLE_RATE)
    assert sr == CAPTURE_SAMPLE_RATE
    padded_dodge = np.concatenate([np.zeros(4800, dtype=np.float32), wf, np.zeros(9600, dtype=np.float32)])

    # Verify binary packet parsers directly
    pkt = CGMA_MAGIC_BE + struct.pack("<II", 48000, 16) + np.ones(16, dtype="<f4").tobytes()
    parsed_pcm, parsed_sr = parse_cgma_audio(pkt)
    assert parsed_sr == 48000 and parsed_pcm.shape == (16,) and np.allclose(parsed_pcm, 1.0)
    raw_f = _make_test_bgr_frame(16, 8, seed=2)
    fpkt = CGMF_MAGIC_BE + struct.pack("<IIII", 16, 8, 9, CGMF_FORMAT_BGR24) + raw_f.tobytes()
    pf, pw, ph, pseq = parse_cgmf_frame(fpkt)
    assert (pw, ph, pseq) == (16, 8, 9) and np.array_equal(pf, raw_f)

    sidecar = MockCgmWebrtcSidecar(token="audio-tok")
    sidecar.audio_pcm_to_stream = padded_dodge
    sidecar.audio_sample_rate = CAPTURE_SAMPLE_RATE
    sidecar.status_connecting_polls = 0
    sidecar.start()

    cap = NativeStreamCaptureMethod(
        {
            "native_sidecar_url": sidecar.base_url,
            "native_sidecar_token": "audio-tok",
            "account_tag": "audio_acc",
            "audio_capture": True,
        },
        exit_event=threading.Event(),
    )
    listener = None
    try:
        cap.start_session({"gs_ip": "127.0.0.1", "webrtc_port": 10000}, wait_streaming_timeout=3.0)
        assert cap.audio_forwarding is False

        installed = install_hooks(capture_getter=lambda: cap)
        assert installed["nte_sound_capture"] is True

        from src.sound_trigger.SoundListener import SoundListener

        dodge_event = threading.Event()
        listener = SoundListener(
            sample_path=str(dodge_copy),
            counter_attack_sample_path=str(counter_copy),
            threshold=0.13,
            counter_attack_threshold=0.12,
            process_name="native-webrtc",
        )
        listener.on_dodge_triggered = dodge_event.set
        assert listener.start() is True

        # Wait briefly while audio_forwarding=False: sidecar /audio WS MUST NOT connect!
        time.sleep(0.35)
        assert isinstance(listener._capture, NativeStreamAudioCaptureSource)
        assert sidecar.audio_ws_connects == 0
        assert sidecar.audio_ws_active == 0

        # Enable audio forwarding (as SoundCombatContext does on entering combat)
        cap.set_audio_forwarding(True)
        assert dodge_event.wait(timeout=4.0), "SoundListener did not trigger on_dodge_triggered from CGMA dodge.wav!"
        assert sidecar.audio_ws_connects >= 1
        assert listener._capture.chunks_received > 0

        # Disable audio forwarding (as SoundCombatContext does on leaving combat) -> WS closes promptly!
        cap.set_audio_forwarding(False)
        deadline = time.monotonic() + 2.0
        while (sidecar.audio_ws_active > 0 or listener._capture.ws_connected) and time.monotonic() < deadline:
            time.sleep(0.03)
        assert sidecar.audio_ws_active == 0
        assert listener._capture.ws_connected is False
    finally:
        if listener is not None:
            listener.stop()
        uninstall_hooks()
        cap.close()
        sidecar.stop()


def test_runtime_end_to_end_native_mode_no_chromium_and_browser_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Verify HeadlessRuntime native mode runs 100% browserless, aborts on no_playtime, and falls back cleanly."""
    for var in (
        "OKNTE_TRANSPORT_MODE",
        "CGM_TRANSPORT_MODE",
        "OKNTE_NATIVE_SIDECAR_URL",
        "CGM_NATIVE_SIDECAR_URL",
        "OKNTE_NATIVE_SIDECAR_TOKEN",
        "CGM_NATIVE_SIDECAR_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    wanmei = MockWanmeiServer()
    wanmei.queue_polls_before_dispatch = 1
    wanmei.start()

    sidecar = MockCgmWebrtcSidecar(token="rt-tok")
    sidecar.status_connecting_polls = 0
    sidecar.start()

    configs_dir = tmp_path / "configs"
    logs_dir = tmp_path / "logs"
    settings_path = configs_dir / "headless_cloud.json"
    _write_snapshot(configs_dir / "cloud_sessions" / "default.json", uid="10086123")

    try:
        # 1. Native mode enabled + healthy sidecar -> ZERO Chromium launched!
        monkeypatch.setenv("OKNTE_TRANSPORT_MODE", "native")
        monkeypatch.setenv("CGM_NATIVE_SIDECAR_URL", sidecar.base_url)
        monkeypatch.setenv("CGM_NATIVE_SIDECAR_TOKEN", "rt-tok")

        rt = HeadlessRuntime(settings_path=settings_path, configs_dir=configs_dir, logs_dir=logs_dir)
        rt._native_http_client_factory = lambda account_tag, settings: WanmeiCloudHttpClient.from_session_snapshot(
            configs_dir / "cloud_sessions" / f"{account_tag}.json",
            base_url=wanmei.base_url,
        )

        browser_started_calls: list[str] = []
        monkeypatch.setattr(
            rt,
            "ensure_browser_started",
            lambda *a, **kw: browser_started_calls.append("browser"),
        )

        executed_tasks: list[tuple[str, bool, bool]] = []

        class _FakeDM:
            def __init__(self) -> None:
                self.capture_method = None
                self.interaction = None
                self.device_dict = {"browser": {"connected": False}}
                self.config = {}

            def update_browser_device(self) -> None:
                pass

        fake_ok = type("_FakeOK", (), {"device_manager": _FakeDM()})()

        def _fake_ensure_ok() -> Any:
            cap = rt._browser_capture
            assert isinstance(cap, NativeStreamCaptureMethod)
            assert cap.connected() is True
            fake_ok.device_manager.capture_method = cap
            fake_ok.device_manager.interaction = NativeStreamInteraction(cap)
            return fake_ok

        def _fake_exec_task(ok_inst: Any, selector: str | int) -> None:
            dm = ok_inst.device_manager
            frame = dm.capture_method.do_get_frame()
            dm.interaction.send_key("f")
            executed_tasks.append((str(selector), frame is not None, isinstance(dm.interaction, NativeStreamInteraction)))

        monkeypatch.setattr(rt, "ensure_ok_initialized", _fake_ensure_ok)
        monkeypatch.setattr(rt, "_execute_single_ok_task", _fake_exec_task)

        try:
            code = rt.run_tasks_blocking(["DailyRoutineTask"], exit_browser_after=True, notify=False)
            assert code == EXIT_OK
            assert browser_started_calls == []
            assert executed_tasks == [("DailyRoutineTask", True, True)]
            assert len(sidecar.created_payloads) == 1
            assert len(sidecar.deleted_sessions) == 1
            assert rt.task_status["last_result"] == "success"
            assert rt.task_status["cloud_quota"]["remaining_minutes"] == 180
        finally:
            rt.shutdown()

        # 2. no_playtime in native mode -> EXIT_NO_PLAYTIME without creating a sidecar session or browser
        wanmei.user_info_payload = {
            "userId": "10086123",
            "remainedVipDuration": 0,
            "remainedFreeDuration": 0,
            "remainedRechargeDuration": 0,
            "remainedDuration": 0,
        }
        rt_zero = HeadlessRuntime(settings_path=settings_path, configs_dir=configs_dir, logs_dir=logs_dir)
        rt_zero._native_http_client_factory = lambda account_tag, settings: WanmeiCloudHttpClient.from_session_snapshot(
            configs_dir / "cloud_sessions" / f"{account_tag}.json",
            base_url=wanmei.base_url,
        )
        monkeypatch.setattr(
            rt_zero,
            "ensure_browser_started",
            lambda *a, **kw: browser_started_calls.append("browser_zero"),
        )
        try:
            code_zero = rt_zero.run_tasks_blocking(["DailyRoutineTask"], exit_browser_after=True, notify=False)
            assert code_zero == EXIT_NO_PLAYTIME
            assert rt_zero.task_status["last_result"] == "no_playtime"
            assert browser_started_calls == []
            assert len(sidecar.created_payloads) == 1  # No new session created
        finally:
            rt_zero.shutdown()

        # 3. Fallback to browser mode when transport_mode == "browser" (default)
        monkeypatch.setenv("OKNTE_TRANSPORT_MODE", "browser")
        rt_browser = HeadlessRuntime(settings_path=settings_path, configs_dir=configs_dir, logs_dir=logs_dir)
        try:
            mode, url, tok = rt_browser._resolve_effective_transport_mode()
            assert (mode, url, tok) == ("browser", "", "")
        finally:
            rt_browser.shutdown()

        # 4. Fallback to browser mode with WARNING when transport_mode == "native" & sidecar unreachable
        dead_port = _alloc_free_port()
        monkeypatch.setenv("OKNTE_TRANSPORT_MODE", "native")
        monkeypatch.setenv("CGM_NATIVE_SIDECAR_URL", f"http://127.0.0.1:{dead_port}")
        rt_fallback = HeadlessRuntime(settings_path=settings_path, configs_dir=configs_dir, logs_dir=logs_dir)
        try:
            with caplog.at_level(logging.WARNING, logger="headless_cloud.runtime"):
                mode_fb, url_fb, tok_fb = rt_fallback._resolve_effective_transport_mode()
            assert (mode_fb, url_fb, tok_fb) == ("browser", "", "")
            assert any("falling back to browser mode" in rec.getMessage() for rec in caplog.records)
        finally:
            rt_fallback.shutdown()
    finally:
        sidecar.stop()
        wanmei.stop()


def test_hooks_preserve_native_capture_and_route_device_manager_and_task_calls():
    """Verify DeviceManager, BaseNTETask, and OgMixin hooks work with NativeStreamCaptureMethod (no Chromium)."""
    sidecar = MockCgmWebrtcSidecar(token="hook-tok")
    sidecar.status_connecting_polls = 0
    sidecar.start()
    cap = NativeStreamCaptureMethod(
        {
            "native_sidecar_url": sidecar.base_url,
            "native_sidecar_token": "hook-tok",
            "account_tag": "hook_acc",
        },
        exit_event=threading.Event(),
    )
    try:
        cap.start_session({"gs_ip": "127.0.0.1", "webrtc_port": 10000}, wait_streaming_timeout=3.0)
        installed = install_hooks(capture_getter=lambda: cap)
        assert installed["device_manager"] is True
        assert installed["nte_mouse_delta"] is True
        assert installed["nte_foreground"] is True

        from ok.device.DeviceManager import DeviceManager
        from src.tasks.BaseNTETask import BaseNTETask
        from src.tasks.mixin.OgMixin import OgMixin

        dm = DeviceManager.__new__(DeviceManager)
        dm.browser_config = {"url": "https://yh.wanmei.com/cloud/", "resolution": (1920, 1080)}
        dm.device_dict = {}
        dm.config = {"preferred": "browser"}
        dm.capture_method = cap
        dm.interaction = None
        dm.exit_event = threading.Event()
        dm.global_config = {}
        dm.get_preferred_device = lambda: dm.device_dict.get("browser")

        DeviceManager.update_browser_device(dm)
        assert dm.device_dict["browser"]["connected"] is True

        DeviceManager.do_start(dm, notify=False)
        assert dm.capture_method is cap
        assert isinstance(dm.interaction, NativeStreamInteraction)
        assert dm.interaction.capture is cap

        # BaseNTETask.move_mouse_relative and OgMixin foreground hooks route to native capture
        stub_task = type("_StubTask", (), {"sleep": lambda self, _s: None})()
        assert BaseNTETask.move_mouse_relative(stub_task, 25, -15) is True
        assert OgMixin.is_foreground(stub_task) is True
        OgMixin.bring_to_front(stub_task, after_sleep=0)

        rel_moves = [item for item in sidecar.inputs_received if item["op"] == "mouse_move_rel"]
        assert sum(m["dx"] for m in rel_moves) == 25
        assert sum(m["dy"] for m in rel_moves) == -15
    finally:
        uninstall_hooks()
        cap.close()
        sidecar.stop()


def _encrypt_chromium_linux_v10(value: str, host_key: str, *, include_host_sha256: bool = False) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, dklen=16)
    iv = b" " * 16
    raw = value.encode("utf-8")
    if include_host_sha256:
        raw = hashlib.sha256(host_key.encode("utf-8")).digest() + raw
    pad_len = 16 - (len(raw) % 16)
    padded = raw + bytes([pad_len] * pad_len)
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return b"v10" + enc.update(padded) + enc.finalize()


def _create_mock_chromium_cookies_db(
    profile_dir: Path,
    rows: list[tuple[str, str, str, bytes, str, int, int, int]],
    *,
    meta_version: int = 24,
) -> Path:
    db_path = profile_dir / "Default" / "Cookies"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE meta (key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR)")
        conn.execute("INSERT INTO meta (key, value) VALUES ('version', ?)", (str(meta_version),))
        conn.execute(
            """CREATE TABLE cookies (
                host_key TEXT NOT NULL,
                name TEXT NOT NULL,
                value TEXT NOT NULL,
                encrypted_value BLOB NOT NULL,
                path TEXT NOT NULL,
                expires_utc INTEGER NOT NULL,
                is_secure INTEGER NOT NULL,
                is_httponly INTEGER NOT NULL
            )"""
        )
        conn.executemany(
            "INSERT INTO cookies VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_chromium_profile_cookies_fallback_plaintext_v10_and_v24_sha256(tmp_path: Path):
    """Verify Native Mode loads existing Chromium cookies (plaintext + Linux v10 + v24 SHA256 prefix)."""
    future_chrome_us = int((time.time() + 86400.0 + 11644473600.0) * 1_000_000)
    expired_chrome_us = int((time.time() - 3600.0 + 11644473600.0) * 1_000_000)
    uid_b64 = base64.b64encode(b"99887766").decode("ascii")
    show_val = f"{uid_b64}|dXNlcg==|dG9rZW4="

    profile_dir = tmp_path / "profiles" / "acc_chrome"
    _create_mock_chromium_cookies_db(
        profile_dir,
        [
            # Chromium >=130 v10 encrypted with 32-byte SHA256(host_key) prefix
            (
                ".wanmei.com",
                "logon",
                "",
                _encrypt_chromium_linux_v10("secret_logon_v24", ".wanmei.com", include_host_sha256=True),
                "/",
                future_chrome_us,
                1,
                1,
            ),
            # Legacy Linux v10 encrypted without SHA256 prefix
            (
                ".wanmei.com",
                "showLogon",
                "",
                _encrypt_chromium_linux_v10(show_val, ".wanmei.com", include_host_sha256=False),
                "/",
                0,  # session cookie
                1,
                0,
            ),
            # Plaintext wanmei cookie
            ("id.wanmei.com", "JSESSIONID", "plain_jsess_1", b"", "/", future_chrome_us, 1, 1),
            # Expired cookie (must be skipped)
            (".wanmei.com", "expired_tok", "old", b"", "/", expired_chrome_us, 0, 0),
            # Unrelated domain (must be filtered out)
            (".example.com", "other", "val", b"", "/", future_chrome_us, 0, 0),
        ],
        meta_version=24,
    )

    loaded = load_cookies_from_chromium_profile(profile_dir)
    by_name = {c["name"]: c for c in loaded}
    assert set(by_name.keys()) == {"logon", "showLogon", "JSESSIONID"}
    assert by_name["logon"]["value"] == "secret_logon_v24"
    assert by_name["showLogon"]["value"] == show_val
    assert by_name["JSESSIONID"]["value"] == "plain_jsess_1"

    # HeadlessRuntime._build_native_http_client automatically falls back when snapshot JSON is absent!
    configs_dir = tmp_path / "configs"
    logs_dir = tmp_path / "logs"
    rt = HeadlessRuntime(settings_path=configs_dir / "headless_cloud.json", configs_dir=configs_dir, logs_dir=logs_dir)
    try:
        client = rt._build_native_http_client(
            "acc_chrome",
            {"cloud": {"profile_root": str(tmp_path / "profiles")}, "maintenance": {}},
        )
        try:
            assert client.has_auth_cookies() is True
            assert client.uid == "99887766"
            cookie_map = {c.name: c.value for c in client.session.cookies}
            assert cookie_map["logon"] == "secret_logon_v24"
            assert cookie_map["showLogon"] == show_val
        finally:
            client.close()
    finally:
        rt.shutdown()


def test_wanmei_multi_isp_gsip_gsver5_gsport_and_live_quota_fields():
    """Verify multi-ISP gsIp JSON array + getIsp + fallback, gsVer>=5 gsPort override, and live quota parsing."""
    wanmei = MockWanmeiServer()
    wanmei.queue_polls_before_dispatch = 0
    wanmei.isp_response_type = "CUCC"
    wanmei.schedule_payload = {
        "gsIp": json.dumps(
            [
                {"type": "CTCC", "lineIp": "198.51.100.10"},
                {"type": "CUCC", "lineIp": "198.51.100.20"},
            ]
        ),
        "webRtcPort": 19456,
        "gsVer": "5.2.1",
        "gsPort": 29999,
        "codecType": "18",
        "userId": "10086123",
        "gsmToken": "gsm_tok_v5",
        "packedData": "packed_v5",
        "auth": "a5",
        "verify": "v5",
    }
    wanmei.start()
    try:
        uid_b64 = base64.b64encode(b"10086123").decode("ascii")
        cookies = [
            {"name": "showLogon", "value": f"{uid_b64}|u|t", "domain": ".wanmei.com", "path": "/"},
            {"name": "logon", "value": "sec", "domain": ".wanmei.com", "path": "/"},
        ]
        client = WanmeiCloudHttpClient(base_url=wanmei.base_url, cookies=cookies)
        try:
            dispatch = client.acquire_session_dispatch(width=1920, height=1080, poll_interval=0.05)
            welink = dispatch["welink"]
            # Multi-ISP matched CUCC -> 198.51.100.20
            assert welink["gs_ip"] == "198.51.100.20"
            # gsVer 5.2.1 >= 5 -> gsPort 29999 overrides webRtcPort 19456
            assert welink["webrtc_port"] == 29999
            assert welink["gs_port"] == 29999
            assert welink["gs_ver"] == "5.2.1"
            assert welink["gs_url"] == "ws://198.51.100.20:29999"

            # Fallback to first lineIp when getIsp endpoint is unreachable
            dead_port = _alloc_free_port()
            ip_fb, ip_list = client._resolve_welink_gs_ip(
                wanmei.schedule_payload["gsIp"],
                isp_url=f"http://127.0.0.1:{dead_port}",
            )
            assert ip_fb == "198.51.100.10"
            assert len(ip_list) == 2
        finally:
            client.close()
    finally:
        wanmei.stop()

    # Live getUserInfo quota parsing edge cases
    q_vip = parse_wanmei_user_info_quota(
        {"remainedVipDuration": 12, "remainedFreeDuration": 0, "remainedRechargeDuration": 0, "remainedDuration": 0}
    )
    assert q_vip["checked"] is True
    assert q_vip["has_pass"] is True
    assert q_vip["pass_days_left"] == 12
    assert q_vip["can_play"] is True
    assert q_vip["exhausted"] is False

    q_zero = parse_wanmei_user_info_quota(
        {"remainedVipDuration": 0, "remainedFreeDuration": 0, "remainedRechargeDuration": 0, "remainedDuration": 0}
    )
    assert q_zero["checked"] is True
    assert q_zero["has_pass"] is False
    assert q_zero["remaining_minutes"] == 0
    assert q_zero["can_play"] is False
    assert q_zero["exhausted"] is True

    q_free = parse_wanmei_user_info_quota(
        {"remainedVipDuration": 0, "remainedFreeDuration": 45, "remainedRechargeDuration": 15, "remainedDuration": 60}
    )
    assert q_free["checked"] is True
    assert q_free["has_pass"] is False
    assert q_free["free_minutes"] == 45
    assert q_free["paid_minutes"] == 15
    assert q_free["remaining_minutes"] == 60
    assert q_free["can_play"] is True
    assert q_free["exhausted"] is False


def test_browserless_wanmei_login_submit_and_session_inject_save_snapshot(tmp_path: Path):
    """Verify both wanmei_login_submit (no browser) and POST /api/cloudgame/session/inject persist snapshot JSON."""
    from plugins.headless_cloud.server import HeadlessApiService

    configs_dir = tmp_path / "configs"
    logs_dir = tmp_path / "logs"
    rt = HeadlessRuntime(settings_path=configs_dir / "headless_cloud.json", configs_dir=configs_dir, logs_dir=logs_dir)
    try:
        # 1. Browserless wanmei_login_submit saves configs/cloud_sessions/{tag}.json
        uid_b64 = base64.b64encode(b"55667788").decode("ascii")
        fake_cookies = [
            {"name": "showLogon", "value": f"{uid_b64}|u|t", "domain": ".wanmei.com", "path": "/"},
            {"name": "logon", "value": "logon_direct_val", "domain": ".wanmei.com", "path": "/"},
        ]

        class _FakePassportClient:
            def login_by_sms(self, **_kw: Any) -> dict[str, Any]:
                return {
                    "result": {},
                    "cookies": fake_cookies,
                    "cookie_names": ["showLogon", "logon"],
                    "uid": "55667788",
                }

        fake_sess = type(
            "_FakeSess",
            (),
            {
                "client": _FakePassportClient(),
                "cap_ticket": "cap1",
                "expires_at": time.time() + 600.0,
                "is_expired": False,
            },
        )()
        rt.cloud.passport_store._sessions["sid1"] = fake_sess  # type: ignore[assignment]

        res = rt.cloud.wanmei_login_submit(
            session_id="sid1",
            phone="13800138000",
            sms_code="123456",
            cap_ticket="cap1",
            sec_code="sec1",
            account_tag="direct_acc",
            browser_starter=None,
        )
        assert res["ok"] is True
        assert res["stage"] == "logged_in_cookies_ready"
        assert res["snapshot_saved"] is True
        snap_direct = configs_dir / "cloud_sessions" / "direct_acc.json"
        assert snap_direct.is_file()
        client_direct = WanmeiCloudHttpClient.from_session_snapshot(snap_direct)
        try:
            assert client_direct.has_auth_cookies() is True
            assert client_direct.uid == "55667788"
        finally:
            client_direct.close()

        # 2. POST /api/cloudgame/session/inject persists configs/cloud_sessions/{tag}.json
        class _FakeCapture:
            def connected(self) -> bool:
                return True

            def inject_storage_session(self, **_kw: Any) -> dict[str, Any]:
                return {"ok": True}

            def export_storage_state(self) -> dict[str, Any]:
                return {"cookies": fake_cookies, "origins": []}

        rt._browser_capture = _FakeCapture()  # type: ignore[assignment]
        rt.cloud.login_status = lambda: {"ok": True, "logged_in": True, "message": "已登录", "uid": "55667788"}  # type: ignore[method-assign]
        srv = HeadlessApiService(rt, access_token="")
        status_code, body = srv.handle_json(
            "POST",
            "/api/cloudgame/session/inject",
            body={"account_tag": "inject_acc", "cookies": fake_cookies},
        )
        assert status_code == 200
        assert body["success"] is True
        snap_inject = configs_dir / "cloud_sessions" / "inject_acc.json"
        assert snap_inject.is_file()
        client_inject = WanmeiCloudHttpClient.from_session_snapshot(snap_inject)
        try:
            assert client_inject.has_auth_cookies() is True
            assert client_inject.uid == "55667788"
        finally:
            client_inject.close()
    finally:
        rt.shutdown()


def test_native_stream_interaction_click_premove_on_initial_and_repeated_coords():
    """NativeStreamInteraction.click() emits a 1px pre-move on initial/repeated coords and skips it on distinct moves."""
    sent: list[dict[str, Any]] = []

    class _StubCapture:
        width = 1920
        height = 1080

        def send_input(self, payload: dict[str, Any]) -> bool:
            sent.append(dict(payload))
            return True

    inter = NativeStreamInteraction(_StubCapture())  # type: ignore[arg-type]

    # 1. Initial click emits 1px pre-move then mouse_click
    inter.click(893, 60)
    assert sent == [
        {"op": "mouse_move", "x": 892, "y": 59},
        {"op": "mouse_click", "button": "left", "x": 893, "y": 60, "hold_ms": 50},
    ]

    # 2. Moving to distinct coordinates emits mouse_click directly (server already moves from (893,60) -> (1671,941))
    sent.clear()
    inter.click(1671, 941)
    assert sent == [
        {"op": "mouse_click", "button": "left", "x": 1671, "y": 941, "hold_ms": 50},
    ]

    # 3. Repeating identical coordinates emits 1px pre-move again so UE5 receives fresh pointer-delta/hover
    sent.clear()
    inter.click(1671, 941)
    assert sent == [
        {"op": "mouse_move", "x": 1670, "y": 940},
        {"op": "mouse_click", "button": "left", "x": 1671, "y": 941, "hold_ms": 50},
    ]

    # 4. Coordinate-less middle_click centers pointer at (960, 540) instead of corner (1671, 941)
    sent.clear()
    inter.click(-1, -1, key="middle")
    assert sent == [
        {"op": "mouse_click", "button": "middle", "x": 960, "y": 540, "hold_ms": 50},
    ]


def test_wanmei_resolve_native_bitrate_env_and_clamping(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OKNTE_NATIVE_BITRATE", raising=False)
    assert WanmeiCloudHttpClient._resolve_native_bitrate() == 9000
    assert WanmeiCloudHttpClient._resolve_native_bitrate(12000) == 12000
    monkeypatch.setenv("OKNTE_NATIVE_BITRATE", "6500")
    assert WanmeiCloudHttpClient._resolve_native_bitrate() == 6500
    assert WanmeiCloudHttpClient._resolve_native_bitrate(11000) == 11000
    monkeypatch.setenv("OKNTE_NATIVE_BITRATE", "50")
    assert WanmeiCloudHttpClient._resolve_native_bitrate() == 9000
    monkeypatch.setenv("OKNTE_NATIVE_BITRATE", "99999")
    assert WanmeiCloudHttpClient._resolve_native_bitrate() == 9000
    monkeypatch.setenv("OKNTE_NATIVE_BITRATE", "bad")
    assert WanmeiCloudHttpClient._resolve_native_bitrate() == 9000


def test_wanmei_login_submit_native_mode_skips_chromium_and_verifies_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """In native transport mode with no browser connected, wanmei_login_submit verifies via WanmeiCloudHttpClient without starting Chromium."""
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir(parents=True, exist_ok=True)
    rt = HeadlessRuntime(settings_path=configs_dir / "headless_cloud.json", configs_dir=configs_dir, logs_dir=tmp_path / "logs")
    try:
        rt.settings_store.update({"cloud": {"transport_mode": "native"}})

        fake_cookies = [
            {"name": "showLogon", "value": "1", "domain": ".wanmei.com", "path": "/", "expires": -1},
            {"name": "logon", "value": "tok_native", "domain": ".wanmei.com", "path": "/", "expires": -1},
        ]

        class _FakePassportClient:
            def login_by_sms(self, **_kw: Any) -> dict[str, Any]:
                return {
                    "cookies": fake_cookies,
                    "cookie_names": ["showLogon", "logon"],
                    "uid": "99887766",
                }

        class _FakePassportSession:
            session_id = "sid_native"
            cap_ticket = "cap_native"
            client = _FakePassportClient()

        monkeypatch.setattr(rt.cloud.passport_store, "get", lambda sid: _FakePassportSession() if sid == "sid_native" else None)
        removed: list[str] = []
        monkeypatch.setattr(rt.cloud.passport_store, "remove", lambda sid: removed.append(sid))

        class _FakeNativeHttpClient:
            def __init__(self, *, cookies: Any = None, timeout: float = 10.0) -> None:
                self.cookies = cookies
                self.uid = "99887766"
                self.one_uid = "99887766"

            def login(self) -> dict[str, Any]:
                return {"userId": "99887766", "oneToken": "one-tok"}

            def get_user_info(self) -> tuple[dict[str, Any], dict[str, Any]]:
                return {"uid": "99887766"}, {"checked": True, "has_pass": True, "remaining_minutes": 180, "exhausted": False}

            def close(self) -> None:
                pass

        monkeypatch.setattr("plugins.headless_cloud.native_stream.WanmeiCloudHttpClient", _FakeNativeHttpClient)

        browser_started = {"count": 0}
        res = rt.cloud.wanmei_login_submit(
            session_id="sid_native",
            phone="13800138000",
            sms_code="123456",
            cap_ticket="cap_native",
            sec_code="sec_native",
            account_tag="native_acc",
            browser_starter=lambda tag: browser_started.__setitem__("count", browser_started["count"] + 1),
        )
        assert browser_started["count"] == 0
        assert res["ok"] is True
        assert res["logged_in"] is True
        assert res["native_mode"] is True
        assert res["native_verified"] is True
        assert res["snapshot_saved"] is True
        assert res["uid"] == "99887766"
        assert res["cloud_quota"]["has_pass"] is True
        assert removed == ["sid_native"]
        assert (configs_dir / "cloud_sessions" / "native_acc.json").is_file()
    finally:
        rt.shutdown()



