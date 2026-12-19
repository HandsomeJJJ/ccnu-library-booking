#!/bin/zsh
# Mac 启动共用逻辑：探测带依赖的 Python 解释器，必要时安装依赖。
# 供 一键启动_Mac.command 与 南湖图书馆预约助手.app/Contents/MacOS/launch 复用。
# 调用方需先设置 PROJECT_DIR；可选设置 LOG_FILE（非空则输出重定向到日志）。

DEPS_OK='import requests, cryptography'

_launch_log() {
  if [ -n "$LOG_FILE" ]; then
    echo "$1" >>"$LOG_FILE" 2>&1
  else
    echo "$1"
  fi
}

find_python_with_deps() {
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
  local c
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
  local c
  for c in "${candidates[@]}"; do
    [ -n "$c" ] || continue
    if command -v "$c" >/dev/null 2>&1; then
      echo "$c"
      return 0
    fi
  done
  return 1
}

# 返回解析好的解释器路径到 stdout；失败返回非零
resolve_python() {
  local py
  py="$(find_python_with_deps)"
  if [ -n "$py" ]; then
    echo "$py"
    return 0
  fi

  _launch_log "未找到已装依赖的 Python，准备自动安装 requests / cryptography ..."
  py="$(find_any_python)"
  if [ -z "$py" ]; then
    _launch_log "[错误] 未找到 Python 3，请先安装：https://www.python.org/downloads/"
    return 1
  fi

  if [ -n "$LOG_FILE" ]; then
    "$py" -m pip install --user -r "$PROJECT_DIR/requirements.txt" >>"$LOG_FILE" 2>&1
  else
    "$py" -m pip install --user -r "$PROJECT_DIR/requirements.txt"
  fi

  if ! "$py" -c "$DEPS_OK" >/dev/null 2>&1; then
    _launch_log "[错误] 依赖安装失败，请手动运行：$py -m pip install -r requirements.txt"
    return 1
  fi
  echo "$py"
  return 0
}
