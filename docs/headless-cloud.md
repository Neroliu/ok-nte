# OK-NTE Headless 云游戏插件使用指南

本插件以 **零侵入方式** 为 `ok-nte`（《异环》自动化）增加 Headless 无头云游戏支持（对接官方网页版《异环云游戏》 `https://yh.wanmei.com/cloud/`），**不修改任何上游文件**，不影响每日自动同步上游 `main`，也不影响原版 `main.py` 桌面端。

## 1. 功能特性

- **全平台无头云游戏**：支持 Linux / Docker 与 Windows 无头运行，兼容 `CloudGameManager` 共享外部 Chromium CDP（`OKNTE_CDP_URL` + `OKNTE_PROFILE_ROOT`）。
- **1920×1080 高帧率 WebRTC 抓帧**：针对《异环云游戏》Welink 视频节点（`#gameVideo #WelinkGameVideo` / `#gameVideo video`）优先检测并过滤静默保活视频，满足 `ok-nte` 最低 `1920×1080` 分辨率要求。
- **异环专用无头兼容层**：提供 Win32 / `comtypes` / `sounddevice` / `librosa` / PySide6 / qfluentwidgets 无头 stub、`ok-script 3.x` Linux `INPUT/MOUSEINPUT/SendInput` 补丁，以及 `NteBrowserInteraction` 与 `BaseNTETask.move_mouse_relative` Hook。
- **双模式完美世界通行证短信登录 + 节点与弹窗自动处理**：
  - **模式一（推荐，参考 `NTEUID`）**：通过 `/api/cloudgame/login/wanmei/{prepare,sms/send,submit}` 与 Web 控制台内置官方 `WanmeiCaptcha` 组件，在用户浏览器中完成原生流畅的人机验证并直连 `https://id.wanmei.com` 完成短信登录，自动将 `.wanmei.com` 登录 Cookie 注入无头 Chromium 并持久化。
  - **模式二（兼容 `OK-WW` / `CloudGameUID`）**：保留完整 `/api/cloudgame/login/*` 浏览器弹窗分步接口（支持 `drag` / `clicks` / `click` / `refresh` 人工人机验证转发与严格登录后校验）。
  - 进入游戏时自动关闭每日登录时长奖励、选择最优空闲节点、确认时长消耗并监测排队进度。
- **服务器维护监测 + 通知 + 多模态 LLM 识图**：对齐 `OK-WW` / `OK-EF` / `SRAServer` 外部 HTTP API、SSE 日志流与 `/openapi.json`。

---

## 2. 快速启动

### 2.1 Docker 一键部署

```bash
docker compose up -d --build
```

浏览器访问 `http://<服务器IP>:5077`（默认鉴权令牌见 `docker-compose.yml` 的 `OKNTE_ACCESS_TOKEN`）。

### 2.2 本机无头启动

```bash
# 启动 Web 控制台 + HTTP API Server（默认 5077）
python main_headless.py --serve --host 0.0.0.0 --port 5077

# 单次运行日常一条龙任务并关闭浏览器
python main_headless.py --task DailyRoutineTask --exit
```

---

## 3. CLI 退出码规范

| 退出码 | 含义 |
| --- | --- |
| `0` | 任务执行成功 |
| `1` | 一般错误 |
| `20` | 检测到《异环云游戏》或游戏服务器维护，已自动关闭浏览器并发送通知 |
| `21` | 云游戏登录态已过期，需重新通过手机号验证码登录 |

---

## 4. 常用 HTTP API 示例

```bash
BASE=http://127.0.0.1:5077
TOKEN=change-me

# 健康检查
curl "$BASE/api/health"

# 启动浏览器并检查登录态
curl -X POST -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/start" -d '{"account_tag":"default"}'
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/status"

# 分步手机号验证码登录
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  "$BASE/api/cloudgame/login/open" -d '{}'
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  "$BASE/api/cloudgame/login/phone" -d '{"phone":"13800138000","agree":true}'
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  "$BASE/api/cloudgame/login/code/send" -d '{}'

# 查看任务列表与 DailyRoutineTask 配置
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/tasks"
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/tasks/DailyRoutineTask/config"

# 运行日常一条龙任务
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  "$BASE/api/task/single" -d '{"task":"DailyRoutineTask","exit_browser_after":true}'
```

---

## 5. 接入 CloudGameManager

`CloudGameManager` 已内置 `oknte` 适配器（默认内网端口 `15077`），可在 `CloudGameManager` 网页后台「游戏商店」中一键安装、启动、共享浏览器登录及队列调度。
