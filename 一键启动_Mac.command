#!/bin/zsh
cd "$(dirname "$0")"

PYTHON_BIN="/opt/homebrew/Caskroom/miniconda/base/bin/python3"
if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
fi

echo "正在启动华师南湖图书馆预约助手..."
exec "$PYTHON_BIN" "$(pwd)/gui_app.py"
