#!/bin/zsh
cd "$(dirname "$0")" || exit 1
PROJECT_DIR="$(pwd)"
LOG_FILE=""

if [ ! -f "$PROJECT_DIR/_launch_helper.sh" ]; then
  echo "[错误] 缺少 _launch_helper.sh，请把它和本脚本放在同一目录。"
  exit 1
fi
source "$PROJECT_DIR/_launch_helper.sh"

PYTHON_BIN="$(resolve_python)" || exit 1
echo "正在启动华师南湖图书馆预约助手..."
exec "$PYTHON_BIN" "$PROJECT_DIR/gui_app.py"
