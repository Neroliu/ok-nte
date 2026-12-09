#!/bin/sh
# OK-NTE Headless Cloud Container Entrypoint
set -eu

cd "${APP_DIR:-/app}"

mkdir -p /app/configs /app/user_data /app/cache/playwright_headless /app/logs

DEVICES_CFG="/app/configs/devices.json"
if [ ! -f "$DEVICES_CFG" ]; then
    echo "[entrypoint] First boot: initializing default browser device config..."
    cat > "$DEVICES_CFG" <<'JSON'
{
  "preferred": "browser",
  "pc_full_path": "",
  "capture": "browser",
  "selected_exe": "",
  "selected_hwnd": 0,
  "interaction": "BrowserInteraction"
}
JSON
fi

echo "[entrypoint] Starting OK-NTE Headless Cloud Server on ${OKNTE_HOST:-0.0.0.0}:${OKNTE_PORT:-5077}..."
exec python main_headless.py --serve --host "${OKNTE_HOST:-0.0.0.0}" --port "${OKNTE_PORT:-5077}"
