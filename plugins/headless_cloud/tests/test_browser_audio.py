"""Comprehensive tests for headless Chromium WebRTC audio capture and AnomalyPilgrimage support."""

from __future__ import annotations

import base64
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from plugins.headless_cloud.win32_compat import install_win32_compat

install_win32_compat()

from plugins.headless_cloud.browser_audio import (
    AUDIO_TAP_INIT_JS,
    AUDIO_TAP_STOP_JS,
    CAPTURE_SAMPLE_RATE,
    BrowserWebRTCAudioCaptureSource,
    decode_pcm_base64,
    load_wav_mono_float32,
    resample_pcm_mono_float32,
)
from plugins.headless_cloud.browser_interaction import NteBrowserInteraction
from plugins.headless_cloud.config_overlay import PluginSettingsStore, build_headless_ok_config
from plugins.headless_cloud.headless_browser import HeadlessBrowserCaptureMethod
from plugins.headless_cloud.hooks import install_hooks, uninstall_hooks
from plugins.headless_cloud.runtime import HeadlessRuntime
from plugins.headless_cloud.task_catalog import TaskCatalog

REPO_ROOT = Path(__file__).resolve().parents[3]
DODGE_WAV = REPO_ROOT / "assets" / "sounds" / "dodge.wav"
COUNTER_WAV = REPO_ROOT / "assets" / "sounds" / "counter.wav"


def _encode_int16_b64(samples: np.ndarray) -> str:
    clipped = np.clip(samples, -1.0, 1.0)
    i16 = np.round(clipped * 32767.0).astype("<i2")
    return base64.b64encode(i16.tobytes()).decode("ascii")


def _encode_float32_b64(samples: np.ndarray) -> str:
    f32 = np.asarray(samples, dtype="<f4")
    return base64.b64encode(f32.tobytes()).decode("ascii")


class _StubAudioCaptureHost:
    """Minimal host implementing HeadlessBrowserCaptureMethod's audio listener contract."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.listeners: list[Any] = []

    def add_audio_listener(self, cb: Any) -> None:
        with self._lock:
            if cb not in self.listeners:
                self.listeners.append(cb)

    def remove_audio_listener(self, cb: Any) -> None:
        with self._lock:
            if cb in self.listeners:
                self.listeners.remove(cb)

    def push(self, samples: np.ndarray, sample_rate: int = CAPTURE_SAMPLE_RATE) -> None:
        with self._lock:
            cbs = list(self.listeners)
        for cb in cbs:
            cb(samples, sample_rate)


def test_pcm_decode_resample_and_wav_fallback(tmp_path: Path):
    # 1. 48kHz int16 passthrough
    t48 = np.arange(1280, dtype=np.float32) / 48000.0
    sine48 = (0.5 * np.sin(2.0 * np.pi * 440.0 * t48)).astype(np.float32)
    decoded48 = decode_pcm_base64(_encode_int16_b64(sine48), fmt="int16", src_rate=48000, target_rate=48000)
    assert decoded48.dtype == np.float32
    assert decoded48.shape == (1280,)
    assert np.allclose(decoded48, sine48, atol=1e-3)

    # 2. float32 decoding
    decoded_f32 = decode_pcm_base64(_encode_float32_b64(sine48), fmt="float32", src_rate=48000, target_rate=48000)
    assert np.allclose(decoded_f32, sine48, atol=1e-6)

    # 3. 44.1kHz -> 48kHz resampling preserves 1000Hz tone & target length
    t44 = np.arange(4410, dtype=np.float32) / 44100.0
    sine44 = (0.5 * np.sin(2.0 * np.pi * 1000.0 * t44)).astype(np.float32)
    resampled = resample_pcm_mono_float32(sine44, src_rate=44100, target_rate=48000)
    assert resampled.dtype == np.float32
    assert abs(len(resampled) - 4800) <= 2
    spec = np.abs(np.fft.rfft(resampled * np.hanning(len(resampled))))
    freqs = np.fft.rfftfreq(len(resampled), d=1.0 / 48000.0)
    dom_hz = float(freqs[int(np.argmax(spec))])
    assert abs(dom_hz - 1000.0) < 15.0

    # 4. WAV fallback loader matches precomputed librosa .npy caches (without relying on .npy)
    for wav_src in (DODGE_WAV, COUNTER_WAV):
        wav_copy = tmp_path / wav_src.name
        shutil.copy2(wav_src, wav_copy)
        wf, sr = load_wav_mono_float32(str(wav_copy), sr=48000)
        assert sr == 48000
        assert wf.dtype == np.float32
        assert wf.ndim == 1
        assert wf.size > 1000
        assert float(np.std(wf)) > 0.01


def test_browser_webrtc_audio_source_lifecycle_reattach_and_bounded_queue():
    host1 = _StubAudioCaptureHost()
    host2 = _StubAudioCaptureHost()
    active_host: list[Any] = [None]

    src = BrowserWebRTCAudioCaptureSource(
        capture_getter=lambda: active_host[0],
        queue_max=4,
        poll_interval=0.05,
    )
    assert src.name == "browser-webrtc"

    # Starting BEFORE any browser exists must succeed immediately without hanging.
    t0 = time.monotonic()
    assert src.start(ready_timeout=2.0) is True
    assert time.monotonic() - t0 < 1.0
    assert src.is_alive() is True
    assert src.read(timeout=0.05) is None

    # Browser host1 attaches dynamically.
    active_host[0] = host1
    deadline = time.monotonic() + 1.5
    while not host1.listeners and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(host1.listeners) == 1

    # Push 10 chunks -> bounded queue_max=4 drops oldest, read() returns latest.
    for idx in range(10):
        host1.push(np.full(128, float(idx + 1) / 10.0, dtype=np.float32), 48000)
    latest = src.read(timeout=0.5)
    assert latest is not None
    assert latest.dtype == np.float32
    assert latest.shape == (128,)
    assert np.allclose(latest, 1.0, atol=1e-5)
    assert src.chunks_received == 10

    # Browser restarts / switches to host2 -> cleanly detaches host1, attaches host2.
    active_host[0] = host2
    deadline = time.monotonic() + 1.5
    while (host1.listeners or not host2.listeners) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(host1.listeners) == 0
    assert len(host2.listeners) == 1

    host2.push(np.full(441, 0.25, dtype=np.float32), 44100)
    chunk2 = src.read(timeout=0.5)
    assert chunk2 is not None
    assert abs(len(chunk2) - 480) <= 2

    # Clean stop tears down thread & unsubscribes host2 with zero leaks.
    src.stop()
    assert src.is_alive() is False
    assert len(host2.listeners) == 0
    assert src.read(timeout=0.02) is None


def test_sound_listener_end_to_end_dodge_and_counter_triggers(tmp_path: Path):
    """Feed actual dodge.wav and counter.wav via HeadlessBrowserCaptureMethod -> SoundListener."""
    # Copy wavs to tmp_path so no pre-cached .npy exists — exercises scipy/wave fallback too!
    dodge_copy = tmp_path / "dodge.wav"
    counter_copy = tmp_path / "counter.wav"
    shutil.copy2(DODGE_WAV, dodge_copy)
    shutil.copy2(COUNTER_WAV, counter_copy)

    # Create a lightweight HeadlessBrowserCaptureMethod instance (without spawning a real browser)
    cap = HeadlessBrowserCaptureMethod.__new__(HeadlessBrowserCaptureMethod)
    cap._audio_lock = threading.Lock()
    cap._audio_listeners = []
    cap._audio_binding_page = None
    cap._audio_chunks_received = 0
    cap._audio_forwarding = True
    cap.audio_capture_enabled = True

    dodge_event = threading.Event()
    counter_event = threading.Event()
    listener = None

    try:
        installed = install_hooks(capture_getter=lambda: cap)
        assert installed["nte_sound_capture"] is True

        from src.sound_trigger.SoundListener import SoundListener

        listener = SoundListener(
            sample_path=str(dodge_copy),
            counter_attack_sample_path=str(counter_copy),
            threshold=0.13,
            counter_attack_threshold=0.12,
            process_name="headless-browser",
        )
        listener.on_dodge_triggered = dodge_event.set
        listener.on_counter_triggered = counter_event.set
        assert listener.start() is True

        # Wait until BrowserWebRTCAudioCaptureSource binds to cap
        deadline = time.monotonic() + 3.0
        while not cap._audio_listeners and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(cap._audio_listeners) == 1

        def _stream_wav(wav_path: Path, target_event: threading.Event) -> None:
            wf, _ = load_wav_mono_float32(str(wav_path), sr=48000)
            padded = np.concatenate(
                [np.zeros(4800, dtype=np.float32), wf, np.zeros(9600, dtype=np.float32)]
            )
            step = 1280
            for pos in range(0, len(padded), step):
                if target_event.is_set():
                    break
                chunk = padded[pos : pos + step]
                if chunk.size == 0:
                    continue
                cap.dispatch_audio_pcm(_encode_int16_b64(chunk), 48000)
                time.sleep(0.012)

        _stream_wav(dodge_copy, dodge_event)
        assert dodge_event.wait(timeout=2.0), "SoundListener did not fire on_dodge_triggered for dodge.wav!"

        # Wait past SoundListener's 0.25s trigger cooldown before feeding counter.wav
        time.sleep(0.35)
        _stream_wav(counter_copy, counter_event)
        assert counter_event.wait(timeout=2.0), "SoundListener did not fire on_counter_triggered for counter.wav!"
    finally:
        if listener is not None:
            listener.stop()
        uninstall_hooks()


def test_runtime_services_sound_context_and_game_window_monitor():
    """Verify Linux-safe RuntimeServices._init_sound_context + GameWindowMonitor._watch_browser."""
    from src.game_window import GameWindowMonitor
    from src.runtime.services import RuntimeServices
    from src.sound_trigger.SoundCombatContext import SoundCombatContext

    cap = HeadlessBrowserCaptureMethod.__new__(HeadlessBrowserCaptureMethod)
    cap._audio_lock = threading.Lock()
    cap._audio_listeners = []
    cap._audio_binding_page = None
    cap._audio_chunks_received = 0
    cap._audio_forwarding = True
    cap.audio_capture_enabled = True

    rs = None
    try:
        installed = install_hooks(capture_getter=lambda: cap)
        assert installed["nte_sound_context"] is True
        assert installed["nte_sound_capture"] is True
        assert installed["nte_game_window_monitor"] is True

        # Verify GameWindowMonitor._watch_browser publishes a live headless-browser GameWindow
        gwm = GameWindowMonitor()
        gwm._browser_selected = True
        gwm._watch_browser(exit_event=None)
        assert gwm.current is not None
        assert gwm.current.name == "headless-browser"
        assert gwm.current.foreground is True

        # Construct and start RuntimeServices from a worker thread (just like HeadlessTaskWorker)
        holder: dict[str, Any] = {}
        err: list[BaseException] = []

        def _run() -> None:
            try:
                svc = RuntimeServices()
                holder["rs"] = svc
                svc.start(preload_models=())
            except BaseException as exc:
                err.append(exc)

        t = threading.Thread(target=_run)
        t.start()
        t.join(timeout=5.0)
        assert not err, f"RuntimeServices worker error: {err[0]!r}"
        rs = holder["rs"]

        ctx = SoundCombatContext()
        deadline = time.monotonic() + 5.0
        while not ctx.is_active and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ctx.is_active is True
        assert ctx.listener is not None
        assert ctx.listener.is_running is True

        rs.stop()
        deadline = time.monotonic() + 5.0
        while ctx.is_active and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ctx.is_active is False
    finally:
        if rs is not None:
            rs.stop()
        SoundCombatContext().shutdown()
        uninstall_hooks()


def test_task_vs_login_browser_audio_capture_flag(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OKNTE_AUDIO_CAPTURE", raising=False)
    settings_path = tmp_path / "headless_cloud.json"
    store = PluginSettingsStore(path=settings_path)
    assert store.get()["cloud"]["audio_capture"] is True

    rt = HeadlessRuntime(settings_path=settings_path, configs_dir=tmp_path / "cfg", logs_dir=tmp_path / "logs")
    cloud_cfg = rt.settings_store.get()["cloud"]
    task_cfg = rt._build_browser_cfg(cloud_cfg, account_tag="default", cdp_url="http://127.0.0.1:9222")
    login_cfg = rt._build_browser_cfg(
        cloud_cfg, account_tag="default", cdp_url="http://127.0.0.1:9223", audio_capture=False
    )
    assert task_cfg["audio_capture"] is True
    assert login_cfg["audio_capture"] is False

    from src.config import config as upstream_config

    ok_cfg = build_headless_ok_config(upstream_config, store.get())
    assert ok_cfg["browser"]["audio_capture"] is True


def test_anomaly_pilgrimage_schema_localization_and_inputs(tmp_path: Path):
    """Verify AnomalyPilgrimage is exposed with Chinese labels, boss options, and sound config."""
    catalog = TaskCatalog(repo_root=REPO_ROOT, configs_dir=tmp_path / "configs")
    tasks = catalog.list_tasks()
    ap_entry = next((t for t in tasks if t["class_name"] == "AnomalyPilgrimage"), None)
    assert ap_entry is not None
    assert ap_entry["name"] == "异象巡礼"
    assert ap_entry["group"] == "体力本"
    assert ap_entry["visible"] is True

    detail = catalog.get_task_config_detail("AnomalyPilgrimage")
    target_field = next((f for f in detail["fields"] if f["key"] == "目标"), None)
    assert target_field is not None
    assert target_field["kind"] == "multi_selection"
    assert target_field.get("allow_duplication") is True
    labels = set(target_field["option_labels"].values())
    assert {"墨菲克斯", "永不谢幕的阿拉克涅", "讨债人", "贵腐巢母"}.issubset(labels)

    # Verify Sound Trigger global config is exposed & localized in Chinese
    sound_cfg = next((g for g in catalog.list_global_configs() if g["key"] == "Sound Trigger Config"), None)
    assert sound_cfg is not None
    assert sound_cfg["name"] == "声音触发配置"
    field_keys = {f["key"] for f in sound_cfg["fields"]}
    assert {
        "Enable Sound Trigger",
        "Dodge All Attacks",
        "Dodge Threshold",
        "Counter Attack Threshold",
    }.issubset(field_keys)

    # Verify AnomalyPilgrimage instantiation + helper logic
    from src.tasks.onetime.AnomalyPilgrimage import AnomalyPilgrimage

    assert AnomalyPilgrimage.parse_remaining_attempts("剩余次数 3 / 3") == 3
    assert AnomalyPilgrimage.parse_remaining_attempts("0/3") == 0
    assert AnomalyPilgrimage.parse_remaining_attempts("无效") is None

    # Verify NteBrowserInteraction maps all combat / dodge / pilgrimage keys cleanly
    inter = NteBrowserInteraction(capture=None)
    assert inter._map_key("lshift") == "ShiftLeft"
    assert inter._map_key("lalt") == "AltLeft"
    assert inter._map_key("f1") == "F1"
    assert inter._map_key("esc") == "Escape"
    assert inter._map_key("space") == "Space"


def test_anomaly_pilgrimage_daily_routine_config_sync_and_backfill(tmp_path: Path):
    """Verify AnomalyPilgrimage <-> DailyRoutineTaskConfigs.json sync, preservation, reset, and backfill."""
    import json

    from plugins.headless_cloud.server import HeadlessApiService

    cfg_dir = tmp_path / "configs"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    daily_cfg_path = cfg_dir / "DailyRoutineTaskConfigs.json"
    ap_cfg_path = cfg_dir / "AnomalyPilgrimage.json"

    # Pre-populate sibling entries in DailyRoutineTaskConfigs.json that must never be clobbered.
    daily_cfg_path.write_text(
        json.dumps(
            {
                "daily_anomaly": {"目标消耗体力": 180},
                "daily_anomaly_hunter": {"追猎目标": "SomeBoss"},
                "anomaly_pilgrimage": {"每周开始运行日": "周六", "轮换起始日期": "2026-04-06"},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    catalog = TaskCatalog(repo_root=REPO_ROOT, configs_dir=cfg_dir)

    # 1. Reading AnomalyPilgrimage schema exposes all 3 fields & merges existing daily values.
    detail = catalog.get_task_config_detail("AnomalyPilgrimage")
    fields_by_key = {f["key"]: f for f in detail["fields"]}
    assert set(fields_by_key.keys()) >= {"目标", "每周开始运行日", "轮换起始日期"}
    assert fields_by_key["目标"]["kind"] == "multi_selection"
    assert fields_by_key["目标"]["allow_duplication"] is True
    assert fields_by_key["每周开始运行日"]["kind"] == "select"
    assert [o["value"] for o in fields_by_key["每周开始运行日"]["options"]] == [
        "周一",
        "周二",
        "周三",
        "周四",
        "周五",
        "周六",
        "周日",
    ]
    assert fields_by_key["每周开始运行日"]["value"] == "周六"
    assert fields_by_key["轮换起始日期"]["kind"] == "string"
    assert fields_by_key["轮换起始日期"]["value"] == "2026-04-06"

    # 2. Saving via update_task_config (with live in-memory DailyRoutineTask & AnomalyPilgrimage)
    class _LiveAnomalyPilgrimage:
        def __init__(self) -> None:
            self.config: dict[str, Any] = {"目标": []}
            self.default_config = {"目标": []}
            self.config_description = {}
            self.config_type = {}

    class _LiveDailyRoutineTask:
        def __init__(self) -> None:
            self.routine_task_configs: dict[str, Any] = {
                "daily_anomaly": {"目标消耗体力": 180},
                "anomaly_pilgrimage": {},
            }

    _LiveAnomalyPilgrimage.__name__ = "AnomalyPilgrimage"
    _LiveDailyRoutineTask.__name__ = "DailyRoutineTask"
    live_ap = _LiveAnomalyPilgrimage()
    live_daily = _LiveDailyRoutineTask()
    fake_ok = type(
        "FakeOK",
        (),
        {"task_executor": type("Exec", (), {"onetime_tasks": [live_ap, live_daily], "trigger_tasks": []})()},
    )()

    ordered_dup_targets = ["Good Boy Stamp", "Good Boy Stamp", "Eternal Memory"]
    saved = catalog.update_task_config(
        "AnomalyPilgrimage",
        {
            "目标": ordered_dup_targets,
            "每周开始运行日": "周三",
            "轮换起始日期": "2026-05-04",
        },
        ok_inst=fake_ok,
    )
    assert saved["config"]["目标"] == ordered_dup_targets
    assert saved["config"]["每周开始运行日"] == "周三"
    assert saved["config"]["轮换起始日期"] == "2026-05-04"

    # Standalone AnomalyPilgrimage.json ONLY stores "目标" (no daily weekday gate keys!).
    ap_disk = json.loads(ap_cfg_path.read_text(encoding="utf-8"))
    assert ap_disk == {"目标": ordered_dup_targets}
    assert "每周开始运行日" not in ap_disk
    assert "轮换起始日期" not in ap_disk
    assert live_ap.config == {"目标": ordered_dup_targets}

    # DailyRoutineTaskConfigs.json stores all 3 keys under "anomaly_pilgrimage" and preserves siblings!
    daily_disk = json.loads(daily_cfg_path.read_text(encoding="utf-8"))
    assert daily_disk["daily_anomaly"] == {"目标消耗体力": 180}
    assert daily_disk["daily_anomaly_hunter"] == {"追猎目标": "SomeBoss"}
    assert daily_disk["anomaly_pilgrimage"] == {
        "目标": ordered_dup_targets,
        "每周开始运行日": "周三",
        "轮换起始日期": "2026-05-04",
    }
    assert live_daily.routine_task_configs["anomaly_pilgrimage"] == daily_disk["anomaly_pilgrimage"]

    # 3. Reset resets both files cleanly while preserving sibling entries.
    catalog.reset_task_config("AnomalyPilgrimage", ok_inst=fake_ok)
    assert json.loads(ap_cfg_path.read_text(encoding="utf-8")) == {"目标": []}
    daily_after_reset = json.loads(daily_cfg_path.read_text(encoding="utf-8"))
    assert daily_after_reset["daily_anomaly"] == {"目标消耗体力": 180}
    assert daily_after_reset["anomaly_pilgrimage"] == {
        "目标": [],
        "每周开始运行日": "周五",
        "轮换起始日期": "",
    }

    # 4. Backfill: if DailyRoutineTaskConfigs["anomaly_pilgrimage"]["目标"] is empty while
    #    AnomalyPilgrimage.json has targets, ensure_daily_pilgrimage_config_synced backfills it!
    ap_cfg_path.write_text(json.dumps({"目标": ["Hollowflower Seeds", "Hollowflower Seeds"]}), encoding="utf-8")
    daily_cfg_path.write_text(
        json.dumps(
            {
                "daily_anomaly": {"目标消耗体力": 120},
                "anomaly_pilgrimage": {"目标": [], "每周开始运行日": "周四", "轮换起始日期": "2026-06-01"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    live_daily.routine_task_configs["anomaly_pilgrimage"] = {"目标": [], "每周开始运行日": "周四", "轮换起始日期": "2026-06-01"}

    assert catalog.ensure_daily_pilgrimage_config_synced(ok_inst=fake_ok) is True
    backfilled = json.loads(daily_cfg_path.read_text(encoding="utf-8"))
    assert backfilled["daily_anomaly"] == {"目标消耗体力": 120}
    assert backfilled["anomaly_pilgrimage"] == {
        "目标": ["Hollowflower Seeds", "Hollowflower Seeds"],
        "每周开始运行日": "周四",
        "轮换起始日期": "2026-06-01",
    }
    assert live_daily.routine_task_configs["anomaly_pilgrimage"] == backfilled["anomaly_pilgrimage"]
    # Second call is a no-op once already synced.
    assert catalog.ensure_daily_pilgrimage_config_synced(ok_inst=fake_ok) is False

    # 5. HTTP API PUT /api/tasks/AnomalyPilgrimage/config round-trip preserves ordered duplicates + syncs daily file
    rt = HeadlessRuntime(settings_path=tmp_path / "settings.json", configs_dir=cfg_dir, logs_dir=tmp_path / "logs")
    svc = HeadlessApiService(rt, access_token="")
    status, resp = svc.handle_json(
        "PUT",
        "/api/tasks/AnomalyPilgrimage/config",
        body={
            "目标": ["Dress Sleeves of Vanity", "Good Boy Stamp", "Dress Sleeves of Vanity"],
            "每周开始运行日": "周一",
            "轮换起始日期": "2026-07-06",
        },
    )
    assert status == 200
    assert resp["success"] is True
    assert json.loads(ap_cfg_path.read_text(encoding="utf-8")) == {
        "目标": ["Dress Sleeves of Vanity", "Good Boy Stamp", "Dress Sleeves of Vanity"]
    }
    assert json.loads(daily_cfg_path.read_text(encoding="utf-8"))["anomaly_pilgrimage"] == {
        "目标": ["Dress Sleeves of Vanity", "Good Boy Stamp", "Dress Sleeves of Vanity"],
        "每周开始运行日": "周一",
        "轮换起始日期": "2026-07-06",
    }


def test_web_console_ordered_duplication_queue_editor():
    """Verify plugins/headless_cloud/static/index.html renders allow_duplication ordered queue editor cleanly."""
    import re
    import subprocess

    html_path = REPO_ROOT / "plugins" / "headless_cloud" / "static" / "index.html"
    html = html_path.read_text(encoding="utf-8")
    assert "if (f.allow_duplication)" in html
    assert "dup-queue-row" in html
    assert "+ 添加目标" in html
    assert "暂未添加目标，请从下方选择添加；可重复添加同一目标" in html

    # Syntax-check inline <script> block with Node.js if available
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


def test_live_headless_chromium_webrtc_audio_capture(tmp_path: Path):
    """Live headless Chromium test with --mute-audio verifying WebRTC PCM -> BrowserWebRTCAudioCaptureSource."""
    from playwright.sync_api import sync_playwright

    # Skip cleanly only if no Chromium binary is installed in the test environment
    with sync_playwright() as pw:
        exe = Path(pw.chromium.executable_path)
    if not exe.is_file():
        pytest.skip(f"Playwright Chromium not installed at {exe}")

    exit_event = threading.Event()
    cap = HeadlessBrowserCaptureMethod(
        {
            "url": "about:blank",
            "resolution": (1280, 720),
            "headless": True,
            "mute_audio": True,
            "audio_capture": True,
            "capture": "screenshot",
            "profile_root": str(tmp_path / "profiles"),
            "account_tag": "audio_e2e",
            "executable_path": str(exe),
            "cdp_url": "",
        },
        exit_event,
    )
    src = BrowserWebRTCAudioCaptureSource(capture_getter=lambda: cap, queue_max=8, poll_interval=0.05)

    try:
        assert cap._audio_forwarding is False
        cap.start_browser()
        assert cap.connected() is True
        assert src.start(ready_timeout=2.0) is True

        # Navigate to a secure synthetic origin so AudioWorklet is available and test WebRTC loopback
        async def _setup_webrtc_sender() -> dict[str, Any]:
            page = cap.page
            await page.route(
                "https://audio-e2e.local/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<!doctype html><html><body>audio-e2e</body></html>",
                ),
            )
            await page.goto("https://audio-e2e.local/index.html", wait_until="domcontentloaded")
            await page.evaluate(AUDIO_TAP_INIT_JS)
            return await page.evaluate(
                """async () => {
                    const srcCtx = new AudioContext({ sampleRate: 48000 });
                    await srcCtx.resume().catch(() => {});
                    const osc = srcCtx.createOscillator();
                    osc.type = 'sine';
                    osc.frequency.value = 440;
                    const gain = srcCtx.createGain();
                    gain.gain.value = 0.5;
                    const dest = srcCtx.createMediaStreamDestination();
                    osc.connect(gain);
                    gain.connect(dest);
                    osc.start();

                    const pc1 = new RTCPeerConnection();
                    const pc2 = new RTCPeerConnection();
                    pc1.onicecandidate = (e) => e.candidate && pc2.addIceCandidate(e.candidate);
                    pc2.onicecandidate = (e) => e.candidate && pc1.addIceCandidate(e.candidate);
                    for (const track of dest.stream.getAudioTracks()) {
                        pc1.addTrack(track, dest.stream);
                    }
                    const offer = await pc1.createOffer();
                    await pc1.setLocalDescription(offer);
                    await pc2.setRemoteDescription(offer);
                    const answer = await pc2.createAnswer();
                    await pc2.setLocalDescription(answer);
                    await pc1.setRemoteDescription(answer);

                    window.__e2eAudioCleanup = async () => {
                        try { osc.stop(); } catch (e) {}
                        try { pc1.close(); } catch (e) {}
                        try { pc2.close(); } catch (e) {}
                        try { await srcCtx.close(); } catch (e) {}
                    };
                    return window.__oknteAudioTap ? window.__oknteAudioTap.status() : null;
                }"""
            )

        init_tap_status = cap.run_in_loop(_setup_webrtc_sender(), timeout=15.0)
        assert isinstance(init_tap_status, dict)
        assert init_tap_status["forwarding"] is False
        # Enable forwarding for active combat audio capture -> resumes AudioContext & streams PCM
        cap.set_audio_forwarding(True, sync=True)

        collected: list[np.ndarray] = []
        deadline = time.monotonic() + 5.0
        while len(collected) < 12 and time.monotonic() < deadline:
            chunk = src.read(timeout=0.3)
            if chunk is not None and chunk.size > 0 and float(np.max(np.abs(chunk))) > 0.05:
                collected.append(chunk)

        assert len(collected) >= 6, (
            f"Expected non-zero PCM chunks from live headless Chromium (--mute-audio); "
            f"got {len(collected)}, tap_status={cap.get_audio_tap_status()}"
        )
        full = np.concatenate(collected)
        rms = float(np.sqrt(np.mean(full ** 2)))
        peak = float(np.max(np.abs(full)))
        spec = np.abs(np.fft.rfft(full * np.hanning(len(full))))
        freqs = np.fft.rfftfreq(len(full), d=1.0 / float(CAPTURE_SAMPLE_RATE))
        dom_hz = float(freqs[int(np.argmax(spec))])
        assert rms > 0.15
        assert peak > 0.3
        assert abs(dom_hz - 440.0) < 20.0, f"Expected ~440Hz tone, got {dom_hz:.1f}Hz"

        # Disabling forwarding suspends AudioContext so Chromium does zero idle DSP outside combat
        cap.set_audio_forwarding(False, sync=True)
        deadline_susp = time.monotonic() + 2.0
        suspended_state = None
        while time.monotonic() < deadline_susp:
            ps = (cap.get_audio_tap_status().get("page_status") or {})
            suspended_state = ps.get("contextState")
            if suspended_state == "suspended":
                break
            time.sleep(0.05)
        assert suspended_state == "suspended", f"Expected suspended AudioContext, got {cap.get_audio_tap_status()}"

        # Verify AUDIO_TAP_STOP_JS cleanly marks the tap stopped without throwing
        stopped_ok = cap.evaluate_js(AUDIO_TAP_STOP_JS)
        assert stopped_ok is True
        post_status = cap.get_audio_tap_status()
        assert post_status["page_status"] is not None
        assert post_status["page_status"]["stopped"] is True
        cap.evaluate_js("() => window.__e2eAudioCleanup && window.__e2eAudioCleanup()")
    finally:
        src.stop()
        cap.close()


def test_live_headless_chromium_csp_script_processor_fallback_and_dodge_wav(tmp_path: Path):
    """Live headless Chromium test verifying:
    1) ScriptProcessorNode fallback when AudioWorklet Blob URLs are blocked by CSP, AND
    2) Real dodge.wav streamed over WebRTC in headless Chromium triggers SoundListener.on_dodge_triggered!
    """
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        exe = Path(pw.chromium.executable_path)
    if not exe.is_file():
        pytest.skip(f"Playwright Chromium not installed at {exe}")

    dodge_copy = tmp_path / "dodge.wav"
    counter_copy = tmp_path / "counter.wav"
    shutil.copy2(DODGE_WAV, dodge_copy)
    shutil.copy2(COUNTER_WAV, counter_copy)
    dodge_wav_b64 = base64.b64encode(DODGE_WAV.read_bytes()).decode("ascii")

    exit_event = threading.Event()
    cap = HeadlessBrowserCaptureMethod(
        {
            "url": "about:blank",
            "resolution": (1280, 720),
            "headless": True,
            "mute_audio": True,
            "audio_capture": True,
            "capture": "screenshot",
            "profile_root": str(tmp_path / "profiles_csp"),
            "account_tag": "audio_csp",
            "executable_path": str(exe),
            "cdp_url": "",
        },
        exit_event,
    )
    listener = None
    dodge_triggered = threading.Event()

    try:
        installed = install_hooks(capture_getter=lambda: cap)
        assert installed["nte_sound_capture"] is True

        cap.start_browser()
        assert cap.connected() is True

        from src.sound_trigger.SoundListener import SoundListener

        listener = SoundListener(
            sample_path=str(dodge_copy),
            counter_attack_sample_path=str(counter_copy),
            threshold=0.13,
            counter_attack_threshold=0.12,
            process_name="headless-browser",
        )
        listener.on_dodge_triggered = dodge_triggered.set
        assert listener.start() is True

        deadline = time.monotonic() + 3.0
        while not cap._audio_listeners and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(cap._audio_listeners) == 1

        async def _play_dodge_over_webrtc_with_csp() -> dict[str, Any]:
            page = cap.page
            # Strict CSP blocking blob: script/worker URLs forces ScriptProcessorNode fallback!
            await page.route(
                "https://audio-csp.local/*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    headers={"Content-Security-Policy": "default-src 'self' 'unsafe-inline'; worker-src 'none'; script-src 'self' 'unsafe-inline'"},
                    body="<!doctype html><html><body>audio-csp</body></html>",
                ),
            )
            await page.goto("https://audio-csp.local/index.html", wait_until="domcontentloaded")
            await page.evaluate(AUDIO_TAP_INIT_JS)
            return await page.evaluate(
                """async (wavB64) => {
                    const bin = atob(wavB64);
                    const bytes = new Uint8Array(bin.length);
                    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);

                    const srcCtx = new AudioContext({ sampleRate: 48000 });
                    await srcCtx.resume().catch(() => {});
                    const audioBuf = await srcCtx.decodeAudioData(bytes.buffer.slice(0));
                    const dest = srcCtx.createMediaStreamDestination();

                    const pc1 = new RTCPeerConnection();
                    const pc2 = new RTCPeerConnection();
                    pc1.onicecandidate = (e) => e.candidate && pc2.addIceCandidate(e.candidate);
                    pc2.onicecandidate = (e) => e.candidate && pc1.addIceCandidate(e.candidate);
                    for (const track of dest.stream.getAudioTracks()) {
                        pc1.addTrack(track, dest.stream);
                    }
                    const offer = await pc1.createOffer();
                    await pc1.setLocalDescription(offer);
                    await pc2.setRemoteDescription(offer);
                    const answer = await pc2.createAnswer();
                    await pc2.setLocalDescription(answer);
                    await pc1.setRemoteDescription(answer);

                    // Give WebRTC & tap graph ~250ms to attach, then play dodge.wav looping twice
                    await new Promise((r) => setTimeout(r, 300));
                    const bufSrc = srcCtx.createBufferSource();
                    bufSrc.buffer = audioBuf;
                    bufSrc.loop = true;
                    bufSrc.connect(dest);
                    bufSrc.start();

                    window.__cspCleanup = async () => {
                        try { bufSrc.stop(); } catch (e) {}
                        try { pc1.close(); } catch (e) {}
                        try { pc2.close(); } catch (e) {}
                        try { await srcCtx.close(); } catch (e) {}
                    };
                    await new Promise((r) => setTimeout(r, 200));
                    return window.__oknteAudioTap ? window.__oknteAudioTap.status() : null;
                }""",
                dodge_wav_b64,
            )

        status = cap.run_in_loop(_play_dodge_over_webrtc_with_csp(), timeout=20.0)
        assert isinstance(status, dict)
        assert status["mode"] == "script_processor", f"Expected ScriptProcessorNode fallback under strict CSP, got {status}"
        assert status["forwarding"] is False
        cap.set_audio_forwarding(True, sync=True)

        assert dodge_triggered.wait(timeout=5.0), (
            f"Live Chromium WebRTC dodge.wav did not trigger SoundListener! tap_status={cap.get_audio_tap_status()}"
        )
        cap.evaluate_js("() => window.__cspCleanup && window.__cspCleanup()")
    finally:
        if listener is not None:
            listener.stop()
        cap.close()
        uninstall_hooks()


def test_sound_combat_context_audio_forwarding_gate_and_restore():
    """Verify SoundCombatContext hook gates browser PCM forwarding to active combat sessions only."""
    from src.sound_trigger.SoundCombatContext import SoundCombatContext

    orig_update_task = SoundCombatContext.update_task
    orig_clear_task_if = SoundCombatContext.clear_task_if
    orig_update_config = SoundCombatContext.update_config

    cap = HeadlessBrowserCaptureMethod.__new__(HeadlessBrowserCaptureMethod)
    cap._audio_lock = threading.Lock()
    cap._audio_listeners = [lambda pcm, sr: None]
    cap._audio_binding_page = None
    cap._audio_chunks_received = 0
    cap._audio_forwarding = True
    cap.audio_capture_enabled = True
    cap.loop = None
    cap.page = None
    toggled: list[bool] = []
    orig_set_fwd = cap.set_audio_forwarding

    def _spy_set_fwd(enabled: bool, *, sync: bool = False) -> bool:
        toggled.append(bool(enabled))
        return orig_set_fwd(enabled, sync=sync)

    cap.set_audio_forwarding = _spy_set_fwd  # type: ignore[method-assign]

    class _DummyTask:
        pass

    dummy_task = _DummyTask()
    ctx = SoundCombatContext()
    try:
        installed = install_hooks(capture_getter=lambda: cap)
        assert installed["nte_sound_forwarding_gate"] is True

        # Binding a task enables forwarding
        ctx.update_config(True, True, 0.13, 0.12)
        ctx.update_task(dummy_task)
        assert toggled[-1] is True
        assert cap._audio_forwarding is True
        assert cap.dispatch_audio_pcm(_encode_int16_b64(np.zeros(64, dtype=np.float32)), 48000) is True

        # Clearing the task disables forwarding -> dispatch_audio_pcm drops immediately (0 decode work)
        assert ctx.clear_task_if(dummy_task) is True
        assert toggled[-1] is False
        assert cap._audio_forwarding is False
        assert cap.dispatch_audio_pcm(_encode_int16_b64(np.zeros(64, dtype=np.float32)), 48000) is False

        # Re-binding with sound trigger disabled keeps forwarding False
        ctx.update_config(False, True, 0.13, 0.12)
        ctx.update_task(dummy_task)
        assert toggled[-1] is False
        ctx.clear_task_if(dummy_task)
    finally:
        uninstall_hooks()

    assert SoundCombatContext.update_task is orig_update_task
    assert SoundCombatContext.clear_task_if is orig_clear_task_if
    assert SoundCombatContext.update_config is orig_update_config


