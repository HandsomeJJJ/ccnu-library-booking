#!/bin/zsh
cd "$(dirname "$0")" || exit 1

# 启动策略（最小依赖：仅 requests + cryptography）：
# 1. 依次探测常见 Python 解释器，选第一个已装好依赖的；
# 2. 若都没有，用可用的 python3 自动安装依赖后再启动；
# 3. 不依赖任何机器上的绝对路径，换电脑也能跑。

DEPS_OK='import requests, cryptography'

find_with_deps() {
  local candidates=(
    "/opt/homebrew/Caskroom/miniconda/base/bin/python3"
    "$HOME/miniconda3/bin/python3"
    "$HOME/anaconda3/bin/python3"
    /opt/homebrew/bin/python3
    /usr/local/bin/python3
    /usr/bin/python3
    "$(command -v python3 2>/dev/null)"
    python3
  )
  for c in "${candidates[@]}"; do
    [ -n "$c" ] || continue
    if command -v "$c" >/dev/null 2>&1 && "$c" -c "$DEPS_OK" >/dev/null 2>&1; then
      echo "$c"
      return 0
    fi
  done
  return 1
}

find_any_python() {
  local candidates=(
    /opt/homebrew/bin/python3
    /usr/local/bin/python3
    /usr/bin/python3
    "$(command -v python3 2>/dev/null)"
    python3
  )
  for c in "${candidates[@]}"; do
    [ -n "$c" ] || continue
    if command -v "$c" >/dev/null 2>&1; then
      echo "$c"
      return 0
    fi
  done
  return 1
}

PYTHON_BIN="$(find_with_deps)"

if [ -z "$PYTHON_BIN" ]; then
  echo "未找到已装依赖的 Python，准备自动安装 requests / cryptography ..."
  PYTHON_BIN="$(find_any_python)"
  if [ -z "$PYTHON_BIN" ]; then
    echo "[错误] 未找到 Python 3，请先安装：https://www.python.org/downloads/"
    exit 1
  fi
  "$PYTHON_BIN" -m pip install --user -r requirements.txt
  if ! "$PYTHON_BIN" -c "$DEPS_OK" >/dev/null 2>&1; then
    echo "[错误] 依赖安装失败，请手动运行：$PYTHON_BIN -m pip install -r requirements.txt"
    exit 1
  fi
fi

echo "正在启动华师南湖图书馆预约助手..."
exec "$PYTHON_BIN" "$(pwd)/gui_app.py"
